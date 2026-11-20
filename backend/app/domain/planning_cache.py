"""按实际查询依赖复用资料，保持原始来源时间；失败与未知结果不缓存。"""
from hashlib import sha256
import json


def cache_key(kind, dependencies):
    return kind + ':' + sha256(json.dumps(dependencies, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def evidence_available(repo, payload):
    from app.context.history import evidence_expired
    for raw in payload.get('evidence', []):
        evidence = repo.get_evidence(raw['id'])
        if not evidence or evidence.payload.get('source_unavailable') or evidence_expired(evidence):
            return False
    return True


def reusable_budget_plan(repo, version_id, req, outbound, inbound, research):
    from app.agents.planner import PlannerResult
    from app.context.history import evidence_expired
    from app.domain.models import TransportOption
    from app.tools.transport_freshness import business_terms
    version = repo.get_version(version_id) if version_id else None
    if not version or (req.budget_limit_group() is not None and version.budget.total > req.budget_limit_group()):
        return None
    sources = []
    old_transport = {}
    for identity in {identity for day in version.days for item in day.items for identity in item.evidence_ids}:
        evidence = repo.get_evidence(identity)
        if not evidence or evidence.payload.get('source_unavailable') or evidence_expired(evidence):
            return None
        if evidence.kind == 'route' and evidence.fact_type.value == 'tool_fact':
            from datetime import datetime
            if (datetime.now(evidence.retrieved_at.tzinfo) - evidence.retrieved_at).total_seconds() > 1800:
                return None
        if evidence.kind == 'transport' and evidence.payload.get('option'):
            option = TransportOption.model_validate(evidence.payload['option'])
            old_transport[option.direction] = option
        sources.append(evidence)
    for direction, current in (('outbound', outbound), ('return', inbound)):
        if direction not in old_transport or business_terms(old_transport[direction]) != business_terms(current):
            return None
    existing = {item.id for item in research.evidence}
    research.evidence.extend(item for item in sources if item.id not in existing)
    return PlannerResult(days=[day.model_copy(deep=True) for day in version.days],
                         summary=version.summary, mode='reused_budget')


def research_component(agent, name, req, runtime, result):
    from app.domain.models import Evidence, PoiInfo, WeatherDay
    selectors = {
        'pois': ('destination_city', 'destination_landmarks', 'interests', 'pace', 'duration_days', 'start_date', 'end_date'),
        'restaurants': ('destination_city', 'destination_landmarks', 'additional_requirements', 'notes'),
        'hotels': ('destination_city', 'destination_landmarks', 'hotel'),
        'weather': ('destination_city', 'start_date', 'end_date'),
        'routes': ('destination_city', 'hotel', 'local_transport_preference'),
    }
    fields = {'pois': ('pois',), 'restaurants': ('restaurants',), 'hotels': ('hotels',), 'weather': ('weather',), 'routes': ('routes',)}[name]
    data = req.model_dump(mode='json')
    dependencies = {field: data[field] for field in selectors[name]}
    dependencies['offline'] = agent.settings.offline_demo
    if name in {'routes', 'restaurants', 'hotels'}:
        dependencies['pois'] = [p.model_dump(mode='json', include={'id', 'name', 'location', 'category'}) for p in result.pois]
    key = cache_key('research-' + name, dependencies)
    payload = runtime.repo.read_planning_cache(runtime.trip_id, key)
    if payload and evidence_available(runtime.repo, payload):
        for field in fields:
            if field == 'routes':
                result.routes = payload[field]
            else:
                cls = WeatherDay if field == 'weather' else PoiInfo
                setattr(result, field, [cls.model_validate(item) for item in payload[field]])
        result.evidence.extend(Evidence.model_validate(item) for item in payload['evidence'])
        if name == 'hotels':
            # 未预订酒店的位置只是方案参考，仍需恢复，避免缓存命中后缺失接驳起点。
            req.hotel = type(req.hotel).model_validate(payload['hotel'])
        runtime.event('research', 'cache_hit', '复用仍有效的资料：' + name)
        return
    before, failures = len(result.evidence), len(result.failures)
    getattr(agent, '_collect_' + name)(req, runtime, result)
    if len(result.failures) != failures or any(not getattr(result, field) for field in fields):
        return
    added = result.evidence[before:]
    for evidence in added:
        evidence.trip_id = runtime.trip_id
    runtime.repo.save_evidence(added)
    payload = {field: [item.model_dump(mode='json') for item in getattr(result, field)] if field != 'routes' else result.routes for field in fields}
    payload.update(evidence=[e.model_dump(mode='json') for e in added], hotel=req.hotel.model_dump(mode='json'))
    runtime.repo.write_planning_cache(runtime.trip_id, key, payload, 600 if name == 'weather' else 1800 if name == 'routes' else 21600)
