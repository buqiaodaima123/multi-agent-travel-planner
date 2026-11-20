"""经过真实人工确认与仓储提交验收报价刷新，服务数据全部为合成 fixture 派生。"""

from datetime import timedelta

import pytest

from app.domain.models import FactType, now_local
from app.errors import ConflictError, ToolError
from app.tools.transport_contracts import ResponseContract
from app.tools.transport_service import FixtureTransportProvider
from tests.helpers import create_trip
from tests.test_mcp_transport import SYNTHETIC_CONTRACT


def prepare(service, settings, monkeypatch):
    """生成带外部契约标识的合成草案，并用可控时钟模拟用户隔一段时间后确认。"""
    from app.tools import transport_freshness
    clock = [now_local()]
    control = {"delta": 0, "failure": False}
    settings.tripmate_contracts = {"getFlightPriceByCities": SYNTHETIC_CONTRACT}
    contract = ResponseContract.model_validate(SYNTHETIC_CONTRACT).fingerprint()
    original_search = FixtureTransportProvider.search
    def query(provider, direction, req):
        """候选保持原有日期、窗口、人数；只改变当前测试明确指定的价格或失败状态。"""
        if control["failure"]:
            raise ToolError("mcp_timeout", "合成刷新故障")
        offers = original_search(provider, direction, req)
        for offer in offers:
            offer.fact_type = FactType.TOOL_FACT
            offer.quote_provider = "tripmatch"
            offer.quote_contract = contract
            offer.quote_price_basis = "adult"
            offer.availability_status = "available"
            offer.retrieved_at = clock[0]
            offer.refresh_after = clock[0] + timedelta(minutes=5)
            offer.price_per_person += control["delta"]
        return offers
    monkeypatch.setattr(FixtureTransportProvider, "search", query)
    monkeypatch.setattr(transport_freshness, "now_local", lambda: clock[0])
    view = create_trip(service)
    trip_id = view["trip"]["id"]
    waiting = service.respond(trip_id, "confirm", {})
    assert waiting["draft"] and waiting["pending_action"]["type"] == "plan_confirmation"
    clock[0] += timedelta(minutes=6)
    return trip_id, waiting["draft"]["id"], clock, control


def test_unchanged_refresh_accepts_same_business_content(service, settings, monkeypatch):
    """同条款只更新依据；确认后检查点不能继续保留已经过期的报价时间。"""
    trip_id, version_id, clock, _ = prepare(service, settings, monkeypatch)
    accepted = service.respond(trip_id, "accept", {})
    assert accepted["accepted_version"]["id"] == version_id
    state = service.workflow.get_state(trip_id)
    assert state["outbound"]["segments"][0]["refresh_after"] > clock[0].isoformat()
    assert service.repo.get_version(version_id).transport_snapshot["sources"]


@pytest.mark.parametrize('change', ['faster', 'slower', 'price', 'mode', 'station'])
def test_route_refresh_preserves_only_verified_existing_buffer(service, change):
    from app.domain.models import TransportOption
    from app.tools.transport_freshness import preserve_reserved_transfer_windows, business_terms
    trip = create_trip(service)['trip']['id']
    service.respond(trip, 'confirm', {})
    original = TransportOption.model_validate(service.workflow.get_state(trip)['inbound'])
    old = next(s for s in original.door_to_door if s.kind == 'transfer')
    old.fact_type, old.evidence_id = FactType.TOOL_FACT, 'route_old'
    fresh = original.model_copy(deep=True)
    new = next(s for s in fresh.door_to_door if s.kind == 'transfer')
    new.evidence_id = 'route_fresh'
    new.start += timedelta(minutes=1)
    fresh.leave_hotel = new.start
    if change == 'slower':
        new.start = old.start - timedelta(minutes=1)
    elif change == 'price':
        new.cost += 1
    elif change == 'mode':
        new.mode = 'walk'
    elif change == 'station':
        fresh.segments[0].from_station += '新站'
    before = fresh.model_dump(mode='json')
    assert preserve_reserved_transfer_windows(original, fresh) == (change == 'faster')
    if change == 'faster':
        assert business_terms(fresh) == business_terms(original)
        assert fresh.leave_hotel == original.leave_hotel
        assert new.evidence_id == 'route_fresh' and '接驳预留' in new.note
    else:
        assert fresh.model_dump(mode='json') == before


def test_changed_quote_creates_new_draft_and_requires_new_confirmation(service, settings, monkeypatch):
    """用户对旧草案的接受不能自动批准新价格，图重新规划后再次暂停。"""
    trip_id, old_id, _, control = prepare(service, settings, monkeypatch)
    control["delta"] = 50
    changed = service.respond(trip_id, "accept", {})
    assert changed["accepted_version"] is None
    assert changed["pending_action"]["type"] == "plan_confirmation"
    assert changed["draft"]["id"] != old_id
    assert service.repo.get_version(old_id).status.value == "rejected"
    final = service.respond(trip_id, "accept", {})
    assert final["accepted_version"]["id"] == changed["draft"]["id"]


