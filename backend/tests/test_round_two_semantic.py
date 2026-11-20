import pytest

from app.agents.validator import ValidatorAgent
from app.domain.issues import route_issues
from app.domain.models import ValidationIssue
from tests.helpers import create_trip


@pytest.mark.parametrize('code,expected', [
    ('schedule_too_rushed', 'needs_user_decision'),
    ('sight_without_evidence', 'evidence_insufficient'),
])
def test_model_only_problem_has_accurate_exit(service, monkeypatch, code, expected):
    trip_id = create_trip(service)['trip']['id']
    service.respond(trip_id, 'confirm', {})
    state = service.workflow.get_state(trip_id)
    issue = ValidationIssue(code=code, severity='error', source='agent', fixable=False, message='合成核验问题')
    monkeypatch.setattr(ValidatorAgent, 'validate', lambda *args, **kwargs: route_issues([issue]))
    result = service.workflow.validator_node(state)
    assert result['error_code'] == expected
    assert not result['needs_repair']
