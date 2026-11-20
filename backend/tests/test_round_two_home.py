from datetime import timedelta

import pytest

from app.agents.coordinator import LLMDecision, apply_requirements_patch
from app.domain.models import GeoPoint, RouteLeg
from app.tools.transport_service import TransportService
from tests.helpers import FULL_REQ
from tests.test_transport_semantics import AT, offer, requirements, runtime


def test_home_location_conversation_patch_and_optional_question():
    req = requirements()
    assert 'home_location' not in {x.field for x in req.required_missing()}
    assert 'home_location' not in {x.field for x in req.recommended_missing()}  # 班次查询不主动索取家庭地址
    patch = LLMDecision.model_validate({'requirements_patch': {'home_location': {'address': '住处地址'}}})
    updated = apply_requirements_patch(req, patch.requirements_patch.to_patch())
    assert updated.home_location.address == '住处地址'
    assert 'home_location' not in {x.field for x in updated.recommended_missing()}


def test_home_location_api_patch(client):
    view = client.post('/api/trips', json={'requirements': FULL_REQ, 'message': ''}).json()
    response = client.patch(f"/api/trips/{view['trip']['id']}/requirements",
                            json={'requirements': {'home_location': {'lat': 45.7, 'lon': 126.6}}})
    assert response.status_code == 200, response.text
    assert response.json()['trip']['requirements']['home_location']['lat'] == 45.7


@pytest.mark.parametrize('target,reference', [
    (GeoPoint(name='住处', lat=45.7, lon=126.6), False),
    (GeoPoint(address='住处地址'), False), (None, True),
])
def test_refine_home_uses_actual_destination_or_marks_reference(repo, target, reference):
    class Map:
        def __init__(self):
            self.queries = []

        def geocode(self, name, city):
            self.queries.append(name)
            return GeoPoint(name=name, lat=45.7, lon=126.6)

        def driving_route(self, origin, destination):
            return RouteLeg(from_name=origin.name, to_name=destination.name, minutes=67, distance_km=22)

    req = requirements(home_location=target)
    rt = runtime(repo, req)
    amap = Map()
    service = TransportService(rt.settings, rt, amap)
    leg = offer('return', 'G2', AT, AT + timedelta(hours=2), 200)
    result = service.refine_doors(service._build_option([leg], req, 'return'), req)
    assert result.arrive_home == leg.arrive + timedelta(minutes=10 + 67)
    assert result.has_gap('home_transfer_reference_point') == reference
    if target and target.address:
        assert target.address in amap.queries
