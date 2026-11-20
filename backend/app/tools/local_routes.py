"""按实际活动顺序查询市内公共交通；不将距离估算冒充公交线路。"""
from datetime import timedelta

from langchain_core.tools import tool

from app.domain.models import Evidence, EvidenceStatus, FactType, ItineraryItem, ItemType
from app.domain.itinerary_edit import local_transfer
from app.errors import ToolError
from app.tools.adapters import EmptyInput
from app.tools.registry import bind_tool
from app.tools.transport_service import estimate_leg


def select_local_route(client, req, origin, destination, departure):
    taxi = estimate_leg(origin, destination, mode="taxi")
    from math import ceil
    taxi.cost_estimate *= max(1, ceil(req.group_size / 4))
    alternatives = [{"mode": "taxi", "minutes": taxi.minutes, "cost": taxi.cost_estimate,
                     "note": "打车距离、耗时和费用估算，非实时报价"}]
    failures = []
    selected = None
    if (taxi.distance_km or 0) <= 1.2 or req.local_transport_preference == "walk":
        try:
            selected = client.walking_route(origin, destination)
            selected.cost_estimate = 0
            selected.instructions = [f"步行约{selected.distance_km:g}公里"] if selected.distance_km else ["步行前往"]
        except ToolError as exc:
            failures.append(f"步行查询未完成：{exc.message}")
    if req.local_transport_preference != "taxi" and selected is None:
        try:
            selected = client.transit_route(origin, destination, req.destination_city, departure)
            if selected.cost_estimate is not None:
                selected.cost_estimate *= req.group_size
            else:
                selected.cost_estimate = 6 * req.group_size
                selected.instructions.append("接口未返回票价，暂按每人6元预留，待核实")
        except ToolError as exc:
            failures.append(f"公交地铁查询未完成：{exc.message}")
    if (selected and selected.mode == "transit" and req.local_transport_preference == "balanced"
            and selected.minutes > max(60, taxi.minutes * 2.5)):
        alternatives = [{"mode":"transit", "minutes":selected.minutes, "cost":selected.cost_estimate,
                         "note":"；".join(selected.instructions)}]
        failures.append("公交地铁耗时较长，综合比较选择打车；可在对话中改为公交地铁优先")
        selected = None
    if selected is None:
        try:
            selected = client.driving_route(origin, destination)
            if selected.cost_estimate is None:
                selected.cost_estimate = taxi.cost_estimate / max(1, ceil(req.group_size / 4))
            # 多于4人暂按多车预留；实际车型与人数限制仍需下单时核实。
            selected.cost_estimate = (selected.cost_estimate or 0) * max(1, ceil(req.group_size / 4))
            selected.instructions = failures + ["打车备选；车费为估算，未下单"]
        except ToolError as exc:
            selected = taxi
            selected.instructions = failures + [f"驾车查询未完成：{exc.message}；仅保留距离估算"]
    selected.alternatives = [a for a in alternatives if a["mode"] != selected.mode]
    return selected


def local_route_tool(client, req, origin, destination, departure, trip_id):
    @tool("amap_local_route", args_schema=EmptyInput)
    def query():
        """比较服务端绑定活动间的步行、公交地铁与打车，不修改旅行安排。"""
        return select_local_route(client, req, origin, destination, departure)
    return bind_tool(query, trip_id)


