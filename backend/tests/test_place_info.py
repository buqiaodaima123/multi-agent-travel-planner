"""D3 验收：日期规则、条件、时效、票务、工具边界及真实 Research/规划/核验输入。"""

from datetime import date, datetime, timedelta, timezone
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from app.auth import Actor, actor_scope
from app.agents.planner import PlannerAgent, PlanOut
from app.agents.research import ResearchAgent, ResearchResult
from app.agents.validator import ValidatorAgent, IssuesOut
from app.config import Settings
from app.domain.models import (
    BudgetBreakdown, DayPlan, Evidence, FactType, GeoPoint, ItineraryItem, PoiInfo,
    TransportOption, Trip, TripRequirements, TravelerGroup,
    ItineraryVersion,
)
from app.domain.rules import build_budget
from app.errors import AppError, ConflictError, InputError, NotFoundError
from app.main import create_app
from app.places.bridge import enrich_research
from app.places.contracts import FactInput, PlaceInput
from app.places.planning import choose_interval, validate_public_places
from app.places.query import PlaceInfoService
from app.places.query_contracts import PlaceInfoQuery, VisitorContext
from app.retrieval.contracts import KnowledgeQuery
from app.retrieval.public_contracts import RetractInput
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.search import KnowledgeSearchService
from app.tools.base import RunContext
from app.tools.places import create_place_info_tool
from tests.test_prompt_contracts import CaptureLLM
from tests.test_public_knowledge import public, published_document, publish_fact, ADMIN, A, B, REASON

DAY = date(2026, 11, 6)


def add_fact(public, doc, value, *, variant=None, conditions=None, valid_from="2026-10-01", valid_to="2026-12-31"):
    """所有数据均为合成材料，经生产候选与人工审核服务写入，不访问业务库。"""
    fact = public.places.create_fact(ADMIN, public.place.id, FactInput(
        variant_key=variant or value["fact_type"], value=value, conditions=conditions or {},
        valid_from=valid_from, valid_to=valid_to, source=dict(document_id=doc["id"], version=doc["version"],
            char_start=0, char_end=len(doc["content"]), quote=doc["content"])))
    result = publish_fact(public, fact)
    return fact, result


def opening(**changes):
    """常规星期安排保留午休缺口，特殊日期通过 changes 提供。"""
    return dict(fact_type="opening_hours", timezone="Asia/Shanghai", weekly=[dict(weekdays=list(range(1, 8)),
        slots=[dict(start="09:00", end="12:00"), dict(start="13:00", end="17:00")])], **changes)


def ticket(amount=8000, currency="CNY"):
    """票价整数分，未知与明确免费独立测试。"""
    return dict(fact_type="ticket", ticket_name="合成票", amount_minor=amount, currency=currency)


def info(public, *, day=DAY, visitor=None, variant=None, clock=None):
    """调用普通用户只读服务，不带管理员权限。"""
    return PlaceInfoService(public.db, clock=clock).get_info(A, public.place.id,
        PlaceInfoQuery(visit_date=day, visitor=visitor or VisitorContext(), ticket_variant=variant))


def connected_trip(public, repo, *, days=1, travelers=None):
    """给景点绑定真实平台 ID，确保 Research 使用精确身份而非名称猜测。"""
    from app.places.contracts import PlaceUpdate
    public.place = public.places.update(ADMIN, public.place.id, PlaceUpdate(name="合成展馆", city_code="510100", expected_version=1,
        provider_ids=[dict(provider="amap", external_id="synthetic-poi")]))
    req = TripRequirements(origin_city="北京", destination_city="成都", start_date=DAY, end_date=DAY + timedelta(days=days - 1),
                           travelers=travelers or {"adults": 2}, hotel={"booked": True, "total_price": 0})
    trip = repo.create_trip(Trip(requirements=req))
    repo.create_run("place_run", trip.id, "offline", "v2")
    runtime = RunContext(repo, trip.id, "place_run")
    poi = PoiInfo(id="synthetic-poi", provider="amap", adcode="510105", name="合成展馆",
        location=GeoPoint(name="合成展馆", lat=30.2, lon=104.2), suggested_minutes=90, evidence_id="ev_poi")
    result = ResearchResult(pois=[poi], evidence=[Evidence(id="ev_poi", trip_id=trip.id, kind="poi", title=poi.name,
        fact_type=FactType.TOOL_FACT, payload=poi.model_dump(mode="json"))])
    return req, trip, runtime, result


