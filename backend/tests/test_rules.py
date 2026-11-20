from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.agents.coordinator import normalize_requirements
from app.domain.models import (
    BudgetBreakdown,
    BudgetScope,
    DayPlan,
    ItemType,
    ItineraryItem,
    Severity,
    TripRequirements,
)
from app.domain.rules import (
    build_budget,
    check_revision_scope,
    check_requirements,
    diff_days,
    validate_itinerary,
)
from tests.helpers import FULL_REQ, make_poi_evidence, sight, simple_day


def _req(**overrides) -> TripRequirements:
    data = dict(FULL_REQ)
    data.update(overrides)
    return normalize_requirements(TripRequirements.model_validate(data))


def test_destination_is_requested_instead_of_defaulting_to_test_city():
    req = normalize_requirements(TripRequirements(origin_city="北京"))
    assert req.destination_city == ""
    assert "destination_city" in {field.field for field in req.required_missing()}
    specified = _req(origin_city="北京", destination_city="成都")
    assert specified.destination_city == "成都"


def _windows(req):
    return {
        0: (datetime.combine(req.start_date, time(14, 15)), datetime.combine(req.start_date, time(20, 30))),
        1: (datetime.combine(req.start_date, time(9, 0)), datetime.combine(req.start_date, time(20, 30))),
        2: (datetime.combine(req.end_date, time(9, 0)), datetime.combine(req.end_date, time(11, 50))),
    }


def test_date_inconsistency_is_detected():
    req = _req(end_date="2026-11-05")
    codes = {issue.code for issue in check_requirements(req)}
    assert "date_inconsistent" in codes


def test_earliest_departure_must_be_on_start_date():
    req = _req(earliest_departure="2026-11-07T06:30")
    codes = {issue.code for issue in check_requirements(req)}
    assert "earliest_departure_date_mismatch" in codes


def test_time_overlap_is_error():
    req = _req()
    evidence = make_poi_evidence()
    d0 = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [
            sight("西湖", datetime.combine(req.start_date, time(14, 30)), datetime.combine(req.start_date, time(16, 30)), evidence.id),
            sight("灵隐寺", datetime.combine(req.start_date, time(16, 0)), datetime.combine(req.start_date, time(17, 30)), evidence.id),
        ],
    )
    d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [])
    d2 = simple_day(2, req.end_date, *_windows(req)[2], [])
    budget = BudgetBreakdown(total=0, limit=6000).recompute(2)
    issues = validate_itinerary(req, [d0, d1, d2], budget, [evidence], windows=_windows(req))
    assert any(issue.code == "item_overlap" and issue.severity == Severity.ERROR for issue in issues)


def test_outside_playable_window_is_error():
    req = _req()
    evidence = make_poi_evidence()
    d0 = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [sight("西湖", datetime.combine(req.start_date, time(9, 0)), datetime.combine(req.start_date, time(10, 0)), evidence.id)],
    )
    d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [])
    d2 = simple_day(2, req.end_date, *_windows(req)[2], [])
    budget = BudgetBreakdown(total=0, limit=6000).recompute(2)
    issues = validate_itinerary(req, [d0, d1, d2], budget, [evidence], windows=_windows(req))
    assert any(issue.code == "outside_playable_window" for issue in issues)


def test_sight_without_evidence_is_error():
    req = _req()
    item = ItineraryItem(
        type=ItemType.SIGHT,
        title="自己编的景点",
        start=datetime.combine(req.start_date, time(15, 0)),
        end=datetime.combine(req.start_date, time(16, 0)),
        fact_type="model_estimate",
    )
    d0 = simple_day(0, req.start_date, *_windows(req)[0], [item])
    d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [])
    d2 = simple_day(2, req.end_date, *_windows(req)[2], [])
    budget = BudgetBreakdown(total=0, limit=6000).recompute(2)
    issues = validate_itinerary(req, [d0, d1, d2], budget, [], windows=_windows(req))
    assert any(issue.code == "sight_without_evidence" for issue in issues)


def test_budget_exceeded_and_per_person_scope():
    req = _req(budget=1000)
    evidence = make_poi_evidence(ticket=500)
    d0 = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [sight("西湖", datetime.combine(req.start_date, time(15, 0)), datetime.combine(req.start_date, time(17, 0)), evidence.id, cost=1000)],
    )
    d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [])
    d2 = simple_day(2, req.end_date, *_windows(req)[2], [])
    budget = BudgetBreakdown(meals=2000, limit=1000).recompute(2)
    issues = validate_itinerary(req, [d0, d1, d2], budget, [evidence], windows=_windows(req))
    assert any(issue.code == "budget_exceeded" for issue in issues)

    per_person = _req(budget=3000, budget_scope=BudgetScope.PER_PERSON)
    assert per_person.budget_limit_group() == 6000