def _clock(value):
    from datetime import time
    try:
        return time.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _route_leg(req, research, runtime, client, origin, point, cursor):
    key = f"{origin.name}|{point.name}"
    cached = research.routes.get(key) or {}
    from app.domain.planning_cache import cache_key, evidence_available
    cache_tag = cache_key('local-route', {
        'city': req.destination_city, 'origin': origin.model_dump(mode='json'),
        'destination': point.model_dump(mode='json'), 'departure': cursor.isoformat(),
        'preference': req.local_transport_preference, 'travelers': req.travelers.model_dump(mode='json')})
    stored = runtime.repo.read_planning_cache(runtime.trip_id, cache_tag)
    if stored and evidence_available(runtime.repo, stored):
        cached = stored['route']
        for raw in stored['evidence']:
            if raw['id'] not in research.evidence_ids():
                research.evidence.append(Evidence.model_validate(raw))
        runtime.event('planner', 'cache_hit', '复用同一时间、人数和起终点的市内路线')
    if cached.get("queried_for") == cache_tag:
        from app.domain.models import RouteLeg
        leg = RouteLeg.model_validate(cached["leg"])
    else:
        call = runtime.invoke_tool("planner", local_route_tool(client, req, origin, point, cursor, runtime.trip_id), {})
        if call.ok:
            leg = call.data
        else:
            leg = estimate_leg(origin, point)
            leg.instructions = ["公交地铁路线未查询完成，仅保留市内接驳估算；请重新查询"]
        ev = Evidence(trip_id=runtime.trip_id, kind="route", title=f"{origin.name} → {point.name}",
            summary="；".join(leg.instructions), status=EvidenceStatus.OK if call.ok else EvidenceStatus.UNKNOWN,
            fact_type=leg.fact_type, source_name="高德市内路径规划" if call.ok else "距离估算",
            source_url=client.source_url, payload={"legs":[leg.model_dump(mode="json")],"departure":cursor.isoformat()})
        leg.evidence_id = ev.id
        research.evidence.append(ev)
        research.routes[key] = {"minutes": leg.minutes, "cost": leg.cost_estimate, "mode": leg.mode,
            "fact_type": leg.fact_type.value, "instructions": leg.instructions, "evidence_id": ev.id,
            "queried_for": cache_tag, "leg": leg.model_dump(mode="json")}
        if call.ok:
            runtime.repo.save_evidence([ev])
            runtime.repo.write_planning_cache(runtime.trip_id, cache_tag,
                {'route': research.routes[key], 'evidence': [ev.model_dump(mode='json')]}, 1800)
    return leg