def test_special_date_overrides_weekday_and_preserves_lunch_gap(public):
    """特殊日期闭馆优先；另一个日期保持两个区间，不填补午休。"""
    doc = published_document(public)
    add_fact(public, doc, opening(exceptions=[dict(date=DAY.isoformat(), closed=True)]))
    assert info(public).opening.status == "closed"
    following = info(public, day=DAY + timedelta(days=1))
    assert following.opening.status == "open" and len(following.opening.intervals) == 2
    slots = [item.model_dump(mode="json") for item in following.opening.intervals]
    chosen = choose_interval(slots, datetime(2026, 11, 7, 11, 30), 90)
    assert chosen == (datetime(2026, 11, 7, 13), datetime(2026, 11, 7, 14, 30))


def test_unspecified_weekday_is_unknown(public):
    """只公布周一规则，不能推断周五开放或闭馆。"""
    doc = published_document(public)
    add_fact(public, doc, dict(fact_type="opening_hours", timezone="Asia/Shanghai", weekly=[dict(weekdays=[1], closed=True)]))
    assert info(public).opening.status == "unknown"


def test_overnight_carry_and_date_exception(public):
    """周一夜场延伸到周二，周二特殊闭馆又能明确阻止这段延伸。"""
    doc = published_document(public)
    value = dict(fact_type="opening_hours", timezone="Asia/Shanghai", weekly=[
        dict(weekdays=[1], slots=[dict(start="22:00", end="02:00", end_day_offset=1)]),
        dict(weekdays=[2], slots=[dict(start="20:00", end="23:00")])])
    add_fact(public, doc, value)
    resolved = info(public, day=date(2026, 11, 3)).opening
    assert [(item.start.hour, item.end.hour) for item in resolved.intervals] == [(0, 2), (20, 23)]


def test_timezone_conversion_is_real_conversion(public):
    """东京九点对应北京时间八点，不能删除时区后仍当九点。"""
    doc = published_document(public)
    value = dict(fact_type="opening_hours", timezone="Asia/Tokyo", weekly=[dict(weekdays=[5], slots=[dict(start="09:00", end="11:00")])])
    add_fact(public, doc, value)
    slots = [item.model_dump(mode="json") for item in info(public).opening.intervals]
    assert choose_interval(slots, datetime(2026, 11, 6, 7), 60)[0] == datetime(2026, 11, 6, 8)


@pytest.mark.parametrize("scope,expected", [("whole_place", "closed"), ("partial", "open"), ("unspecified", "unknown")])
def test_closure_notice_scope_controls_override(public, scope, expected):
    """入口部分关闭不能自动变成整个景点闭馆，未说明范围也不能继续保证开放。"""
    doc = published_document(public)
    add_fact(public, doc, opening())
    add_fact(public, doc, dict(fact_type="notice", category="closure", closure_scope=scope, text="合成临时公告"))
    assert info(public).opening.status == expected


@pytest.mark.parametrize("context,expected", [
    ({}, "needs_context"), ({"age": 10}, "needs_context"), ({"age": 10, "height_cm": 120}, "known"),
    ({"age": 13, "height_cm": 120}, "unknown"), ({"age": 10, "height_cm": 151}, "unknown"),
])
def test_numeric_conditions_are_three_state_and_inclusive(public, context, expected):
    """年龄和身高都需要真实上下文；边界包含，未知不当成满足。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(4000), conditions={"min_age": 6, "max_age": 12, "max_height_cm": 150})
    assert info(public, visitor=VisitorContext(**context)).ticket.status == expected


def test_audience_and_free_text_conditions_are_not_guessed(public):
    """成人标签不推断具体年龄，任意自然语言条件也不默默解释为已满足。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(), conditions={"audience": "成人", "notes": "须符合发布方其他要求"})
    assert info(public, visitor=VisitorContext(audience="成人")).ticket.status == "needs_context"


@pytest.mark.parametrize("amount,expected", [(None, "unknown"), (0, "known"), (8000, "known")])
def test_unknown_and_zero_prices_stay_distinct(public, amount, expected):
    """null 不进预算，明确 0 元才能形成已知免费票。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(amount))
    result = info(public)
    assert result.ticket.status == expected
    if amount is None:
        assert result.ticket.selected is None
    else:
        assert result.ticket.selected.amount_minor == amount


def test_multiple_ticket_variants_require_selection(public):
    """日间票与夜间票并存，不自动挑便宜票代表一次实际参观。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(8000), variant="day")
    add_fact(public, doc, ticket(12000), variant="night")
    assert info(public).ticket.status == "ambiguous"
    assert info(public, variant="night").ticket.selected.amount_minor == 12000


