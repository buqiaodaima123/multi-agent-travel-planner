"""有界地比较干线、酒店和实际通勤；完整日程仍由统一排程和核验决定。"""
from datetime import datetime,time

from app.domain.models import GeoPoint,RouteLeg
from app.domain.hotel_quotes import quote_error, requirements_with_quoted_hotel
from app.domain.costing import planning_cost_guidance
from app.tools.local_routes import local_route_tool
from app.tools.transport_service import haversine_km,can_plan_option
from app.tools.execution import remaining_timeout


def representative_area(req,pois):
    points=[GeoPoint.model_validate(p['location']) for p in pois if p.get('location') and
            p['location'].get('lat') is not None and p['location'].get('lon') is not None]
    explicit=[p for p in points if any(name in p.name for name in req.destination_landmarks)]
    centers=explicit or points
    return min(centers,key=lambda p:sum(haversine_km(p,x) for x in centers)) if centers else None


def select_lodging(req,bundle,quotes,service,pois):
    if req.hotel.booked or req.hotel.prepaid:return None
    fixed=any(text in (req.notes+' '+req.additional_requirements) for text in
        ('酒店不换','不换酒店','不更换酒店','酒店不变','酒店保持原样'))
    if fixed:
        quotes=[q for q in quotes if req.hotel.name and req.hotel.name in q.hotel_name]
        if not quotes:return None
    center=representative_area(req,pois)
    # 用距离做廉价初筛；最终评分的通勤价格和耗时来自路径工具，距离不冒充实际路线。
    shortlist=sorted(quotes,key=lambda q:q.total_price+(haversine_km(q.location,center)*req.days*8 if center else 0))[:3]
    pairs=[(bundle.outbound,bundle.inbound)]
    possible=[(a,b) for a in bundle.outbound_plan.pool for b in bundle.return_plan.pool
              if can_plan_option(a,req) and can_plan_option(b,req) and a.arrive_hotel and b.leave_hotel and a.arrive_hotel<b.leave_hotel]
    if possible:
        pairs.append(min(possible,key=lambda p:sum(x.group_price if x.group_price is not None else 1e12 for x in p)))
        pairs.append(min(possible,key=lambda p:sum(x.total_minutes for x in p)))
    pairs=list({(a.id,b.id):(a,b) for a,b in pairs}.values())
    evaluated=[]
    for quote in shortlist:
        commute=[]
        bound = requirements_with_quoted_hotel(req, quote)
        bound.hotel.total_price = quote.total_price
        if center and service.amap is not None:
            for origin,target in ((quote.location,center),(center,quote.location)):
                call=service.runtime.invoke_tool('transport',local_route_tool(service.amap,bound,origin,target,
                    datetime.combine(req.start_date,time(9)),service.runtime.trip_id),{})
                if call.ok:commute.append(RouteLeg.model_validate(call.data))
        for outbound,inbound in pairs:
            if quote_error(quote,req,outbound,inbound):continue
            if remaining_timeout(service.settings.tool_timeout_seconds)<5:break
            out,ret=service.refine_doors(outbound,bound),service.refine_doors(inbound,bound)
            if not can_plan_option(out,req) or not can_plan_option(ret,req) or quote_error(quote,req,out,ret):continue
            if out.arrive_hotel and ret.leave_hotel and out.arrive_hotel>=ret.leave_hotel:continue
            known=len(commute)==2 and all(x.cost_estimate is not None and x.fact_type.value=='tool_fact' and
                not any('未返回票价' in note for note in x.instructions) for x in commute)
            guidance=planning_cost_guidance(bound,out,ret)
            total=guidance['base_cost_reserve']
            # 用已查酒店往返活动区通勤替换统一的当地交通预留；其余景点间费用在最终日程核算。
            if known:total+=sum(x.cost_estimate for x in commute)*req.days-req.days*100
            unknown=(not known or any(x.group_price is None or not x.price_complete for x in (out,ret)))
            ceiling=req.budget_limit_group()
            excess=max(0,total-ceiling) if ceiling is not None else 0
            minutes=sum(x.minutes for x in commute)*req.days
            score=(excess>0,unknown,excess,total+minutes*.5,sum(x.total_minutes for x in (out,ret)))
            evaluated.append((score,quote,out,ret,{'quote_id':quote.quote_id,'estimated_total':round(total,2),
                'daily_commute_minutes':sum(x.minutes for x in commute) if len(commute)==2 else None,
                'commute_complete':known,'note':'活动区通勤为已查代表点预筛；其余路段、门票与日程在生成后核验',
                'commute':[x.model_dump(mode='json') for x in commute]}))
    if not evaluated:return None
    winner=min(evaluated,key=lambda x:x[0])
    service.runtime.event('transport','joint_selection','已联合比较干线、住宿和活动区通勤',
        payload={'combinations':len(evaluated),'hotel_candidates':len(shortlist),'bounded_search':True})
    return (*winner[1:4],[x[4] for x in evaluated])
