"""住宿报价的行程持久化、适用范围和核验；用户条件不因优化而被覆盖。"""
from datetime import datetime, timedelta
from math import ceil
from pydantic import ValidationError

from app.domain.models import HotelQuote, ItemType, Severity, ValidationIssue


def stay_binding(req, outbound=None, inbound=None):
    return {
        'city': req.destination_city,
        'check_in': outbound.arrive_hotel.date() if outbound and outbound.arrive_hotel else req.start_date,
        'check_out': inbound.leave_hotel.date() if inbound and inbound.leave_hotel else req.end_date,
        'rooms': req.accommodation_rooms or max(1, ceil((req.travelers.adults + req.travelers.children) / 2)),
        'travelers': req.travelers, 'spending_style': req.spending_style,
    }


def quote_error(quote, req, outbound=None, inbound=None):
    if req.hotel.booked or req.hotel.prepaid:
        return '已订或已付款酒店不能自动替换'
    if quote.price_basis == 'search_price':
        try:
            HotelQuote.model_validate(quote.model_dump())
        except ValidationError:
            return '搜索价住宿费用与房间数、晚数不一致'
    binding = stay_binding(req, outbound, inbound)
    for name, expected in binding.items():
        actual = getattr(quote, name)
        if name == 'travelers':
            actual = (actual.adults, actual.children, actual.infants)
            expected = (expected.adults, expected.children, expected.infants)
        if actual != expected:
            return '酒店报价的城市、日期、间数、人数或消费标准与本次旅行不一致'
    if (not quote.price_complete or (quote.price_basis != 'search_price' and not quote.available)
            or not quote.location.has_coordinates):
        return '酒店报价缺少完整价格、可用状态或位置'
    if quote.check_out <= quote.check_in or quote.valid_until <= quote.retrieved_at:
        return '酒店报价日期或有效期不合法'
    if quote.valid_until <= datetime.now(quote.valid_until.tzinfo):
        return '酒店报价已过期，需要重新查询'
    if quote.retrieved_at > datetime.now(quote.retrieved_at.tzinfo) + timedelta(minutes=1):
        return '酒店报价查询时间不合法'
    return ''


def same_quote(payload, quote):
    """旧报价缺省的新字段按领域默认值比较，兼容已有方案和来源快照。"""
    try:
        return HotelQuote.model_validate(payload) == quote
    except (ValidationError, TypeError):
        return False


def quote_note(quote):
    if quote.price_basis == 'search_price':
        nights = (quote.check_out - quote.check_in).days
        return (f'按飞猪搜索价 ¥{quote.nightly_price:g}/间/晚 × {quote.rooms}间 × {nights}晚'
                f' = ¥{quote.total_price:g} 核算住宿；未预订，具体房型和库存待选')
    return f'住宿采用{quote.source_name}全组报价¥{quote.total_price:g}（未预订），确认前检查有效期'


def itinerary_quote(days):
    quotes = [item.hotel_quote for day in days for item in day.items
              if item.type == ItemType.HOTEL and item.hotel_quote]
    if not quotes:
        return None
    if any(q != quotes[0] for q in quotes):
        raise ValueError('同一方案存在不一致的住宿报价')
    return quotes[0]


def quoted_lodging(req, days, outbound=None, inbound=None):
    quote = itinerary_quote(days)
    if quote is None:
        return None
    error = quote_error(quote, req, outbound, inbound)
    return {'amount': None if error else quote.total_price,
            'low': None if error else quote.total_price, 'high': None if error else quote.total_price,
            'estimated': not error and quote.price_basis == 'search_price', 'note': error or quote_note(quote)}


def requirements_with_quoted_hotel(req, quote):
    """为本次规划统一报价酒店的名称、地址和坐标，保留用户原始条件。"""
    effective = req.model_copy(deep=True)
    effective.hotel.name = quote.hotel_name
    effective.hotel.address = quote.location.address
    effective.hotel.location = quote.location.model_copy(deep=True)
    return effective


def itinerary_requirements(req, days):
    """路线计算使用方案选用的住宿位置。"""
    quote = itinerary_quote(days)
    return requirements_with_quoted_hotel(req, quote) if quote else req


def validate_quotes(req, days, evidence, outbound=None, inbound=None):
    from app.domain.models import TransportOption
    used = {ref for day in days for item in day.items for ref in item.evidence_ids}
    for ev in evidence:
        if ev.id in used and ev.kind == 'transport' and ev.payload.get('option'):
            option = TransportOption.model_validate(ev.payload['option'])
            if option.direction == 'outbound':
                outbound = option
            else:
                inbound = option
    issues = []
    for day in days:
        for item in day.items:
            if not item.hotel_quote:
                continue
            quote = item.hotel_quote
            error = quote_error(quote, req, outbound, inbound)
            sources = [ev for ev in evidence if ev.id in item.evidence_ids and ev.kind == 'hotel_quote'
                       and ev.usable and not ev.payload.get('source_unavailable')]
            if not error and not any(same_quote(ev.payload.get('quote'), quote) for ev in sources):
                error = '酒店报价缺少本次旅行可用的来源证据，或报价内容已变化'
            if item.type != ItemType.HOTEL or not item.system:
                error = '住宿报价只能由系统绑定到酒店安排'
            if error:
                issues.append(ValidationIssue(code='hotel_quote_invalid', severity=Severity.ERROR,
                    message=error, day_index=day.day_index, item_id=item.id, category='evidence',
                    owner='research', evidence_state='missing', fixable=False))
    return issues
