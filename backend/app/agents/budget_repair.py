"""预算返工：模型决定查询顺序，代码构造并核验可叠加的完整候选方案。

工具只修改本次循环中的候选，正式行程仍由工作流和原确认门保存。候选的价格、
节省额、时间和锁定校验均来自代码；模型只能引用服务端生成的候选 ID。
"""
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from functools import wraps

from langchain_core.tools import tool
from pydantic import Field

from app.agents.planner import PlannerAgent
from app.agents.react import ReactBudget, run_react
from app.domain.hotel_quotes import itinerary_quote, itinerary_requirements, quote_error, quote_note, requirements_with_quoted_hotel, same_quote
from app.domain.itinerary_edit import local_transfer
from app.domain.models import (DayPlan, Evidence, FactType, HotelQuote, ItemType, ItineraryItem,
                               RouteLeg, Severity, TransportOption, TransportQueryResult, new_id)
from app.domain.rules import build_budget, compute_playable_windows, validate_itinerary
from app.errors import ToolError
from app.tools.adapters import EmptyInput, ToolInput, create_transfer_route_tool, create_transport_search_tool
from app.tools.hotel_quotes import search_hotel_quotes
from app.tools.registry import bind_tool
from app.tools.transport_service import TransportService, can_plan_option, transport_constraint_violations, station_change_count


def route_branch(kind):
    """整轮仍限核查24段路线，分别为住宿/公交/干线保留12/8/4段，失败分支不挤占后续行动。"""
    def decorate(method):
        @wraps(method)
        def invoke(self, *args, **kwargs):
            previous, self.route_kind = self.route_kind, kind
            try:
                return method(self, *args, **kwargs)
            finally:
                self.route_kind = previous
        return invoke
    return decorate


class BaseInput(ToolInput):
    base_id: str = Field(default='current', max_length=80, description='current 或前一工具返回的候选 ID，用于叠加调整')


class HotelInput(ToolInput):
    quote_id: str = Field(min_length=1, max_length=200)
    base_id: str = Field(default='current', max_length=80)


class CompareInput(ToolInput):
    candidate_ids: list[str] = Field(default_factory=list, max_length=24,
        description='已查候选 ID；空列表比较本轮所有候选，不能输入价格或节省金额')


@dataclass
class BudgetCandidate:
    days: list
    outbound: TransportOption
    inbound: TransportOption
    routes: dict
    evidence: list
    changes: list[str] = field(default_factory=list)
    penalty: int = 0
    budget: object = None