def test_budget_sums_from_items_and_options():
    req = _req()
    evidence = make_poi_evidence()
    d0 = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [
            sight("西湖", datetime.combine(req.start_date, time(15, 0)), datetime.combine(req.start_date, time(17, 0)), evidence.id, cost=100),
            ItineraryItem(
                type=ItemType.MEAL,
                title="晚餐",
                start=datetime.combine(req.start_date, time(18, 0)),
                end=datetime.combine(req.start_date, time(19, 0)),
                cost=120,
            ),
            ItineraryItem(
                type=ItemType.TRANSFER,
                title="打车",
                start=datetime.combine(req.start_date, time(14, 15)),
                end=datetime.combine(req.start_date, time(14, 35)),
                cost=30,
            ),
        ],
    )
    budget = build_budget(req, [d0], None, None)
    assert budget.tickets == 100
    assert budget.meals == 120
    assert budget.local_transport == 30
    assert budget.accommodation == 1800
    assert budget.total == 2050
    assert not budget.complete
    assert any("住宿" in reason or "交通" in reason for reason in budget.incomplete_reasons)


def test_scope_violation_and_locked_hotel():
    req = _req()
    evidence = make_poi_evidence()
    base_d0 = simple_day(0, req.start_date, *_windows(req)[0], [sight("西湖", datetime.combine(req.start_date, time(15, 0)), datetime.combine(req.start_date, time(17, 0)), evidence.id)])
    base_d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [sight("灵隐寺", datetime.combine(req.start_date, time(10, 0)), datetime.combine(req.start_date, time(12, 0)), evidence.id)])
    base_d2 = simple_day(2, req.end_date, *_windows(req)[2], [])
    changed_d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [sight("西溪", datetime.combine(req.start_date, time(10, 0)), datetime.combine(req.start_date, time(12, 0)), evidence.id)])
    issues = check_revision_scope([base_d0, base_d1, base_d2], [base_d0, changed_d1, base_d2], [0])
    assert any(issue.code == "scope_violation" for issue in issues)

    hotel = ItineraryItem(
        type=ItemType.HOTEL,
        title="已订酒店",
        start=datetime.combine(req.start_date, time(14, 0)),
        end=datetime.combine(req.start_date, time(14, 15)),
        locked=True,
    )
    base_with_hotel = simple_day(0, req.start_date, *_windows(req)[0], [hotel])
    issues2 = check_revision_scope([base_with_hotel], [simple_day(0, req.start_date, *_windows(req)[0], [])], [0])
    assert any(issue.code == "locked_hotel_changed" for issue in issues2)


def test_diff_added_removed_modified():
    req = _req()
    evidence = make_poi_evidence()
    base = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [
            sight("西湖", datetime.combine(req.start_date, time(15, 0)), datetime.combine(req.start_date, time(17, 0)), evidence.id),
            sight("灵隐寺", datetime.combine(req.start_date, time(18, 0)), datetime.combine(req.start_date, time(19, 0)), evidence.id),
        ],
    )
    new = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [
            sight("西湖", datetime.combine(req.start_date, time(14, 30)), datetime.combine(req.start_date, time(16, 30)), evidence.id),
            sight("西溪", datetime.combine(req.start_date, time(18, 0)), datetime.combine(req.start_date, time(19, 30)), evidence.id, cost=80),
        ],
    )
    summary = diff_days([base], [new], [0])
    assert summary.added_count == 1
    assert summary.removed_count == 1
    assert summary.modified_count == 1
    assert summary.cost_delta == 80
    assert summary.days[0].changed is True


def test_day_count_mismatch():
    req = _req()
    evidence = make_poi_evidence()
    day = simple_day(0, req.start_date, *_windows(req)[0], [])
    budget = BudgetBreakdown(total=0, limit=6000).recompute(2)
    issues = validate_itinerary(req, [day], budget, [evidence], windows=_windows(req))
    assert any(issue.code == "day_count_mismatch" for issue in issues)

def test_unverified_reservation_is_warning_not_fact():
    req = _req()
    evidence = make_poi_evidence()
    evidence.payload["reservation"] = "unknown"
    d0 = simple_day(
        0,
        req.start_date,
        *_windows(req)[0],
        [sight("西湖", datetime.combine(req.start_date, time(15, 0)), datetime.combine(req.start_date, time(17, 0)), evidence.id)],
    )
    d1 = simple_day(1, req.start_date.replace(day=7), *_windows(req)[1], [])
    d2 = simple_day(2, req.end_date, *_windows(req)[2], [])
    budget = BudgetBreakdown(total=0, limit=6000).recompute(2)
    issues = validate_itinerary(req, [d0, d1, d2], budget, [evidence], windows=_windows(req))
    assert any(issue.code == "reservation_unverified" and issue.severity == Severity.WARNING for issue in issues)

def test_duration_must_match_dates():
    req = _req(duration_days=4, end_date="2026-11-08")
    codes = {issue.code for issue in check_requirements(req)}
    assert "date_duration_mismatch" in codes