def test_failed_refresh_invalidates_old_positive_evidence(service, settings, monkeypatch):
    """刷新失败不能恢复旧积极结论，也不会产生正式版本。"""
    trip_id, _, _, control = prepare(service, settings, monkeypatch)
    control["failure"] = True
    with pytest.raises(ConflictError):
        service.respond(trip_id, "accept", {})
    assert service.repo.require_trip(trip_id).accepted_version_id is None
    assert any(evidence.payload.get("source_unavailable") for evidence in service.repo.list_evidence(trip_id)
               if evidence.kind == "transport")


def test_supplier_balance_failure_preserves_draft_and_does_not_accept(service,settings,monkeypatch):
    trip_id,version_id,_,_=prepare(service,settings,monkeypatch)
    def no_balance(*args):raise ToolError('mcp_supplier_insufficient_balance','余额不足')
    monkeypatch.setattr(FixtureTransportProvider,'search',no_balance)
    with pytest.raises(ConflictError,match='余额不足') as caught:service.respond(trip_id,'accept',{})
    assert caught.value.code=='mcp_supplier_insufficient_balance'
    assert service.repo.require_trip(trip_id).accepted_version_id is None
    assert service.repo.get_version(version_id).status.value=='draft'


@pytest.mark.parametrize("changed", [False, True])
def test_local_revision_keeps_frozen_transport_and_rechecks_it(service, settings, monkeypatch, changed):
    """只改第二天仍核对冻结首末日的真实依据；新价格不能借局部确认覆盖旧正式行程。"""
    trip_id, _, clock, control = prepare(service, settings, monkeypatch)
    clock[0] -= timedelta(minutes=6)
    accepted = service.respond(trip_id, "accept", {})
    original_id = accepted["accepted_version"]["id"]
    proposal = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    proposal = service.execute_conditions(trip_id)
    assert proposal["pending_action"]["type"] == "proposal_confirmation"
    clock[0] += timedelta(minutes=6)
    control["delta"] = 50 if changed else 0
    if changed:
        with pytest.raises(ConflictError):
            service.respond(trip_id, "accept", {})
        assert service.repo.require_trip(trip_id).accepted_version_id == original_id
    else:
        final = service.respond(trip_id, "accept", {})
        assert final["accepted_version"]["id"] != original_id
        assert final["accepted_version"]["revision_scope"] == [1]


def test_expired_locked_quote_cannot_be_replaced_during_local_edit(service, settings, monkeypatch):
    """进入局部修改时就已到期的冻结报价先刷新，不把另一组新候选混入旧日期。"""
    trip_id, _, clock, control = prepare(service, settings, monkeypatch)
    clock[0] -= timedelta(minutes=6)
    original = service.respond(trip_id, "accept", {})["accepted_version"]["id"]
    clock[0] += timedelta(minutes=6)
    control["delta"] = 50
    with pytest.raises(ConflictError) as error:
        service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
        service.execute_conditions(trip_id)
    assert error.value.code == "transport_locked_conflict"
    assert service.repo.require_trip(trip_id).accepted_version_id == original


@pytest.mark.parametrize("change", ["requirements", "source", "deleted_source"])
def test_atomic_commit_checks_current_transport_snapshot(service, settings, monkeypatch, change):
    """直接调用仓储也必须在正式写事务中比较原始快照，避免最后一刻来源改变后提交旧结论。"""
    trip_id, version_id, clock, _ = prepare(service, settings, monkeypatch)
    clock[0] -= timedelta(minutes=6)
    version = service.repo.get_version(version_id)
    assert version.transport_snapshot["sources"]
    if change == "requirements":
        trip = service.repo.require_trip(trip_id)
        trip.requirements.budget = 7777
        service.repo.save_trip(trip)
    else:
        identity = next(iter(version.transport_snapshot["sources"]))
        if change == "source":
            evidence = service.repo.get_evidence(identity)
            evidence.payload["option"]["segments"][0]["price_per_person"] += 1
            service.repo.save_evidence([evidence])
        else:
            with service.repo.db.connect() as conn:
                conn.execute("DELETE FROM evidence WHERE id=?", (identity,))
    with pytest.raises(ConflictError) as error:
        service.repo.accept_version(trip_id, version)
    assert error.value.code == "transport_snapshot_changed"
    assert service.repo.require_trip(trip_id).accepted_version_id is None
