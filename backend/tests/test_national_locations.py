"""全国目录与通用枢纽选择，不访问真实网络。"""
import httpx
import pytest

from app.config import Settings
from app.errors import ToolError
from app.tools.national_locations import NationalLocations, parse_admin, parse_stations


@pytest.mark.parametrize('query',['起点','起点站','起点火车站','AAA'])
def test_rail_station_uses_official_facility_identity_before_map_query(query):
    from app.tools.national_locations import canonical_station_name
    c,_=catalog()
    assert canonical_station_name(query,catalog=c)=='起点站'


def test_city_or_airport_code_cannot_be_silently_used_as_a_rail_station():
    from app.tools.national_locations import canonical_station_name
    c,_=catalog()
    with pytest.raises(ToolError) as error:canonical_station_name('不存在的站',catalog=c)
    assert error.value.code=='rail_station_identity_unverified'


def district(name,code,level,center,children=None):
    return {'name':name,'adcode':code,'level':level,'center':center,'districts':children or []}


def tree():
    return {'districts':[district('中国','100000','country','104,35',[
        district('甲省','210000','province','120,30',[
            district('起点市','210100','city','120,30'),district('近邻市','210200','city','121,30'),
            district('终点市','210300','city','125,30'),district('枢纽市','210400','city','123,30'),
            district('同名县','210501','district','122,30')]),
        district('乙省','220000','province','120,40',[
            district('同名县','220501','district','122,40')])])]}


class Admin:
    def __init__(self):self.calls=[]
    def _request(self,path,args):
        self.calls.append((path,args))
        return tree()


def catalog():
    client=Admin()
    transport=httpx.MockTransport(lambda req:httpx.Response(200,text="var station_names ='@q|起点|AAA|qidian|qd|0|1|起点|||@s|枢纽|BBB|shuniu|sn|1|2|枢纽|||';"))
    return NationalLocations(Settings(_env_file=None),client=client,transport=transport,cache={}),client


def test_full_tree_preserves_hierarchy_and_reuses_public_catalog():
    c,client=catalog()
    assert c.resolve_city('起点').code=='210100'
    assert c.resolve_city('甲省起点市').id==c.resolve_city('起点市').id
    assert c.resolve_city('甲省同名县').kind=='district'
    assert len(client.calls)==1 and client.calls[0][1]['subdistrict']=='3'


def test_same_name_county_is_ambiguous_without_province():
    c,_=catalog()
    with pytest.raises(ToolError) as exc:c.resolve_city('同名县')
    assert exc.value.code=='location_ambiguous'
    assert len(exc.value.details['candidates'])==2


def test_station_codes_and_source_city_group_are_not_iata_codes():
    c,_=catalog()
    rows=c.stations()
    assert len(rows)==2 and rows[0].id=='12306:AAA'
    assert rows[0].city=='起点' and rows[0].kind=='station'
    assert rows[0].lat is None  # 不从站名猜坐标。


@pytest.mark.parametrize('text',["alert('x')", "var station_names ='@a|站|123';",
    "var station_names ='@x|站|AAA|x|x|0|1|城|||';evil();"])
def test_unrecognized_station_scripts_are_rejected(text):
    with pytest.raises(ToolError):parse_stations(text)


def test_unknown_city_is_not_replaced_by_nearby_city():
    c,_=catalog()
    with pytest.raises(ToolError) as exc:c.resolve_city('不存在的城市')
    assert exc.value.code=='location_not_found'


def test_hubs_use_source_geography_and_explicit_user_scope():
    c,_=catalog();origin=c.resolve_city('起点');target=c.resolve_city('终点')
    choices=c.hubs(origin,target,limit=3)
    assert choices and all(x.id not in {origin.id,target.id} for x in choices)
    assert [x.name for x in c.hubs(origin,target,allowed=['枢纽市'])]==['枢纽市']
    assert all(x.source for x in choices)


def test_administrative_response_cannot_silently_merge_conflicting_codes():
    data=tree();data['districts'][0]['districts'][0]['districts'].append(
        district('不同名市','210100','city','121,31'))
    with pytest.raises(ToolError) as exc:parse_admin(data)
    assert exc.value.code=='location_catalog_conflict'


def test_missing_station_service_is_not_reported_as_no_stations():
    c,_=catalog();c.transport=httpx.MockTransport(lambda req:httpx.Response(503))
    with pytest.raises(ToolError) as exc:c.stations()
    assert exc.value.code=='station_catalog_unavailable'
