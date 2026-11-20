from app.agents.research import ResearchAgent,ResearchResult
from app.config import Settings
from app.domain.models import Trip,TripRequirements,PoiInfo,GeoPoint
from app.tools.base import RunContext


def test_hotel_and_restaurant_candidates_are_real_map_results_not_bookings(repo,store):
    settings=Settings(_env_file=None,offline_demo=False)
    req=TripRequirements(destination_city="博乐",destination_landmarks=["赛里木湖"])
    trip=repo.create_trip(Trip(requirements=req));repo.create_run("amenities",trip.id,"real","v2")
    runtime=RunContext(repo,trip.id,"amenities",settings=settings)
    queries=[]
    class Map:
        def poi_search(self,keywords,city,limit):
            queries.append((keywords,city))
            name="湖边酒店" if "酒店" in keywords else "湖边餐厅"
            return [PoiInfo(name=name,category="住宿服务" if "酒店" in keywords else "餐饮服务",
                            location=GeoPoint(name=name,lat=44.6,lon=81.2),rating=4.5)]
    result=ResearchResult()
    ResearchAgent(settings,store,Map())._collect_stays_meals(req,runtime,result)
    assert req.hotel.name=="湖边酒店" and req.hotel.location.lat==44.6
    assert not req.hotel.booked and req.hotel.total_price is None
    assert result.restaurants[0].name=="湖边餐厅"
    assert {e.kind for e in result.evidence}=={"restaurant","hotel"}
    assert all("赛里木湖" in query for query,city in queries)
