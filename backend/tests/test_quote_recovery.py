from copy import deepcopy
from unittest.mock import patch

from app.agents.transport import TransportAgent
from app.domain.costing import accommodation_estimate
from app.domain.models import TripRequirements, TransportOffer
from app.domain.rules import build_budget
from app.tools.base import RunContext
from app.tools.transport_service import FixtureTransportProvider
from tests.helpers import FULL_REQ, create_trip


def test_real_unknown_hotel_never_uses_midpoint():
    data = deepcopy(FULL_REQ)
    data['hotel'] = {'booked': False}
    req = TripRequirements.model_validate(data)
    assert accommodation_estimate(req)['amount'] is None
    budget = build_budget(req, [], None, None)
    assert budget.accommodation == 0
    assert not budget.complete
    assert any('酒店实时报价未取得' in reason for reason in budget.incomplete_reasons)


def test_partial_prices_keep_time_compatible_candidates(service):
    from app.tools.transport_service import TransportService
    trip_id = create_trip(service)['trip']['id']
    req = service.repo.require_trip(trip_id).requirements
    req.budget = 1000
    service.repo.create_run('partial-price',trip_id,'offline_demo','v2')
    rt = RunContext(service.repo,trip_id,'partial-price',settings=service.settings)
    original = FixtureTransportProvider.search
    def prices(self,direction,req):
        values = original(self,direction,req)
        for offer in values:
            offer.price_complete = False
            offer.quote_provider = 'synthetic'
            offer.quote_price_basis = 'adult'
            offer.availability_status = 'available'
        return values
    with patch.object(FixtureTransportProvider,'search',prices):
        bundle = TransportAgent(service.settings,rt).plan(req)
    assert bundle.outbound and bundle.inbound
    assert bundle.outbound.arrive_hotel < bundle.inbound.leave_hotel
    assert not bundle.outbound.price_complete and not bundle.inbound.price_complete
    assert not any(f.get('code') == 'no_feasible_option' for f in bundle.failures)


def test_missing_hotel_quote_is_actionable_wait_not_exception(service, monkeypatch):
    from app.agents.transport import TransportAgent
    from app.workflow.graph import TripWorkflow
    from app.domain.models import new_id
    trip_id = create_trip(service)['trip']['id']
    trip = service.repo.require_trip(trip_id)
    trip.requirements.hotel.booked = False
    trip.requirements.hotel.total_price = None
    trip.requirements.hotel.price_per_night = None
    service.repo.save_trip(trip)
    run = new_id('run')
    service.repo.create_run(run,trip_id,'offline_demo','v2')
    state = service.workflow._base_state(trip,run,'')
    monkeypatch.setattr(service.workflow.settings, 'offline_demo', False)
    real_req = TripRequirements.model_validate(trip.requirements.model_dump(mode='json'))
    rt = RunContext(service.repo,trip_id,run,settings=service.settings)
    # 引用明确的演示交通数据，只验证缺住宿报价时的业务分支。
    local_settings = service.settings.model_copy(update={'offline_demo': True})
    bundle = TransportAgent(local_settings,rt).plan(real_req)
    monkeypatch.setattr('app.agents.transport.TransportAgent.plan',lambda *args,**kwargs:bundle)
    result = service.workflow.transport_node(state)
    pending = service.repo.require_trip(trip_id).pending_action
    assert pending['type'] == 'hotel_quote_required'
    assert pending['data']['actions'] == ['edit_hotel','retry']
    assert result['outbound'] and result['inbound']
    assert service.workflow._route_transport(result) == 'end'
    assert service.repo.require_trip(trip_id).stage.value == 'collecting'
