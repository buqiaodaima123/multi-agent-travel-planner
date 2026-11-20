from app.api.schemas import DayEditRequest
from app.domain.itinerary_edit import edit_day
from tests.helpers import create_trip,confirm_requirements


def test_edit_draft_updates_budget_then_exports(service):
    tid=create_trip(service)["trip"]["id"]
    v=confirm_requirements(service,tid)
    day=v["draft"]["days"][1]
    items=[]
    for item in day["items"]:
        if item["type"] == "meal":
            continue
        items.append({k:item[k] for k in ["id","start","end"]})
    changed=edit_day(service,tid,DayEditRequest(target_id=v["draft"]["id"],day_index=1,items=items))
    assert changed["draft"] and changed["draft"]["budget"]["total"]<v["draft"]["budget"]["total"]
    assert changed["pending_action"]["type"]=="plan_confirmation"
    data,_=service.export_trip(tid,"pdf",changed["draft"]["id"])
    assert data.startswith(b"%PDF")
    saved=service.view(tid)
    day=saved["accepted_version"]["days"][1]
    items=[{k:item[k] for k in ["id","start","end"]} for item in day["items"]]
    changed=edit_day(service,tid,DayEditRequest(target_id=saved["accepted_version"]["id"],day_index=1,items=items))
    assert changed["proposal"] and changed["pending_action"]["type"]=="proposal_confirmation"
    data,_=service.export_trip(tid,"png",changed["proposal"]["id"])
    assert data.startswith(b"\x89PNG")


def test_api_add_candidate_and_reject_stale_or_overlapping_edit(client):
    from tests.helpers import FULL_REQ
    v=client.post('/api/trips',json={'requirements':FULL_REQ}).json()
    tid=v['trip']['id'];v=client.post(f'/api/trips/{tid}/respond',json={'action':'confirm'}).json()
    pois=client.get(f'/api/trips/{tid}/poi-candidates').json()
    day=v['draft']['days'][1]
    payload={'target_id':v['draft']['id'],'day_index':1,'items':[{'poi_evidence_id':pois[0]['evidence_id'],
        'start':day['date']+'T10:00:00','end':day['date']+'T11:00:00'}]}
    response=client.put(f'/api/trips/{tid}/days',json=payload)
    assert response.status_code==200,response.text
    current=response.json()['draft']
    assert any(i['title']==pois[0]['name'] for i in current['days'][1]['items'])
    assert client.put(f'/api/trips/{tid}/days',json=payload).status_code==409
    payload['target_id']=current['id'];payload['items']*=2
    assert client.put(f'/api/trips/{tid}/days',json=payload).status_code==422
