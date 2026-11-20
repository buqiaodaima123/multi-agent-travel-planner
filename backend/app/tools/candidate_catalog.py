"""已查候选分页与往返预算预筛。预筛不是完整攻略的最终预算核验。"""
from bisect import bisect_left,bisect_right
from datetime import datetime
import json
from types import SimpleNamespace

from app.domain.models import TransportOption,TripRequirements
from app.domain.costing import planning_cost_guidance
from app.errors import InputError,NotFoundError


def _cost(option):
    return float(option.group_price or 0)+sum(s.cost for s in option.door_to_door if s.kind not in {'main'})


def _summaries(repo,trip_id,direction,row):
    records=repo.transport_candidate_summaries(trip_id,direction,row['run_id'])
    if records:
        return [SimpleNamespace(id=r['candidate_id'],route_type=r['route_type'],group_price=r['group_price'],
            price_complete=bool(r['price_complete']),feasible=bool(r['feasible']),time_feasible=bool(r['time_feasible']),
            availability_status=r['availability_status'],
            arrive_hotel=datetime.fromisoformat(r['arrive_hotel']) if r['arrive_hotel'] else None,
            leave_hotel=datetime.fromisoformat(r['leave_hotel']) if r['leave_hotel'] else None,
            door_to_door=[SimpleNamespace(kind='access',cost=r['access_cost'],note='费用未计入' if r['fee_unknown'] else '')])
            for r in records]
    # 兼容升级前快照；新查询逐条存储，页面不再读取完整方案正文。
    return [TransportOption.model_validate(x) for x in json.loads(row['payload_json'])]


class Counterparts:
    """按住宿日期构建时间边界的最小费用索引，避免全量往返笛卡尔积。"""
    def __init__(self,options,direction):
        self.direction=direction
        self.groups=[]
        buckets={}
        for option in options:
            boundary=option.leave_hotel if direction=='return' else option.arrive_hotel
            if boundary is None:continue
            unknown=option.group_price is None or not option.price_complete
            buckets.setdefault((boundary.date(),unknown),[]).append((boundary,option))
        for rows in buckets.values():
            rows.sort(key=lambda row:row[0])
            values=[None]*len(rows);best=None
            indices=range(len(rows)-1,-1,-1) if direction=='return' else range(len(rows))
            for i in indices:
                candidate=rows[i][1]
                if best is None or _cost(candidate)<_cost(best):best=candidate
                values[i]=best
            self.groups.append(([r[0] for r in rows],values))

    def possible(self,option):
        boundary=option.arrive_hotel if self.direction=='return' else option.leave_hotel
        if boundary is None:return []
        results=[]
        for times,values in self.groups:
            index=bisect_right(times,boundary) if self.direction=='return' else bisect_left(times,boundary)-1
            if 0<=index<len(values):results.append(values[index])
        return results


def candidates_page(repo,trip_id,*,direction='outbound',route_type='all',offset=0,limit=20,budget='all'):
    trip=repo.get_trip(trip_id)
    if not trip:raise NotFoundError('旅行不存在')
    kinds={'all','flight_direct','train_direct','flight_transfer','train_transfer','air_rail'}
    if direction not in {'outbound','return'} or route_type not in kinds or budget not in {'all','within','unknown','over'}:
        raise InputError('候选筛选条件无效')
    row=repo.transport_candidates(trip_id,direction)
    if not row:return {'items':[],'total':0,'offset':offset,'limit':limit,'coverage':[]}
    req=TripRequirements.model_validate_json(row['requirements_json'])
    options=_summaries(repo,trip_id,direction,row)
    peer=repo.transport_candidates(trip_id,'return' if direction=='outbound' else 'outbound')
    peers=[x for x in _summaries(repo,trip_id,'return' if direction=='outbound' else 'outbound',peer)
           if x.feasible and x.time_feasible and x.availability_status!='sold_out'] if peer and peer['run_id']==row['run_id'] else []
    index=Counterparts(peers,'return' if direction=='outbound' else 'outbound')
    ceiling=req.budget_limit_group();selected=[];counts={'within':0,'unknown':0,'over':0,'excluded':0}
    for option in options:
        if route_type!='all' and option.route_type!=route_type:continue
        assessment={'status':'not_set','note':'未设置预算；展示已查询范围内满足条件的候选'}
        if not option.feasible or not option.time_feasible or option.availability_status=='sold_out':
            assessment={'status':'excluded','note':'不满足硬约束或余票条件'}
        elif ceiling is not None:
            checks=[]
            for other in index.possible(option):
                out,ret=(option,other) if direction=='outbound' else (other,option)
                guide=planning_cost_guidance(req,out,ret)
                unknown=(guide['accommodation']['amount'] is None or any(x.group_price is None or not x.price_complete for x in (out,ret))
                         or any('费用未知' in step.note or '费用未计入' in step.note for x in (out,ret) for step in x.door_to_door))
                checks.append((guide['base_cost_reserve'],unknown,other.id))
            known=[x for x in checks if not x[1] and x[0]<=ceiling]
            best=min(known or checks,key=lambda x:x[0]) if checks else None
            state='within' if known else 'over' if checks and all(x[0]>ceiling for x in checks) else 'unknown'
            assessment={'status':state,'estimated_total':best[0] if best else None,'counterpart_id':best[2] if best else None,
                'limit':ceiling,'note':'往返＋住宿＋餐饮及当地交通预留的预算预筛；门票、实际行程和接驳仍需最终核验'}
        state=assessment['status']
        if state in counts:counts[state]+=1
        if state=='excluded':continue
        if ceiling is not None and budget=='all' and state=='over':continue
        if budget!='all' and state!=budget:continue
        selected.append((option,assessment))
    page=selected[offset:offset+limit]
    payloads=repo.transport_candidate_payloads(trip_id,direction,row['run_id'],[o.id for o,_ in page])
    items=[{**(json.loads(payloads[o.id]) if o.id in payloads else o.model_dump(mode='json')),'budget_assessment':a}
           for o,a in page if o.id in payloads or hasattr(o,'model_dump')]
    return {'items':items,'total':len(selected),'offset':offset,'limit':limit,'counts':counts,
            'run_id':row['run_id'],'queried_at':row['created_at'],'coverage':json.loads(row['coverage_json']),
            'stale':req.model_dump(mode='json')!=trip.requirements.model_dump(mode='json'),
            'note':'完整保留本次已生成候选；搜索受查询额度、时间及组合上限约束，不代表穷尽全国所有路线'}
