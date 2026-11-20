from app.domain.destination import map_destination, is_region, resolve_intent
from app.domain.models import TripRequirements


def test_province_is_scope_not_a_transport_city():
    req=TripRequirements(destination_city="新疆")
    assert is_region("新疆维吾尔自治区") and not is_region("北京市")
    question=next(m.question for m in req.required_missing() if m.field=="destination_scope")
    assert "推荐路线" in question and "哪个城市" not in question


def test_named_landmark_uses_map_identity_and_coordinates():
    class Map:
        def _request(self,path,params):
            assert path=="/place/text" and params["keywords"]=="赛里木湖"
            return {"pois":[{"id":"poi1","name":"赛里木湖","location":"81.2,44.6","cityname":"博尔塔拉蒙古自治州","adname":"博乐市","pname":"新疆维吾尔自治区"}]}
    req=TripRequirements(destination_city="新疆",destination_region="新疆",destination_landmarks=["赛里木湖"])
    found=map_destination(Map(),req)
    assert found["city"]=="博乐" and found["anchors"][0]["location"]["lon"]==81.2
    assert req.destination_city=="新疆"  # 查询结果不会自行冒充用户已确认的条件。


def test_ambiguous_landmark_does_not_pick_first_result():
    class Map:
        def _request(self,*args):
            return {"pois":[{"name":"西湖","location":"120.1,30.2"},{"name":"西湖","location":"116.2,23.6"}]}
    assert map_destination(Map(),TripRequirements(destination_landmarks=["西湖"]))=={}


def test_shanghai_flight_code_supports_city_suffix_and_explicit_override(monkeypatch):
    from app.config import Settings
    from app.tools.tripmatch import flight_code
    from app.tools.aviation_locations import AviationLocationResolver,AviationLocation
    def resolve(self,name):
        return AviationLocation(query=name,code="HRB" if name=="哈尔滨" else "SHA",city_code="HRB" if name=="哈尔滨" else "SHA",
                                name=name,kind="city",retrieved_at="2026-10-31T10:00:00")
    monkeypatch.setattr(AviationLocationResolver,"resolve",resolve)
    settings=Settings(_env_file=None)
    assert flight_code("上海",settings)=="SHA"
    assert flight_code("上海市",settings)=="SHA"
    assert flight_code(" 上海市 ",settings)=="SHA"
    assert flight_code("哈尔滨",settings)=="HRB"
    assert flight_code("上海",settings.model_copy(update={"tripmate_city_codes":{"上海":"PVG"}}))=="PVG"


def test_transport_query_failure_does_not_ask_user_to_relax_constraints():
    from app.agents.transport import TransportBundle,failure_presentation
    from app.domain.models import TransportPlan
    failed={"direction":"outbound","code":"transport_city_code_required","message":"航空城市编码未匹配"}
    bundle=TransportBundle(outbound_plan=TransportPlan(direction="outbound",failures=[failed]),
        return_plan=TransportPlan(direction="return"),failures=[failed,
        {"code":"no_selected_outbound","message":"去程没有满足约束的方案"}])
    result=failure_presentation(bundle)
    assert result["type"]=="transport_query_failed" and result["title"]=="交通查询未完成"
    assert "无需因此修改" in result["message"] and len(result["failures"])==1
    assert not any("放宽" in suggestion for suggestion in result["suggestions"])


def test_completed_query_with_infeasible_options_keeps_constraint_message():
    from app.agents.transport import TransportBundle,failure_presentation
    from app.domain.models import TransportPlan
    failed={"code":"no_feasible_option","message":"到达时间超过最晚回家时间"}
    bundle=TransportBundle(outbound_plan=TransportPlan(direction="outbound",failures=[failed]),
        return_plan=TransportPlan(direction="return"),failures=[failed])
    assert failure_presentation(bundle)["type"]=="constraint_conflict"
