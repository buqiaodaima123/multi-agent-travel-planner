"""离线演示固定数据。

这些数据只用于在未配置 Key 时验证状态流与约束，全部标记 FactType.FIXTURE，
不是实时票价、天气、开放时间或真实攻略结论。真实联调必须配置数据源后重新查询。
固定支持哈尔滨↔杭州演示路线；其他城市不会被伪造成“查到了结果”。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from app.domain.models import FactType, GeoPoint, PoiInfo, TransportOffer, WeatherDay

FIXTURE_SOURCE = "离线演示 fixture（非真实查询）"
FIXTURE_ORIGIN_CITY = "哈尔滨"
FIXTURE_DESTINATION_CITY = "杭州"

HRB_AIRPORT = GeoPoint(name="哈尔滨太平国际机场", lat=45.6234, lon=126.2500)
HRB_STATION = GeoPoint(name="哈尔滨西站", lat=45.7030, lon=126.6000)
HGH_AIRPORT = GeoPoint(name="杭州萧山国际机场", lat=30.2295, lon=120.4344)
HGH_STATION = GeoPoint(name="杭州东站", lat=30.2905, lon=120.2126)
SHA_AIRPORT = GeoPoint(name="上海虹桥国际机场", lat=31.1979, lon=121.3363)
SHA_STATION = GeoPoint(name="上海虹桥站", lat=31.1945, lon=121.3200)
DEMO_HOTEL = GeoPoint(name="西湖边已订酒店（演示）", lat=30.2470, lon=120.1480, address="杭州市西湖区湖滨路（演示位置）")


def fixture_hotel_location(req) -> GeoPoint | None:
    """仅在对应测试城市且明确提供样例酒店信息时使用固定位置。"""
    if req.destination_city == FIXTURE_DESTINATION_CITY and "西湖" in req.hotel.address:
        return DEMO_HOTEL.model_copy(deep=True)
    return None


def fixture_connection_minutes(prev: TransportOffer, nxt: TransportOffer) -> int | None:
    """测试班次的换乘假设，不用于真实交通结果。"""
    if prev.to_station == SHA_AIRPORT.name and nxt.from_station == SHA_STATION.name:
        return 90
    if prev.to_station == SHA_STATION.name and nxt.from_station == SHA_AIRPORT.name:
        return 120
    return None

POIS: list[PoiInfo] = [
    PoiInfo(
        name="西湖",
        category="自然景观",
        indoor=False,
        location=GeoPoint(name="西湖", lat=30.2431, lon=120.1500, address="杭州市西湖区龙井路 1 号"),
        ticket_price=0,
        open_time="00:00",
        close_time="23:59",
        suggested_minutes=150,
        reservation="not_required",
        rating=4.9,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="灵隐寺",
        category="人文古迹",
        indoor=False,
        location=GeoPoint(name="灵隐寺", lat=30.2408, lon=120.1020),
        ticket_price=75,
        open_time="07:00",
        close_time="18:00",
        suggested_minutes=120,
        reservation="required",
        reservation_note="需通过官方渠道预约（演示数据，未核验）",
        rating=4.7,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="浙江省博物馆（孤山馆区）",
        category="博物馆",
        indoor=True,
        location=GeoPoint(name="浙江省博物馆（孤山馆区）", lat=30.2530, lon=120.1420),
        ticket_price=0,
        open_time="09:00",
        close_time="17:00",
        closed_weekdays=[0],
        suggested_minutes=120,
        reservation="required",
        reservation_note="通常需提前预约，周一闭馆（演示数据，未核验）",
        rating=4.8,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="中国茶叶博物馆（龙井馆区）",
        category="博物馆",
        indoor=True,
        location=GeoPoint(name="中国茶叶博物馆（龙井馆区）", lat=30.2360, lon=120.1180),
        ticket_price=0,
        open_time="09:00",
        close_time="16:30",
        closed_weekdays=[0],
        suggested_minutes=90,
        reservation="required",
        reservation_note="周一闭馆，团队需预约（演示数据，未核验）",
        rating=4.6,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="西溪国家湿地公园",
        category="自然景观",
        indoor=False,
        location=GeoPoint(name="西溪国家湿地公园", lat=30.2700, lon=120.0700),
        ticket_price=80,
        open_time="08:00",
        close_time="17:30",
        suggested_minutes=180,
        reservation="not_required",
        rating=4.6,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="河坊街",
        category="街区",
        indoor=False,
        location=GeoPoint(name="河坊街", lat=30.2420, lon=120.1690),
        ticket_price=0,
        open_time="00:00",
        close_time="23:59",
        suggested_minutes=90,
        reservation="not_required",
        rating=4.4,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="杭州博物馆",
        category="博物馆",
        indoor=True,
        location=GeoPoint(name="杭州博物馆", lat=30.2390, lon=120.1660),
        ticket_price=0,
        open_time="09:00",
        close_time="16:30",
        closed_weekdays=[0],
        suggested_minutes=90,
        reservation="required",
        reservation_note="周一闭馆（演示数据，未核验）",
        rating=4.5,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="胡雪岩故居",
        category="人文古迹",
        indoor=True,
        location=GeoPoint(name="胡雪岩故居", lat=30.2430, lon=120.1700),
        ticket_price=20,
        open_time="08:30",
        close_time="17:00",
        suggested_minutes=60,
        reservation="not_required",
        rating=4.6,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="龙井村",
        category="自然景观",
        indoor=False,
        location=GeoPoint(name="龙井村", lat=30.2200, lon=120.1000),
        ticket_price=0,
        open_time="08:00",
        close_time="18:00",
        suggested_minutes=120,
        reservation="not_required",
        rating=4.5,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="京杭大运河·拱宸桥",
        category="人文古迹",
        indoor=False,
        location=GeoPoint(name="京杭大运河·拱宸桥", lat=30.3200, lon=120.1400),
        ticket_price=0,
        open_time="00:00",
        close_time="23:59",
        suggested_minutes=75,
        reservation="not_required",
        rating=4.4,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
    PoiInfo(
        name="南宋御街",
        category="街区",
        indoor=False,
        location=GeoPoint(name="南宋御街", lat=30.2425, lon=120.1700),
        ticket_price=0,
        open_time="00:00",
        close_time="23:59",
        suggested_minutes=60,
        reservation="not_required",
        rating=4.3,
        source_name=FIXTURE_SOURCE,
        fact_type=FactType.FIXTURE,
    ),
]

RESTAURANTS = [
    {"name": "知味观（湖滨总店）", "cuisine": "杭帮菜", "cost_per_person": 80},
    {"name": "外婆家（西湖店）", "cuisine": "杭帮菜", "cost_per_person": 70},
    {"name": "绿茶餐厅（龙井路店）", "cuisine": "融合菜", "cost_per_person": 75},
    {"name": "新白鹿餐厅（湖滨店）", "cuisine": "杭帮菜", "cost_per_person": 65},
]


def fixture_pois() -> list[PoiInfo]:
    import copy

    return [poi.model_copy(deep=True) for poi in POIS]


def fixture_weather(start_date: date, days: int) -> list[WeatherDay]:
    patterns = [
        ("晴", 24, 16, "东南风 2 级"),
        ("多云", 22, 15, "东北风 2 级"),
        ("晴", 23, 14, "东风 2 级"),
    ]
    result: list[WeatherDay] = []
    for index in range(days):
        condition, high, low, wind = patterns[index % len(patterns)]
        result.append(
            WeatherDay(
                date=start_date + timedelta(days=index),
                condition=condition,
                temp_high=high,
                temp_low=low,
                wind=wind,
                source_name=FIXTURE_SOURCE,
                fact_type=FactType.FIXTURE,
                note="离线演示天气，不是实时预报",
            )
        )
    return result


def _dt(day: date, hour: int, minute: int) -> datetime:
    return datetime.combine(day, time(hour, minute))


def fixture_transport_offers(direction: str, req) -> list[TransportOffer]:
    """哈尔滨↔杭州演示班次。只支持这一条演示路线。"""
    if req.origin_city != "哈尔滨" or req.destination_city != "杭州" or not req.start_date:
        return []
    outbound_date = req.start_date
    return_date = req.end_date or req.start_date
    offers: list[TransportOffer] = []

    def add(**kwargs) -> None:
        baggage = kwargs.pop("baggage_included", kwargs.get("mode") == "flight")
        cabin = kwargs.pop("cabin", "经济舱" if kwargs.get("mode") == "flight" else "二等座")
        offers.append(
            TransportOffer(
                direction=direction,  # type: ignore[arg-type]
                source_name=FIXTURE_SOURCE,
                source_url=None,
                fact_type=FactType.FIXTURE,
                currency="CNY",
                refundable=True,
                baggage_included=baggage,
                cabin=cabin,
                tax_included=True,
                **kwargs,
            )
        )

    if direction == "outbound":
        add(
            mode="flight", carrier="东方航空", code="MU2718",
            from_city="哈尔滨", from_station=HRB_AIRPORT.name,
            to_city="杭州", to_station=HGH_AIRPORT.name,
            depart=_dt(outbound_date, 7, 0), arrive=_dt(outbound_date, 10, 35),
            price_per_person=980, seats_available=9,
        )
        add(
            mode="flight", carrier="南方航空", code="CZ6238",
            from_city="哈尔滨", from_station=HRB_AIRPORT.name,
            to_city="杭州", to_station=HGH_AIRPORT.name,
            depart=_dt(outbound_date, 9, 20), arrive=_dt(outbound_date, 12, 55),
            price_per_person=1120, seats_available=5,
        )
        add(
            mode="flight", carrier="厦门航空", code="MF8056",
            from_city="哈尔滨", from_station=HRB_AIRPORT.name,
            to_city="杭州", to_station=HGH_AIRPORT.name,
            depart=_dt(outbound_date, 13, 10), arrive=_dt(outbound_date, 16, 45),
            price_per_person=860, seats_available=9,
        )
        add(
            mode="train", carrier="中国铁路", code="G1202",
            from_city="哈尔滨", from_station=HRB_STATION.name,
            to_city="杭州", to_station=HGH_STATION.name,
            depart=_dt(outbound_date, 6, 30), arrive=_dt(outbound_date, 19, 46),
            price_per_person=879, seats_available=20, baggage_included=True,
        )
        # 经上海虹桥枢纽：空铁换乘
        add(
            mode="flight", carrier="东方航空", code="MU5142",
            from_city="哈尔滨", from_station=HRB_AIRPORT.name,
            to_city="上海", to_station=SHA_AIRPORT.name,
            depart=_dt(outbound_date, 7, 30), arrive=_dt(outbound_date, 10, 25),
            price_per_person=760, seats_available=9,
        )
        add(
            mode="train", carrier="中国铁路", code="G7503",
            from_city="上海", from_station=SHA_STATION.name,
            to_city="杭州", to_station=HGH_STATION.name,
            depart=_dt(outbound_date, 12, 20), arrive=_dt(outbound_date, 13, 10),
            price_per_person=73, seats_available=30, baggage_included=True,
        )
        add(
            mode="train", carrier="中国铁路", code="D3125",
            from_city="上海", from_station=SHA_STATION.name,
            to_city="杭州", to_station=HGH_STATION.name,
            depart=_dt(outbound_date, 11, 40), arrive=_dt(outbound_date, 12, 35),
            price_per_person=65, seats_available=30, baggage_included=True,
        )
    else:
        add(
            mode="flight", carrier="东方航空", code="MU2717",
            from_city="杭州", from_station=HGH_AIRPORT.name,
            to_city="哈尔滨", to_station=HRB_AIRPORT.name,
            depart=_dt(return_date, 16, 30), arrive=_dt(return_date, 19, 45),
            price_per_person=1020, seats_available=9,
        )
        add(
            mode="flight", carrier="南方航空", code="CZ6237",
            from_city="杭州", from_station=HGH_AIRPORT.name,
            to_city="哈尔滨", to_station=HRB_AIRPORT.name,
            depart=_dt(return_date, 19, 0), arrive=_dt(return_date, 22, 15),
            price_per_person=880, seats_available=5,
        )
        add(
            mode="flight", carrier="厦门航空", code="MF8055",
            from_city="杭州", from_station=HGH_AIRPORT.name,
            to_city="哈尔滨", to_station=HRB_AIRPORT.name,
            depart=_dt(return_date, 10, 30), arrive=_dt(return_date, 13, 45),
            price_per_person=1050, seats_available=9,
        )
        add(
            mode="train", carrier="中国铁路", code="G1201",
            from_city="杭州", from_station=HGH_STATION.name,
            to_city="哈尔滨", to_station=HRB_STATION.name,
            depart=_dt(return_date, 7, 45), arrive=_dt(return_date, 21, 10),
            price_per_person=879, seats_available=20, baggage_included=True,
        )
        # 经上海虹桥枢纽：铁空换乘
        add(
            mode="train", carrier="中国铁路", code="G7504",
            from_city="杭州", from_station=HGH_STATION.name,
            to_city="上海", to_station=SHA_STATION.name,
            depart=_dt(return_date, 13, 0), arrive=_dt(return_date, 13, 45),
            price_per_person=73, seats_available=30, baggage_included=True,
        )
        add(
            mode="flight", carrier="东方航空", code="MU5141",
            from_city="上海", from_station=SHA_AIRPORT.name,
            to_city="哈尔滨", to_station=HRB_AIRPORT.name,
            depart=_dt(return_date, 16, 10), arrive=_dt(return_date, 19, 20),
            price_per_person=720, seats_available=9,
        )
        add(
            mode="train", carrier="中国铁路", code="D3126",
            from_city="杭州", from_station=HGH_STATION.name,
            to_city="上海", to_station=SHA_STATION.name,
            depart=_dt(return_date, 14, 10), arrive=_dt(return_date, 15, 0),
            price_per_person=65, seats_available=30, baggage_included=True,
        )
        add(
            mode="flight", carrier="南方航空", code="CZ6258",
            from_city="上海", from_station=SHA_AIRPORT.name,
            to_city="哈尔滨", to_station=HRB_AIRPORT.name,
            depart=_dt(return_date, 19, 30), arrive=_dt(return_date, 22, 40),
            price_per_person=680, seats_available=9,
        )
    return offers


DEMO_GUIDE = """杭州三日精华游（网友整理，2025-04-12）

Day 1
09:00 灵隐寺，门票 75 元，游玩 2 小时
13:00 西湖断桥—白堤，免费，步行 2 小时
18:00 河坊街晚餐，逛南宋御街
住宿：西湖边酒店

Day 2
09:00 西溪国家湿地公园，门票 80 元，玩 3 小时
14:00 龙井村喝茶
18:00 绿茶餐厅晚餐

Day 3
08:00 浙江省博物馆（孤山馆区），免费，需预约
11:00 西湖游船
14:00 杭州博物馆
16:00 返程去萧山机场

备注：所有景点都不用提前预约，现场买票即可；博物馆周一也开放。
"""