def enrich_local_routes(req, days, research, runtime, client, *, scope=None,query_leg=None):
    """统一重建市内接驳并重排整天；冻结条目保留，排不下的可选活动保留为备选。"""
    from copy import deepcopy
    from hashlib import sha256
    from app.domain.planning_cache import cache_key
    from app.places.bridge import public_day
    from app.places.planning import choose_interval
    from datetime import datetime, time

    if not client:
        return
    get_leg=query_leg or _route_leg
    for day in days:
        if scope is not None and day.day_index not in scope:
            continue
        # 模型接驳不拥有最终路线；系统跨城步骤和用户锁定交通不可删除。
        base = [deepcopy(i) for i in day.items if not local_transfer(i) and not (
            i.type == ItemType.TRANSFER and not i.locked and not i.system)]
        for item in base:
            if (item.type == ItemType.REST and not item.locked and not item.system
                    and req.hotel.location and req.hotel.location.has_coordinates
                    and any(word in item.title for word in ('酒店', '住宿', '宾馆'))):
                # “回酒店休息/取行李”属于真实地点，不能作为原地休息跳过来回接驳。
                item.location = deepcopy(req.hotel.location)
            if not item.locked and not item.system and item.type in {ItemType.SIGHT,ItemType.MEAL,ItemType.REST}:
                item.schedule_anchor = item.schedule_anchor or item.start
        removed = {i.id: deepcopy(i) for i in day.alternatives}
        compact = False
        while True:
            items = deepcopy(base)
            origin, cursor, added = req.hotel.location, day.window_start, []
            fixed = [i for i in items if i.locked or i.system]
            destinations = sorted(items, key=lambda i: i.schedule_anchor or i.start)
            activities = [i for i in destinations if i.type in {ItemType.SIGHT,ItemType.MEAL,ItemType.REST} and not i.system]
            last_id = activities[-1].id if activities else ''
            if activities and origin and origin.has_coordinates:
                destinations.append(ItineraryItem(type=ItemType.REST,title='返回住宿参考点',
                    start=day.window_start,end=day.window_start+timedelta(minutes=1),location=origin,
                    id='return_'+str(day.day_index)))
            conflicts = []
            previous_id = 'hotel'
            for item in destinations:
                if item.type not in {ItemType.SIGHT,ItemType.MEAL,ItemType.REST} or item.system:
                    continue
                returning = item.id == 'return_'+str(day.day_index)
                duration = timedelta() if returning else item.end-item.start
                anchor = (cursor if returning or compact else (item.schedule_anchor or item.start))
                point = item.location
                if item.type == ItemType.REST and not item.locked and not point and origin:
                    item.location = point = deepcopy(origin)
                can_move = not item.locked
                travel = None
                if origin and origin.has_coordinates and point and point.has_coordinates and (origin.lon,origin.lat)!=(point.lon,point.lat):
                    travel = get_leg(req,research,runtime,client,origin,point,cursor)
                travel_duration = timedelta(minutes=travel.minutes) if travel else timedelta()
                start = cursor
                # 固定安排是不可穿过的时间段；移动活动及其接驳整体向后寻找位置。
                if can_move:
                    for barrier in sorted(fixed,key=lambda i:i.start):
                        if barrier.id != item.id and start < barrier.end and max(anchor,start+travel_duration)+duration > barrier.start:
                            start = barrier.end
                if travel and start != cursor:
                    travel = get_leg(req,research,runtime,client,origin,point,start)
                    travel_duration = timedelta(minutes=travel.minutes)
                arrival = start+travel_duration
                activity_start = max(anchor,arrival) if can_move else item.start
                poi = next((p for p in research.pois if p.evidence_id and p.evidence_id in item.evidence_ids),None)
                daily = public_day(poi,day.date) if poi else None
                if poi and day.date.weekday() in poi.closed_weekdays and not daily:
                    conflicts.append(item.id)
                if daily and (daily['opening']['status']=='closed' or daily.get('reservation_deadline_passed')):
                    conflicts.append(item.id)
                if can_move and daily and daily['opening']['status']=='open':
                    interval = choose_interval(daily['opening']['intervals'],activity_start,int(duration.total_seconds()/60))
                    if interval:
                        activity_start = interval[0]
                    else:
                        conflicts.append(item.id)
                elif can_move and poi and _clock(poi.open_time):
                    activity_start = max(activity_start,datetime.combine(day.date,_clock(poi.open_time)))
                if can_move:
                    for barrier in sorted(fixed,key=lambda i:i.start):
                        if barrier.id!=item.id and activity_start<barrier.end and activity_start+duration>barrier.start:
                            activity_start=barrier.end
                    if daily and daily['opening']['status']=='open':
                        interval=choose_interval(daily['opening']['intervals'],activity_start,int(duration.total_seconds()/60))
                        if interval:activity_start=interval[0]
                        else:conflicts.append(item.id)
                if can_move:
                    item.start,item.end=activity_start,activity_start+duration
                if arrival > item.start or (poi and _clock(poi.close_time) and item.end > datetime.combine(day.date,_clock(poi.close_time))):
                    conflicts.append(item.id)
                if travel and travel.minutes > 0:
                    label={'walk':'步行','transit':'公交/地铁','taxi':'打车备选'}.get(travel.mode,'市内接驳')
                    key=cache_key('itinerary-route',{'day':day.day_index,'from':previous_id,'to':item.id})
                    added.append(ItineraryItem(id='local_'+sha256(key.encode()).hexdigest()[:20],type=ItemType.TRANSFER,
                        title=f'{label}前往{point.name}',start=start,end=arrival,location=point,
                        cost=float(travel.cost_estimate or 0),fact_type=travel.fact_type,system=True,route_key=key,
                        cost_note='市内交通全组费用；公交票价按人数合计，打车费用为估算'+('；票价待核验' if '未返回票价' in '；'.join(travel.instructions) else ''),
                        evidence_ids=[travel.evidence_id] if travel.evidence_id else [],notes='；'.join(travel.instructions)))
                if point and point.has_coordinates:
                    origin=point
                cursor=max(cursor,item.end if not returning else arrival)
                if cursor > day.window_end:
                    conflicts.append(last_id if returning else item.id)
                previous_id=item.id
            if not conflicts:
                break
            if not compact:
                compact = True  # 模型给出的空档是软偏好，先压缩空档再考虑移入备选。
                continue
            optional=[i for i in base if i.type in {ItemType.SIGHT,ItemType.REST} and not i.locked and not i.system
                      and not any(name and (name in i.title or (i.location and name==i.location.name)) for name in req.destination_landmarks)]
            if not optional:
                break  # 不移动锁定项、不删必要用餐；后续核验明确报告无可行排程。
            victim=next((i for i in reversed(optional) if i.id in conflicts),optional[-1])
            removed[victim.id]=victim
            base=[i for i in base if i.id!=victim.id]
        day.items=sorted(items+added,key=lambda i:i.start)
        day.alternatives=list(removed.values())
        if removed:
            note='实际路线/开放时段无法容纳的可选活动已移入备选：'+'、'.join(i.title for i in removed.values())
            research.warnings.append(note) if note not in research.warnings else None