@pytest.mark.parametrize("dates,reason", [((None, None), "date_range_unspecified"),
    (("2026-10-01", None), "date_range_unspecified"), (("2026-10-01", "2026-10-31"), "date_outside_range")])
def test_incomplete_and_expired_validity_do_not_mean_forever(public, dates, reason):
    """来源新鲜不代表事实适用于任意日期，缺失边界与明确过期可区分。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(), valid_from=dates[0], valid_to=dates[1])
    result = info(public)
    assert result.ticket.selected is None and result.excluded[0].reason == reason


def test_source_expiry_and_withdrawal_do_not_return_old_values(public):
    """过期和撤回仅报告失效原因，不把旧票价/原文送给普通用户。"""
    doc = published_document(public)
    add_fact(public, doc, ticket())
    aged = info(public, clock=lambda: datetime.now(timezone.utc) + timedelta(days=2))
    assert aged.facts == [] and aged.excluded[0].reason == "source_stale"
    public.retract_document(ADMIN, doc["id"], RetractInput(expected_version=1, reason=REASON))
    result = info(public)
    assert result.facts == [] and result.ticket.selected is None
    assert "80元" not in result.model_dump_json()


def test_conflicted_facts_are_never_returned_as_known_prices(public):
    """已经持久化的冲突双方都退出可用事实，不让检索选中其中一个作为正确值。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(8000))
    _, result = add_fact(public, doc, ticket(9000))
    assert result["status"] == "conflict"
    resolved = info(public)
    assert resolved.facts == [] and resolved.ticket.selected is None
    assert all(item.reason == "fact_conflicted" for item in resolved.excluded)


def test_reservation_window_and_missing_advance_bounds(public):
    """预约天数解释为可办理的日期区间，未来开放与已截止分别标注。"""
    doc = published_document(public)
    add_fact(public, doc, dict(fact_type="reservation", required=True, min_advance_days=1,
        max_advance_days=7, channel="合成官方渠道", instructions="实名预约"))
    # 区间以"到访日"为基准（visit_date - advance），与今天无关；但"是否已开放"
    # 取决于今天。写死 not_yet_open 会在 2026-10-30 当天自动变红，因此按今天的
    # 实际位置断言三态映射，同时保留对区间边界的精确校验。
    today = date.today()
    early = info(public).reservation
    assert early.earliest_booking_date == date(2026, 10, 30)
    assert early.latest_booking_date == date(2026, 11, 5)
    expected = ("not_yet_open" if today < date(2026, 10, 30)
                else "deadline_passed" if today > date(2026, 11, 5) else "open")
    assert early.booking_window_status == expected
    late_day = max(today, date(2026, 11, 6)) + timedelta(days=1)
    with public.db.connect() as conn:
        # 下次检查时间必须在观察时钟之后，否则文档会被判为待刷新、事实不可用。
        conn.execute("UPDATE kb_document_versions SET next_check_at=? WHERE document_id=?",
                     ((late_day + timedelta(days=5)).isoformat() + "T00:00:00+00:00", doc["id"]))
    late_clock = datetime.combine(late_day, datetime.min.time(), tzinfo=timezone.utc)
    late = info(public, clock=lambda: late_clock).reservation
    assert late.booking_window_status == "deadline_passed" and late.status == "required"


def test_group_cost_uses_each_audience_without_guessing_child_age(public):
    """成人儿童分别计价；后来添加年龄限制时儿童资格未知，不能把剩余成员当免费。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(8000), variant="adult", conditions={"audience": "成人"})
    add_fact(public, doc, ticket(4000), variant="child", conditions={"audience": "儿童"})
    service = PlaceInfoService(public.db)
    group = service.group_info(A, public.place.id, DAY, TravelerGroup(adults=2, children=1))
    assert group["ticket_group_minor"] == 20000
    add_fact(public, doc, ticket(2000), variant="child.small", conditions={"audience": "儿童", "max_age": 6})
    assert service.group_info(A, public.place.id, DAY, TravelerGroup(adults=2, children=1))["ticket_group_minor"] is None


def test_non_cny_price_does_not_silently_enter_rmb_budget(public):
    """外币事实保留币种，人民币预算没有汇率依据时仍为空，不做数值直拷贝。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(8000, "USD"))
    assert info(public).ticket.selected.currency == "USD"
    assert PlaceInfoService(public.db).group_info(A, public.place.id, DAY, TravelerGroup(adults=2))["ticket_group_minor"] is None