class BudgetRepair:
    def __init__(self, settings, runtime, req, state, amap=None, *, filters=None, max_sights=None, hotel_provider=None):
        self.settings, self.runtime, self.req, self.state, self.amap = settings, runtime, req, state, amap
        self.filters, self.max_sights = filters, max_sights
        self.hotel_provider = hotel_provider or search_hotel_quotes
        self.scope = set(state.get('scope') or range(req.days))
        self.current = BudgetCandidate(
            [DayPlan.model_validate(d) for d in state['days']],
            TransportOption.model_validate(state['outbound']), TransportOption.model_validate(state['inbound']),
            deepcopy(state.get('routes') or {}), [Evidence.model_validate(ev) for ev in state.get('evidence', [])])
        self.current.budget = build_budget(req, self.current.days, self.current.outbound, self.current.inbound)
        self.candidates, self.quotes = {}, {}
        self.selected = None
        self.route_queries = 0
        self.route_kind = None
        self.route_counts = {'hotel': 0, 'public': 0, 'transport': 0}
        self.service = TransportService(settings, runtime, amap)

    def base(self, identity):
        if identity == 'current':
            return deepcopy(self.current)
        if identity not in self.candidates:
            raise ToolError('budget_candidate_unknown', '候选不属于本次预算比较')
        return deepcopy(self.candidates[identity])

    def effective_req(self, candidate):
        req = itinerary_requirements(self.req, candidate.days)
        return req.model_copy(deep=True) if req is self.req else req

    def evidence(self, candidate, ev):
        ev.trip_id = self.runtime.trip_id
        self.runtime.repo.save_evidence([ev])
        candidate.evidence = [old for old in candidate.evidence if old.id != ev.id] + [ev]

    def public(self, identity, candidate):
        budget = candidate.budget
        limit = self.req.budget_limit_group()
        return {'candidate_id': identity, 'changes': candidate.changes,
                'total': budget.total, 'savings': float(Decimal(str(self.current.budget.total)) - Decimal(str(budget.total))),
                'remaining_gap': max(0, round(budget.total - limit, 2)),
                'within_budget': budget.total <= limit if budget.complete else None,
                'complete': budget.complete, 'incomplete_reasons': budget.incomplete_reasons,
                'experience_penalty': candidate.penalty,
                'evidence_ids': sorted({ref for day in candidate.days for item in day.items for ref in item.evidence_ids})}

    def validate(self, candidate):
        from app.context.history import evidence_expired
        fresh = [self.runtime.repo.get_evidence(ev.id) for ev in candidate.evidence]
        candidate.evidence = [ev for ev in fresh if ev and ev.trip_id == self.runtime.trip_id
                              and not ev.payload.get('source_unavailable') and not evidence_expired(ev)]
        candidate.budget = build_budget(self.req, candidate.days, candidate.outbound, candidate.inbound)
        windows = compute_playable_windows(self.req, candidate.outbound, candidate.inbound)
        issues = validate_itinerary(self.effective_req(candidate), candidate.days, candidate.budget, candidate.evidence,
            windows=windows, base_days=self.current.days, scope_day_indexes=sorted(self.scope),
            strict_scope=True, max_sights_per_day=self.max_sights, travel_times=candidate.routes)
        from app.places.planning import validate_public_places
        public_issues, _ = validate_public_places(self.req, candidate.days, candidate.evidence,
            self.runtime.repo.db, trip_id=self.runtime.trip_id)
        issues.extend(public_issues)
        return [issue for issue in issues if issue.severity == Severity.ERROR and issue.code != 'budget_exceeded']

    def add(self, candidate):
        if len(self.candidates) >= 24:
            raise ToolError('budget_candidate_limit', '本次候选数量已达到上限')
        errors = self.validate(candidate)
        if errors:
            return {'accepted': False, 'issues': [{'code': e.code, 'message': e.message} for e in errors[:6]]}
        if candidate.budget.total >= self.current.budget.total:
            return {'accepted': False, 'reason': '未降低已计入费用', 'total': candidate.budget.total}
        identity = new_id('budget')
        self.candidates[identity] = candidate
        return {'accepted': True, **self.public(identity, candidate)}

    def route(self, candidate, origin, destination, departure, mode):
        if not self.amap or not origin or not destination or not origin.has_coordinates or not destination.has_coordinates:
            raise ToolError('budget_route_unavailable', '缺少地图服务或路线坐标')
        self.reserve_route()
        if mode == 'transit':
            leg = self.amap.transit_route(origin, destination, self.req.destination_city, departure)
            multiplier = self.req.group_size
        elif mode == 'walk':
            leg = self.amap.walking_route(origin, destination)
            multiplier = 1
            leg.cost_estimate = 0
        else:
            from math import ceil
            leg = self.amap.driving_route(origin, destination)
            multiplier = max(1, ceil(self.req.group_size / 4))
        leg = RouteLeg.model_validate(leg)
        from math import isfinite
        if leg.cost_estimate is None or not isfinite(leg.cost_estimate) or leg.cost_estimate < 0 or leg.minutes <= 0:
            raise ToolError('budget_route_price_unknown', '路线缺少费用或有效耗时，不能计算节省金额')
        leg.cost_estimate = round(leg.cost_estimate * multiplier, 2)
        ev = Evidence(kind='route', title=f'{origin.name}→{destination.name}',
            summary='预算比较使用查询路线；打车费用仍为估算', fact_type=FactType.TOOL_FACT,
            source_name='高德路线查询', payload={'legs': [leg.model_dump(mode='json')]})
        self.evidence(candidate, ev)
        leg.evidence_id = ev.id
        candidate.routes[f'{origin.name}|{destination.name}'] = {
            'minutes': leg.minutes, 'cost': leg.cost_estimate, 'mode': leg.mode,
            'fact_type': 'tool_fact', 'instructions': leg.instructions, 'evidence_id': ev.id,
            'leg': leg.model_dump(mode='json')}
        return leg

    def reserve_route(self):
        if self.route_queries >= 24:
            raise ToolError('budget_route_limit', '本轮预算比较的路线查询次数已达到上限')
        if self.route_kind:
            limit = {'hotel': 12, 'public': 8, 'transport': 4}[self.route_kind]
            if self.route_counts[self.route_kind] >= limit:
                raise ToolError('budget_route_branch_limit', '当前分支的路线额度已用完，其他预算比较分支仍可查询')
            self.route_counts[self.route_kind] += 1
        self.route_queries += 1

    def hotel_fixed(self):
        text = ' '.join([self.state.get('instruction') or '', self.req.notes or '', self.req.additional_requirements or ''])
        return (self.req.hotel.booked or self.req.hotel.prepaid or self.scope != set(range(self.req.days))
                or any(token in text for token in ('酒店不换', '不换酒店', '酒店别换', '不更换酒店', '酒店不变', '不改酒店', '酒店保持原样')))

    @route_branch('public')
    def public_transport(self, base_id='current'):
        if self.req.local_transport_preference == 'taxi':
            raise ToolError('budget_preference_locked', '用户指定打车优先，不能自行改为公共交通')
        candidate = self.base(base_id)
        req = self.effective_req(candidate)
        changed, attempts, failures = 0, 0, []
        for day in candidate.days:
            if day.day_index not in self.scope:
                continue
            origin = req.hotel.location
            previous_end = day.window_start
            for item in sorted(day.items, key=lambda x: x.start):
                if local_transfer(item) and not item.locked and (not item.system or item.route_key) and attempts < 12:
                    attempts += 1
                    try:
                        leg = self.route(candidate, origin, item.location, item.start,
                            'walk' if req.local_transport_preference == 'walk' else 'transit')
                        start = item.end - timedelta(minutes=leg.minutes)
                        if leg.cost_estimate < item.cost and start >= previous_end:
                            candidate.penalty += max(0, leg.minutes - item.minutes)
                            item.start, item.cost = start, leg.cost_estimate
                            item.title = ('步行' if leg.mode == 'walk' else '公交/地铁') + '前往' + item.location.name
                            item.cost_note, item.fact_type = '市内交通全组费用；按查询票价计入', FactType.TOOL_FACT
                            item.evidence_ids, item.notes = [leg.evidence_id], '；'.join(leg.instructions)
                            changed += 1
                    except ToolError as exc:
                        failures.append(exc.code)
                    continue
                if item.type in {ItemType.SIGHT, ItemType.MEAL, ItemType.REST}:
                    if item.location and item.location.has_coordinates:
                        origin = item.location
                    previous_end = item.end
            day.items.sort(key=lambda x: x.start)
        if not changed:
            return {'accepted': False, 'reason': '未找到有报价、时间可行且更省钱的公共交通替代', 'failures': failures}
        candidate.changes.append(f'{changed}段市内交通改用已查公共交通/步行，保留活动时段')
        return self.add(candidate)

    def hotel_quotes(self):
        if self.hotel_fixed():
            raise ToolError('budget_hotel_locked', '酒店已固定或存在冻结日期，不自动更换酒店')
        quotes = self.hotel_provider(self.settings, self.req, self.current.outbound, self.current.inbound)
        accepted, rejected = [], []
        for raw in quotes[:20]:
            quote = HotelQuote.model_validate(raw)
            error = quote_error(quote, self.req, self.current.outbound, self.current.inbound)
            if error:
                rejected.append(error)
                continue
            if quote.quote_id in self.quotes:
                continue
            self.quotes[quote.quote_id] = quote
            accepted.append({'quote_id': quote.quote_id, 'hotel_name': quote.hotel_name,
                'total_price': quote.total_price, 'room_type': quote.room_type,
                'price_basis': quote.price_basis, 'calculation_note': quote_note(quote),
                'valid_until': quote.valid_until.isoformat(), 'source': quote.source_name,
                'next_step': '必须通过 budget_query_hotel_routes 查询接驳并比较全程费用，不能直接宣称省钱'})
        return {'quotes': accepted, 'rejected': rejected[:4]}

    @route_branch('hotel')
    def hotel_routes(self, quote_id, base_id='current'):
        if quote_id not in self.quotes:
            raise ToolError('budget_quote_unknown', '报价不属于本轮服务端查询结果')
        candidate = self.base(base_id)
        if self.hotel_fixed():
            raise ToolError('budget_hotel_locked', '不能更换固定酒店或冻结日期的住宿')
        quote = self.quotes[quote_id]
        original_hotel = self.effective_req(candidate).hotel.location
        if any(i.locked and i.type in {ItemType.HOTEL, ItemType.TRANSPORT} for d in candidate.days for i in d.items):
            raise ToolError('budget_hotel_locked', '酒店接驳涉及锁定安排，需用户明确调整范围')
        if not self.amap:
            raise ToolError('budget_route_unavailable', '更换酒店前必须核实接驳')
        req = requirements_with_quoted_hotel(self.req, quote)
        from app.domain.door_to_door import TransferPlan
        for option in (candidate.outbound, candidate.inbound):
            targets = self.service._transfer_targets(option, req)
            plans = {}
            for key, spec in targets.items():
                self.reserve_route()
                raw = create_transfer_route_tool(self.amap, trip_id=self.runtime.trip_id, **spec).invoke({})
                leg = RouteLeg.model_validate(raw['leg'])
                if leg.cost_estimate is None:
                    raise ToolError('budget_route_price_unknown', '酒店接驳费用未取得，不能比较完整节省额')
                ev = Evidence(kind='route', title=f'{leg.from_name}→{leg.to_name}', source_name='高德路线查询',
                    fact_type=FactType.TOOL_FACT, payload={'leg': leg.model_dump(mode='json')})
                self.evidence(candidate, ev)
                plans[key] = TransferPlan(minutes=leg.minutes, cost=leg.cost_estimate, verified=True,
                    reference_point=raw.get('reference_point', False), evidence_id=ev.id)
            refined = self.service._build_option(option.segments, req, option.direction, transfers=plans,
            origin_connector=option.origin_connector,destination_connector=option.destination_connector)
            if refined is None or not can_plan_option(refined, req):
                raise ToolError('budget_hotel_time_conflict', '更换酒店后接驳不满足出行时间')
            if option.direction == 'outbound':
                candidate.outbound = refined
            else:
                candidate.inbound = refined
        self.sync_transport(candidate, req,reschedule=False)
        ev = Evidence(kind='hotel_quote', title=quote.hotel_name, summary=quote_note(quote),
            fact_type=FactType.TOOL_FACT, source_name=quote.source_name, source_url=quote.source_url,
            retrieved_at=quote.retrieved_at, valid_until=quote.valid_until, payload={'quote': quote.model_dump(mode='json')})
        self.evidence(candidate, ev)
        hotels = [i for d in candidate.days for i in d.items if i.type == ItemType.HOTEL]
        if not hotels:
            raise ToolError('budget_hotel_arrangement_missing', '行程没有可替换的住宿安排')
        for item in hotels:
            item.hotel_quote = quote
            item.evidence_ids = [ev.id]
            item.cost_note = quote_note(quote) + '；已在住宿预算单独计入'
            item.title, item.location = quote.hotel_name, quote.location.model_copy(deep=True)
            item.notes = quote.room_type
        # 与初次规划共用同一排程器；新酒店的路线不能沿用旧酒店的起点。
        for day in candidate.days:
            for item in day.items:
                if original_hotel and item.location == original_hotel and item.type == ItemType.REST:
                    item.location = quote.location
        self.schedule(candidate,req)
        candidate.penalty += 20
        candidate.changes.append(f'未订住宿改为同消费标准的{quote.hotel_name}，已重查接驳')
        return self.add(candidate)

    def sync_transport(self, candidate, req=None,*,reschedule=True):
        req = req or self.effective_req(candidate)
        quote = itinerary_quote(candidate.days)
        quote_refs = [ev.id for ev in candidate.evidence if quote and ev.kind == 'hotel_quote'
                      and same_quote(ev.payload.get('quote'), quote)]
        for option in (candidate.outbound, candidate.inbound):
            self.evidence(candidate, self.service._option_evidence(option, req, option.direction))
        windows = compute_playable_windows(req, candidate.outbound, candidate.inbound)
        planner = PlannerAgent(self.settings, None)
        for day in candidate.days:
            if day.day_index not in self.scope:
                continue
            kept = [i for i in day.items if not (i.system and not i.locked and not i.route_key)]
            inserted = planner._system_items(req, candidate.outbound, candidate.inbound, windows[day.day_index], day.day_index, day.date)
            # 用户已订酒店由原锁定条目保留。
            inserted = [i for i in inserted if not (i.type == ItemType.HOTEL and req.hotel.booked)]
            for item in inserted:
                if quote and item.type == ItemType.HOTEL:
                    item.hotel_quote, item.evidence_ids = quote, quote_refs
                    item.cost_note = quote_note(quote) + '；已在住宿预算单独计入'
            day.items = sorted(kept + inserted, key=lambda x: x.start)
        windows_shrunk = any(windows[day.day_index][0] > day.window_start or windows[day.day_index][1] < day.window_end
                             for day in candidate.days if day.day_index in self.scope)
        for day in candidate.days:
            if day.day_index not in self.scope:
                continue
            day.window_start, day.window_end = windows[day.day_index]
        # 酒店不变且游玩窗口保持/扩大时，已有活动及市内接驳仍可原样保留，不重复查询。
        if reschedule and windows_shrunk:self.schedule(candidate,req)

    def schedule(self,candidate,req):
        if self.amap is None:return
        from app.agents.research import ResearchResult
        from app.domain.models import PoiInfo
        from app.tools.local_routes import enrich_local_routes,select_local_route
        research=ResearchResult(pois=[PoiInfo.model_validate(p) for p in self.state.get('pois',[])],
            routes=candidate.routes,evidence=candidate.evidence)
        before=sum(len(d.alternatives) for d in candidate.days)
        def query(bound,research,runtime,client,origin,target,cursor):
            self.reserve_route()
            leg=select_local_route(client,bound,origin,target,cursor)
            if leg.cost_estimate is None or leg.fact_type not in {FactType.TOOL_FACT,FactType.FIXTURE} or any('未返回票价' in text for text in leg.instructions):
                raise ToolError('budget_route_price_unknown','排程路线费用未知，不能比较完整节省金额')
            ev=Evidence(kind='route',title=f'{origin.name}→{target.name}',source_name='高德市内路径',
                fact_type=leg.fact_type,payload={'legs':[leg.model_dump(mode='json')]})
            self.evidence(candidate,ev);leg.evidence_id=ev.id
            candidate.routes[f'{origin.name}|{target.name}']={'minutes':leg.minutes,'cost':leg.cost_estimate,
                'mode':leg.mode,'fact_type':leg.fact_type.value,'evidence_id':ev.id,'leg':leg.model_dump(mode='json')}
            return leg
        enrich_local_routes(req,candidate.days,research,self.runtime,self.amap,scope=self.scope,query_leg=query)
        extra=sum(len(d.alternatives) for d in candidate.days)-before
        if extra>0:
            candidate.penalty+=100*extra
            candidate.changes.append(f'实际路线无法容纳的{extra}项可选活动保留为备选')

    def refine_transport(self, candidate, option, req):
        """在已获预算工具租约内查询绑定接驳，避免嵌套申请第二个工具租约。"""
        original=candidate.outbound if option.direction=='outbound' else candidate.inbound
        def itinerary(o):
            return [(s.mode,s.code,s.from_city,s.from_station,s.to_city,s.to_station,s.depart,s.arrive) for s in o.segments]
        if (itinerary(original)==itinerary(option) and original.origin_connector==option.origin_connector
                and original.destination_connector==option.destination_connector):
            # 票价/席别刷新不改变物理路线；沿用原接驳事实及其未知标记，来源仍由 validate 回查。
            for field in ('door_to_door','total_minutes','leave_home','arrive_hotel','leave_hotel','arrive_home',
                          'verification_pending','home_arrival_estimated','hotel_checkin_confirmed','time_feasible'):
                setattr(option,field,deepcopy(getattr(original,field)))
            for step,segment in zip((s for s in option.door_to_door if s.kind=='main'),option.segments):
                step.note,step.fact_type=segment.cabin,segment.fact_type
            return option
        if self.amap is None:
            return option
        from app.domain.door_to_door import TransferPlan
        plans = {}
        for key, spec in self.service._transfer_targets(option, req).items():
            if key == 'station_to_home':
                spec['station_city'] = option.segments[-1].to_city
            self.reserve_route()
            raw = create_transfer_route_tool(self.amap, trip_id=self.runtime.trip_id, **spec).invoke({})
            leg = RouteLeg.model_validate(raw['leg'])
            if leg.cost_estimate is None:
                raise ToolError('budget_route_price_unknown', '新交通接驳缺少费用，不能计算完整节省金额')
            ev = Evidence(kind='route', title=f'{leg.from_name}→{leg.to_name}', source_name='高德路线查询',
                fact_type=FactType.TOOL_FACT, payload={'leg': leg.model_dump(mode='json')})
            self.evidence(candidate, ev)
            plans[key] = TransferPlan(minutes=leg.minutes, cost=leg.cost_estimate, verified=True,
                cross_city=(leg.distance_km or 0) >= 30, reference_point=raw.get('reference_point', False), evidence_id=ev.id)
        refined = self.service._build_option(option.segments, req, option.direction, transfers=plans,
            origin_connector=option.origin_connector,destination_connector=option.destination_connector)
        if refined is None or not can_plan_option(refined, req):
            raise ToolError('budget_transport_time_conflict', '新交通接驳不满足原时间条件')
        return refined

    @route_branch('transport')
    def transport(self, base_id='current'):
        candidate = self.base(base_id)
        req = self.effective_req(candidate)
        pools, query_failures = [], []
        for option, boundary in ((candidate.outbound, 0), (candidate.inbound, req.days - 1)):
            if boundary not in self.scope or '已购票' in option.tags or self.req.purchased:
                pools.append([option])
                continue
            raw = create_transport_search_tool(self.service.provider, lambda: req,
                trip_id=self.runtime.trip_id, runtime=self.runtime).invoke({'direction': option.direction})
            queried = TransportQueryResult.model_validate(raw)
            if queried.status == 'failed':
                query_failures.extend({'direction':option.direction,'code':f.get('code','budget_transport_query_failed')}
                                      for f in (queried.failures or [{}]))
                pools.append([option])
                continue  # 一个方向查询未完成，仍允许比较另一方向；原方案和已有候选保持可用。
            options = [o for o in self.service._combine(queried.offers, req, option.direction, surface_connectors=queried.surface_connectors)
                       if can_plan_option(o, req) and not transport_constraint_violations(o, req, self.filters)]
            # 此时接驳仍是默认估算，不能拿它排除候选；活动窗口在实查接驳后比较。
            # 与初次交通选择一致：保留同站换乘，不能只拿最低票面价的多个异站/席别变体。
            left,right=(req.origin_city,req.destination_city) if option.direction=='outbound' else (req.destination_city,req.origin_city)
            def priority(o):
                stem=lambda name:name.strip().removesuffix('市')
                matches=int(o.segments[0].from_station.startswith(stem(left)))+int(o.segments[-1].to_station.startswith(stem(right)))
                return (-matches,station_change_count(o),len(o.segments),
                        o.group_price if o.group_price is not None else float('inf'),o.total_minutes)
            ranked=sorted(options,key=priority)
            choices=[];seen=set()
            for o in [*ranked,option]:
                identity=tuple((s.mode,s.code,s.from_station,s.to_station,s.depart) for s in o.segments)
                if identity not in seen:
                    seen.add(identity);choices.append(o)
                if len(choices)>=5:break
            pools.append([option,*[o for o in choices if o.id!=option.id]])
        def pair_priority(pair):
            matches=0
            for o,left,right in ((pair[0],req.origin_city,req.destination_city),(pair[1],req.destination_city,req.origin_city)):
                matches+=int(o.segments[0].from_station.startswith(left.strip().removesuffix('市')))
                matches+=int(o.segments[-1].to_station.startswith(right.strip().removesuffix('市')))
            return (sum(station_change_count(o) for o in pair),
                    -matches,sum(o.group_price if o.group_price is not None else float('inf') for o in pair),
                    sum(o.id!=old.id for o,old in zip(pair,(candidate.outbound,candidate.inbound))))
        pairs = sorted(((a, b) for a in pools[0] for b in pools[1]
                        if (a.id,b.id)!=(candidate.outbound.id,candidate.inbound.id)),
                       key=pair_priority)
        results, failures = [], query_failures
        for outbound, inbound in pairs[:2]:
            trial = deepcopy(candidate)
            if (outbound.id, inbound.id) == (trial.outbound.id, trial.inbound.id):
                continue
            try:
                trial.outbound = (self.refine_transport(trial, deepcopy(outbound), req)
                                  if outbound.id != candidate.outbound.id else deepcopy(outbound))
                trial.inbound = (self.refine_transport(trial, deepcopy(inbound), req)
                                 if inbound.id != candidate.inbound.id else deepcopy(inbound))
                if ((trial.outbound.arrive_hotel and candidate.outbound.arrive_hotel
                     and trial.outbound.arrive_hotel > candidate.outbound.arrive_hotel)
                    or (trial.inbound.leave_hotel and candidate.inbound.leave_hotel
                        and trial.inbound.leave_hotel < candidate.inbound.leave_hotel)):
                    raise ToolError('budget_transport_window_shortened','实查接驳后活动窗口缩小，保留原方案')
                self.sync_transport(trial)
            except ToolError as exc:
                failures.append({'direction':'pair','code':exc.code})
                if exc.code in {'budget_route_limit','budget_route_branch_limit'}:break
                continue
            trial.penalty += 10 * (outbound.transfers + inbound.transfers) + 10
            trial.changes.append('在原日期、方式和换乘限制内比较更低费用的往返交通')
            results.append(self.add(trial))
        return {'candidates': results, 'failures': failures,
                'note': '仅比较已查询范围；未知票价不视为免费，固定交通保持原样'}

    def evaluate(self, candidate_ids=None):
        identities = candidate_ids or list(self.candidates)
        if any(identity not in self.candidates for identity in identities):
            raise ToolError('budget_candidate_unknown', '只能比较本次工具生成的候选')
        if not identities:
            return {'selected': None, 'reason': '尚无通过确定性校验的省钱候选'}
        identities = [identity for identity in identities if not self.validate(self.candidates[identity])]
        if not identities:
            self.selected = None
            return {'selected': None, 'reason': '候选来源已变化或不再满足约束，不能采用'}
        limit = self.req.budget_limit_group()
        def score(identity):
            c = self.candidates[identity]
            gap = max(0, c.budget.total - limit)
            return (not c.budget.complete, gap > 0, gap, c.penalty, c.budget.total)
        best = min(identities, key=score)
        self.selected = best
        return {'selected': self.public(best, self.candidates[best]),
                'note': '预算内优先选择体验代价较小的候选；费用缺项保留，仍须全程核验和用户确认'}

    def tools(self):
        @tool('budget_query_hotels', args_schema=EmptyInput)
        def hotels():
            """查询同城市/日期/人数/间数/消费标准的住宿费用，支持飞猪搜索价核算；未配置时明确失败。"""
            return self.hotel_quotes()

        @tool('budget_query_hotel_routes', args_schema=HotelInput)
        def hotel_routes(quote_id, base_id='current'):
            """报价已返回后，核实更换酒店的全部接驳并计算完整候选，不能输入自编报价。"""
            return self.hotel_routes(quote_id, base_id)

        @tool('budget_query_public_transport', args_schema=BaseInput)
        def public_transport(base_id='current'):
            """查询已有候选或当前行程的公共交通，保留活动时段与用户出行偏好。"""
            return self.public_transport(base_id)

        @tool('budget_compare_transport', args_schema=BaseInput)
        def transport(base_id='current'):
            """在给定候选上重新查询和比较可负担的往返交通，不放宽用户约束。"""
            return self.transport(base_id)

        @tool('budget_evaluate', args_schema=CompareInput)
        def evaluate(candidate_ids=None):
            """由代码重新比较候选总费用、预算差额和体验代价，选择待核验方案。"""
            return self.evaluate(candidate_ids)

        return {t.name: bind_tool(t, self.runtime.trip_id) for t in (hotels, hotel_routes, public_transport, transport, evaluate)}

    def run(self, llm):
        def finish(result):
            selected = self.candidates.get(self.selected)
            if selected and self.validate(selected):
                self.selected, selected = None, None
            if result.status == 'completed' and (not selected or not selected.budget.complete or
                    selected.budget.total > self.req.budget_limit_group()):
                result.status, result.stopped_reason = 'evidence_insufficient', '尚无费用完整且满足预算的已核验候选'
                result.summary = result.stopped_reason
            return {'selected': self.public(self.selected, selected) if selected else None}
        result = run_react(llm=llm, runtime=self.runtime, agent='repair', prompt_name='budget_react',
            goal='在不改变用户硬条件的前提下，通过查询和组合调整降低费用，给出可核验的预算内候选',
            mode='预算平衡', tools=self.tools(), hard_constraints={
                'requirements': self.req.model_dump(mode='json'), 'scope_day_indexes': sorted(self.scope),
                'must_preserve': ['已订酒店/已购票/锁定条目', '必要用餐', '日期/人数/消费标准/交通偏好', '范围外日期']},
            seed={'cost_breakdown': self.current.budget.model_dump(mode='json'),
                  'remaining_gap': max(0, self.current.budget.total - self.req.budget_limit_group()),
                  'hotel_quote_provider_available': self.settings.hotel_search_configured,
                  'hotel_price_capability': 'search_price_per_room_per_night' if self.settings.hotel_quotes_provider == 'flyai' else 'full_quote_gateway',
                  'workflow': '先查询；按结果决定下一步，可把候选ID作为base_id叠加调整；最后budget_evaluate再finish'},
            budget=ReactBudget(max_rounds=6, max_tool_calls=6, max_seconds=90), extract=finish)
        selected = self.candidates.get(self.selected)
        if result.status in {'needs_user_input','infeasible'}:
            current=selected.budget if selected else self.current.budget
            result.summary=(f'本轮已查候选尚未取得可直接采用的预算内方案。当前已计入 ¥{current.total:.0f}，'
                f'预算上限 ¥{self.req.budget_limit_group():.0f}。查询受额度、时间和数据覆盖限制，'
                '不能据此断定必须提高预算；可以继续查询未覆盖分支，或由用户选择调整条件。'
                +('费用仍有缺项，不能作为完整总价。' if not current.complete else ''))
        self.runtime.event('repair', 'budget_balance', result.summary or '预算比较结束',
            status='ok' if selected else 'warning', payload={**result.public(), **result.final})
        if not selected or result.status in {'needs_user_input', 'infeasible'}:
            return {'repair_target': 'revalidate', 'budget_react': result.public()}
        return {'repair_target': 'revalidate', 'budget_react': result.public(),
            'initial_hotel_quote': itinerary_quote(selected.days).model_dump(mode='json') if itinerary_quote(selected.days) else None,
            'days': [d.model_dump(mode='json') for d in selected.days],
            'outbound': selected.outbound.model_dump(mode='json'), 'inbound': selected.inbound.model_dump(mode='json'),
            'windows': {str(i): [a.isoformat(), b.isoformat()] for i, (a, b) in
                        compute_playable_windows(self.req, selected.outbound, selected.inbound).items()},
            'routes': selected.routes, 'budget': selected.budget.model_dump(mode='json'),
            'evidence': [e.model_dump(mode='json') for e in selected.evidence]}
