"""全国通用排程约束；所有地图响应是明确的合成数据。"""
from datetime import timedelta

import pytest

from app.agents.research import ResearchResult
from app.config import Settings
from app.domain.models import DayPlan, ItineraryItem, Trip, GeoPoint
from app.tools.base import RunContext
from app.tools.local_routes import enrich_local_routes
from tests.test_local_routes import Map, request, AT, HOTEL, SIGHT


def setup(repo, *, hours=8, items=None):
    req=request()
    trip=repo.create_trip(Trip(requirements=req))
    repo.create_run('schedule',trip.id,'real','v2')
    runtime=RunContext(repo,trip.id,'schedule',settings=Settings(_env_file=None))
    activity=ItineraryItem(type='sight',title='景点',start=AT+timedelta(minutes=30),
                          end=AT+timedelta(hours=2),location=SIGHT)
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=hours),
                items=items or [activity])
    return req,runtime,day,ResearchResult()


@pytest.mark.parametrize('city',['十堰','海口','喀什','西宁','齐齐哈尔','景洪'])
def test_routes_are_owned_by_code_and_do_not_depend_on_city_name(repo,city):
    req,rt,day,research=setup(repo)
    req.destination_city=city
    # 无坐标、陌生标题、超出窗口的模型接驳都不能与真实接驳并存。
    day.items.extend([ItineraryItem(type='transfer',title='公交 83 分钟 → 景点',
        start=AT-timedelta(hours=1),end=AT,location=None,cost=99),
        ItineraryItem(type='transfer',title='另一种模型描述',start=AT,end=AT+timedelta(minutes=10),location=SIGHT,cost=99)])
    enrich_local_routes(req,[day],research,rt,Map())
    transfers=[i for i in day.items if i.type=='transfer']
    assert len(transfers)==2 and sum(i.cost for i in transfers)==12
    assert all(i.system and i.route_key for i in transfers)
    assert all(a.end<=b.start for a,b in zip(day.items,day.items[1:]))


def test_repeated_enrichment_is_idempotent_and_does_not_charge_twice(repo):
    req,rt,day,research=setup(repo)
    enrich_local_routes(req,[day],research,rt,Map())
    before=day.model_dump()
    enrich_local_routes(req,[day],research,rt,Map())
    assert day.model_dump()==before


def test_activity_without_location_is_shifted_after_previous_activity(repo):
    req,rt,day,research=setup(repo)
    day.items.append(ItineraryItem(type='meal',title='午餐',start=AT+timedelta(hours=1),
        end=AT+timedelta(hours=1,minutes=45)))
    enrich_local_routes(req,[day],research,rt,Map())
    sight=next(i for i in day.items if i.type=='sight')
    meal=next(i for i in day.items if i.type=='meal')
    assert meal.start>=sight.end and meal.minutes==45


def test_overfull_optional_activity_becomes_alternative_and_meal_is_preserved(repo):
    req,rt,day,research=setup(repo,hours=2)
    meal=ItineraryItem(type='meal',title='必要午餐',start=AT+timedelta(hours=2),end=AT+timedelta(hours=3),location=HOTEL)
    day.items.append(meal)
    enrich_local_routes(req,[day],research,rt,Map())
    assert len(day.alternatives)==1 and day.alternatives[0].type=='sight'
    assert any(i.id==meal.id for i in day.items)
    assert not any(i.type=='sight' for i in day.items)


def test_system_and_locked_transfers_are_preserved(repo):
    fixed=ItineraryItem(type='transfer',title='用户锁定接驳',start=AT+timedelta(minutes=20),
        end=AT+timedelta(hours=1),locked=True)
    system=ItineraryItem(type='transport',title='系统干线',start=AT-timedelta(hours=2),end=AT,system=True)
    req,rt,day,research=setup(repo)
    day.items.extend([fixed,system])
    snapshots={i.id:i.model_dump() for i in (fixed,system)}
    enrich_local_routes(req,[day],research,rt,Map())
    assert {i.id:i.model_dump() for i in day.items if i.id in snapshots}==snapshots
    assert next(i for i in day.items if i.type=='sight').start>=fixed.end


def test_explicit_destination_cannot_be_silently_dropped(repo):
    req,rt,day,research=setup(repo,hours=1)
    req.destination_landmarks=['景点']
    enrich_local_routes(req,[day],research,rt,Map())
    assert any(i.type=='sight' for i in day.items)
    assert not day.alternatives  # 后续核验报告无可行窗口，不能假装满足用户要求。


def test_model_time_anchor_cannot_cross_locked_barrier(repo):
    fixed=ItineraryItem(type='transfer',title='用户锁定安排',start=AT+timedelta(hours=3),
                        end=AT+timedelta(hours=4),locked=True)
    sight=ItineraryItem(type='sight',title='可移动活动',start=AT+timedelta(hours=3),
                        end=AT+timedelta(hours=4),location=SIGHT)
    req,rt,day,research=setup(repo,items=[fixed,sight])
    enrich_local_routes(req,[day],research,rt,Map())
    assert next(i for i in day.items if i.id==sight.id).start>=fixed.end
    assert next(i for i in day.items if i.id==fixed.id)==fixed


def test_soft_model_idle_gaps_are_compacted_before_losing_necessary_meal(repo):
    meal=ItineraryItem(type='meal',title='必要用餐',start=AT+timedelta(hours=4),
                       end=AT+timedelta(hours=4,minutes=30),location=HOTEL)
    req,rt,day,research=setup(repo,hours=1,items=[meal])
    enrich_local_routes(req,[day],research,rt,Map())
    actual=next(i for i in day.items if i.id==meal.id)
    assert day.window_start<=actual.start<actual.end<=day.window_end
    assert actual.minutes==meal.minutes and not day.alternatives