def test_exact_provider_identity_and_city_guard(public):
    """没有平台绑定不按名称猜；相同平台 ID 还需要符合已知行政区划范围。"""
    from app.places.contracts import PlaceUpdate
    service = PlaceInfoService(public.db)
    assert service.find_provider(A, "amap", "synthetic-poi", "510105") is None
    public.places.update(ADMIN, public.place.id, PlaceUpdate(name="同名公园", city_code="510100", expected_version=1,
        provider_ids=[dict(provider="amap", external_id="synthetic-poi")]))
    assert service.find_provider(A, "amap", "synthetic-poi", "510105") == public.place.id
    assert service.find_provider(A, "amap", "synthetic-poi", "310101") is None


def test_tool_binds_identity_conditions_and_trip_dates(public, repo):
    """工具不能接收模型伪造的访客/身份信息，也不能借绑定旅行读取别人的资料。"""
    doc = published_document(public)
    add_fact(public, doc, ticket(4000), conditions={"max_age": 12})
    trip = repo.create_trip(Trip(requirements=TripRequirements(start_date=DAY, end_date=DAY)))
    service = PlaceInfoService(public.db)
    bound = create_place_info_tool(service, Actor("local_user"), trip_id=trip.id,
        requirements=lambda: trip.requirements, visitor=lambda: VisitorContext(age=10))
    assert bound.invoke({"place_id": public.place.id, "visit_date": DAY.isoformat()})["ticket"]["status"] == "known"
    for field, value in (("visitor", {"age": 10}), ("owner_id", "curator"), ("is_admin", True)):
        with pytest.raises(ValidationError):
            bound.invoke({"place_id": public.place.id, "visit_date": DAY.isoformat(), field: value})
    with pytest.raises(InputError):
        bound.invoke({"place_id": public.place.id, "visit_date": "2026-11-07"})
    foreign = create_place_info_tool(service, B, trip_id=trip.id)
    with pytest.raises(NotFoundError):
        foreign.invoke({"place_id": public.place.id, "visit_date": DAY.isoformat()})


def test_research_model_payload_and_validator_use_daily_group_facts(public, repo, store, settings):
    """调用真实 Agent 入口，捕获模型输入，检验群体票价、来源和确定性午休检查。"""
    req, trip, runtime, research = connected_trip(public, repo, travelers={"adults": 2, "children": 1})
    doc = published_document(public)
    add_fact(public, doc, opening())
    add_fact(public, doc, ticket(8000), variant="adult", conditions={"audience": "成人"})
    add_fact(public, doc, ticket(4000), variant="child", conditions={"audience": "儿童"})
    enrich_research(req, runtime, research)
    assert research.pois[0].public_days[DAY.isoformat()]["ticket_group_minor"] == 20000
    poi = research.pois[0]
    model = CaptureLLM(PlanOut(days=[dict(day_index=0, date=DAY, items=[dict(type="sight", title=poi.name,
        start="2026-11-06T11:30:00", end="2026-11-06T13:30:00", cost=9999, evidence_ids=[poi.evidence_id])])]))
    planner = PlannerAgent(Settings(_env_file=None, offline_demo=False), model)
    generated = planner.plan(req=req, research=research, outbound=TransportOption(), inbound=TransportOption(),
        windows={0: (datetime(2026, 11, 6, 8), datetime(2026, 11, 6, 20))}, base_days=None,
        scope_day_indexes=[], instruction="", runtime=runtime)
    sight = next(item for item in generated.days[0].items if item.type.value == "sight")
    assert sight.cost == 200 and sight.fact_type == FactType.PUBLIC_FACT
    sent = model.calls[0]["payload"]["candidate_pois"][0]["public_days"][DAY.isoformat()]
    assert sent["ticket_group_minor"] == 20000 and len(sent["opening"]["intervals"]) == 2
    assert "visitor_results" not in sent
    assert sent["source_refs"] and all("quote" not in ref["source"] for ref in sent["source_refs"])
    semantic = CaptureLLM(IssuesOut())
    issues = ValidatorAgent(Settings(_env_file=None, offline_demo=False), semantic).validate(req=req, days=generated.days,
        budget=BudgetBreakdown(), evidence=research.evidence, windows={}, base_days=None, scope_day_indexes=[], runtime=runtime)
    assert "public_place_outside_hours" in {issue.code for issue in issues}
    assert any(item["kind"] == "place_info" and item["payload"]["ticket_group_minor"] == 20000 for item in semantic.calls[0]["payload"]["evidence"])


