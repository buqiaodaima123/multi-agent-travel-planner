from copy import deepcopy

from tests.helpers import planned_trip


def test_running_view_keeps_applied_snapshot(service):
    view = planned_trip(service)
    trip_id = view['trip']['id']
    applied = deepcopy(view['condition_versions'])
    service._jobs[trip_id] = {'running': True, 'view': view}
    try:
        running = service.view(trip_id)['condition_versions']
        assert running['applied'] == applied['applied']
        assert running['applied_version_id'] == applied['applied_version_id']
        assert running['computing'] is not None
    finally:
        service._jobs.pop(trip_id)
