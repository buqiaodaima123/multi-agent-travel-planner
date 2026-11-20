"""把旅行范围、具体游玩目标与可查询的城市分开。"""
import re

REGIONS=set("新疆 西藏 内蒙古 宁夏 广西 香港 澳门 台湾 黑龙江 吉林 辽宁 河北 河南 山东 山西 陕西 甘肃 青海 四川 云南 贵州 湖南 湖北 安徽 江苏 浙江 江西 福建 广东 海南".split())


def is_region(name):
    return re.sub(r"(维吾尔自治区|壮族自治区|回族自治区|自治区|特别行政区|省)$","",name.strip()) in REGIONS


def landmark_names(message):
    return list(dict.fromkeys(re.findall(r"(?:想去|去|游览|游玩|看看)([\u4e00-\u9fff]{2,12}?(?:湖|山|景区|古城|公园|博物馆))",message)))


def map_destination(client,req):
    anchors=[]
    for name in req.destination_landmarks:
        response=client._request('/place/text',{'keywords':name,'city':req.destination_region,'citylimit':'false','offset':'10','extensions':'all'})
        candidates=[p for p in response.get('pois',[]) if p.get('location') and p.get('name') in {name,name+'景区',name+'风景区',name+'风景名胜区'}]
        if len(candidates)!=1:return {}
        p=candidates[0];lon,lat=map(float,p['location'].split(','))
        city=p.get('adname') if str(p.get('adname','')).endswith('市') else p.get('cityname')
        if not isinstance(city,str) or not city:return {}
        anchors.append({'name':p['name'],'city':city,'province':p.get('pname',''),'provider_id':p.get('id'),
            'location':{'name':p['name'],'lat':lat,'lon':lon,'address':p.get('address','')}})
    if not anchors or len({p['city'] for p in anchors})>1:return {}
    city=anchors[0]['city'].removesuffix('市')
    return {'city':city,'access_cities':[city],'anchors':anchors,
        'source':'高德地图地点定位','note':'先按所属城市查询交通；景区与机场/车站之间的接驳另行计算'}


def resolve_intent(req,message,amap,runtime):
    if not req.destination_landmarks:req.destination_landmarks=landmark_names(message)
    if is_region(req.destination_city):req.destination_region=req.destination_city
    if not req.destination_landmarks:return []
    signature='|'.join([req.destination_region,*req.destination_landmarks])
    if req.destination_details.get('signature')==signature:return []
    if amap is None:return [f"已记下想去{'、'.join(req.destination_landmarks)}。地图定位服务暂不可用，无法核实到达城市和接驳路线，请稍后重试。"]
    from app.tools.adapters import create_destination_tool
    call=runtime.invoke_tool('coordinator',create_destination_tool(amap,lambda:req,trip_id=runtime.trip_id),{})
    if not call.ok or not call.data or not call.data.get('city'):
        return [f"地图暂未返回{'、'.join(req.destination_landmarks)}的唯一匹配地点，请补充景区全名或所在区域；之前的日期和偏好会保留。"]
    req.destination_city=call.data['city']
    req.destination_details={**call.data,'signature':signature}
    runtime.event('coordinator','destination_resolved',f"已定位{'、'.join(req.destination_landmarks)}，将按所属城市查询交通",payload={'resolution':req.destination_details})
    return []