def test_checkpoint_evidence_is_sanitized_after_fact_withdrawal(public, repo):
    """来源文档仍公开时撤回单条事实，也必须使旧的价格证据退出后续上下文。"""
    req, trip, runtime, research = connected_trip(public, repo)
    doc = published_document(public)
    fact, _ = add_fact(public, doc, ticket())
    enrich_research(req, runtime, research)
    repo.save_evidence(research.evidence)
    public_evidence = next(item for item in research.evidence if item.kind == "place_info")
    assert not repo.sanitize_evidence(public_evidence).payload.get("source_unavailable")
    public.retract_fact(ADMIN, public.place.id, fact.id, RetractInput(expected_version=1, reason=REASON))
    safe = repo.sanitize_evidence(public_evidence)
    assert safe.payload["source_unavailable"] and "8000" not in str(safe.payload)
    assert KnowledgeRepository(public.db).get(A, doc["id"]).content


def test_final_confirmation_guard_refuses_changed_public_facts(public, repo, store, settings, workflow):
    """人工确认暂停之后撤回事实，不能把旧金额保存为当前核验过的正式版本。"""
    req, trip, runtime, research = connected_trip(public, repo)
    doc = published_document(public)
    fact, _ = add_fact(public, doc, ticket())
    add_fact(public, doc, opening())
    enrich_research(req, runtime, research)
    repo.save_evidence(research.evidence)
    daily = research.pois[0].public_days[DAY.isoformat()]
    sight = PlannerAgent(settings, None)._sight_item(req, DAY, research.pois[0], datetime(2026, 11, 6, 9), datetime(2026, 11, 6, 10))
    days = [DayPlan(date=DAY, day_index=0, items=[sight], window_start=datetime(2026, 11, 6, 8), window_end=datetime(2026, 11, 6, 20))]
    state = {"requirements": req.model_dump(mode="json")}
    workflow._guard_public_accept(trip, days, state)
    public.retract_fact(ADMIN, public.place.id, fact.id, RetractInput(expected_version=1, reason=REASON))
    with pytest.raises(ConflictError):
        workflow._guard_public_accept(trip, days, state)


def test_knowledge_place_filter_is_exact_and_does_not_claim_untagged_private_docs(public, settings):
    """RAG 景点过滤只返回有明确关联的已发布公共版本，不靠同名正文猜关联。"""
    doc = published_document(public)
    search = KnowledgeSearchService(KnowledgeRepository(public.db), settings)
    assert search.search(A, KnowledgeQuery(query="成人票", place_id=public.place.id)).items[0].document_id == doc["id"]
    other = public.places.create(ADMIN, PlaceInput(name="合成展馆", city_code="310100"))
    assert search.search(A, KnowledgeQuery(query="成人票", place_id=other.id)).items == []


def test_public_query_http_has_no_candidate_or_identity_override(tmp_path):
    """普通登录用户可按日期查询；请求中的审核权限字段被拒绝，候选事实不泄露。"""
    def resolver(request):
        """固定合成凭据仅用于测试，不实现真实登录服务。"""
        actor = {"admin": ADMIN, "user": A}.get(request.headers.get("Authorization"))
        if actor is None:
            raise AppError("请先登录", code="unauthenticated", status_code=401)
        return actor
    app = create_app(Settings(_env_file=None, offline_demo=True, data_dir=tmp_path, auth_mode="external"), actor_resolver=resolver)
    with TestClient(app) as client:
        place = app.state.places.create(ADMIN, PlaceInput(name="公开身份", city_code="510100"))
        base = f"/api/places/{place.id}"
        assert client.get(base, params={"visit_date": DAY.isoformat()}).status_code == 401
        result = client.get(base, headers={"Authorization": "user"}, params={"visit_date": DAY.isoformat()})
        assert result.status_code == 200 and result.json()["ticket"]["status"] == "unknown"
        assert result.json()["facts"] == []
        assert client.post(base + "/query", headers={"Authorization": "user"}, json={"visit_date": DAY.isoformat(), "is_admin": True}).status_code == 422


@pytest.mark.parametrize("visit_date,start", [(date(2026, 3, 8), "02:30"), (date(2026, 11, 1), "01:30")])
def test_dst_nonexistent_or_ambiguous_times_require_clarification(public, visit_date, start):
    """夏令时跳过/重复时段不能靠 Python 默认 fold 悄悄给出确定的营业时间。"""
    doc = published_document(public)
    add_fact(public, doc, dict(fact_type="opening_hours", timezone="America/New_York",
        weekly=[dict(weekdays=[7], slots=[dict(start=start, end="04:00")])]), valid_from="2026-01-01")
    resolved = info(public, day=visit_date).opening
    assert resolved.status == "unknown" and resolved.reason == "timezone_transition_requires_clarification"


def test_repository_commit_cannot_bypass_public_guard_or_allow_publish_race(public, repo, settings, monkeypatch):
    """绕过工作流直接接受也要重查；检查期间数据库写锁阻止来源发布/撤回穿插。"""
    req, trip, runtime, research = connected_trip(public, repo)
    doc = published_document(public)
    fact, _ = add_fact(public, doc, ticket())
    add_fact(public, doc, opening())
    enrich_research(req, runtime, research)
    repo.save_evidence(research.evidence)
    sight = PlannerAgent(settings, None)._sight_item(req, DAY, research.pois[0], datetime(2026, 11, 6, 9), datetime(2026, 11, 6, 10))
    days = [DayPlan(date=DAY, day_index=0, items=[sight], window_start=datetime(2026, 11, 6, 8), window_end=datetime(2026, 11, 6, 20))]
    version = repo.save_version(ItineraryVersion(trip_id=trip.id, days=days))
    original = repo._require_public_facts_current
    def checked_while_locked(trip_id, proposed_days):
        """独立写连接零等待探测，证明核验处于正式提交的同一写锁保护中。"""
        with sqlite3.connect(repo.db.path, timeout=0) as competing:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                competing.execute("BEGIN IMMEDIATE")
        return original(trip_id, proposed_days)
    monkeypatch.setattr(repo, "_require_public_facts_current", checked_while_locked)
    repo.accept_version(trip.id, version)
    assert repo.get_trip(trip.id).accepted_version_id == version.id
    public.retract_fact(ADMIN, public.place.id, fact.id, RetractInput(expected_version=1, reason=REASON))
    next_version = repo.save_version(ItineraryVersion(trip_id=trip.id, version_number=2, days=days))
    with pytest.raises(ConflictError):
        repo.accept_version(trip.id, next_version)
    assert repo.get_trip(trip.id).accepted_version_id == version.id


def test_real_workflow_rechecks_after_pause_and_records_decorated_tool(public, service, repo, monkeypatch):
    """跑完整离线图，只替换合成 POI 输入；验证工具记录、暂停恢复和撤回后的保存拦截。"""
    from app.places.contracts import PlaceUpdate
    from tests.helpers import FULL_REQ
    public.place = public.places.update(ADMIN, public.place.id, PlaceUpdate(name="合成展馆", city_code="330100", expected_version=1,
        provider_ids=[dict(provider="amap", external_id="synthetic-poi")]))
    doc = published_document(public)
    fact, _ = add_fact(public, doc, ticket())
    add_fact(public, doc, opening())
    poi = PoiInfo(id="synthetic-poi", provider="amap", adcode="330106", name="合成展馆", indoor=True,
        location=GeoPoint(name="合成展馆", lat=30.25, lon=120.15), suggested_minutes=60)
    monkeypatch.setattr("app.agents.research.fixture_pois", lambda: [poi.model_copy(deep=True)])
    created = service.create_trip(message="", requirements=FULL_REQ)
    trip_id = created["trip"]["id"]
    planned = service.respond(trip_id, "confirm", {})
    assert planned["pending_action"]["type"] == "plan_confirmation"
    assert any(event.event_type == "tool_call" and event.payload.get("tool") == "get_place_info" for event in repo.list_events(trip_id))
    assert any(item["cost"] == 160 for day in planned["draft"]["days"] for item in day["items"] if item["type"] == "sight")
    public.retract_fact(ADMIN, public.place.id, fact.id, RetractInput(expected_version=1, reason=REASON))
    state = service.workflow.get_state(trip_id)
    assert all("ticket_group_minor" not in data for item in state.get("pois", []) for data in item.get("public_days", {}).values())
    with pytest.raises(ConflictError):
        service.respond(trip_id, "accept", {})
    assert repo.get_trip(trip_id).accepted_version_id is None
    cancelled = service.respond(trip_id, "cancel", {})
    assert cancelled["accepted_version"] is None and cancelled["pending_action"] is None
