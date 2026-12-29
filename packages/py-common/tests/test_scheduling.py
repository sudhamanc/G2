"""Unit and property tests for galaxy_common.scheduling (task 1.1).

Spec refs: orchestration › The SLA basis is the committed date with lead time
as the fallback; orchestration › At-Risk is derived from the forecast against
the SLA basis; project-management › Sites, services and milestones carry a
derived status. ADR-0040 (one shared pure derivation module).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from hypothesis import given
from hypothesis import strategies as st

import galaxy_common.testing as scheduling_testing
from galaxy_common import scheduling

PLAN_ITEM_STATES = (
    "pending",
    "ready",
    "running",
    "waiting",
    "fallout",
    "rolled_over",
    "completed",
    "failed",
    "skipped",
    "cancelled",
    "compensated",
)
BASIS = datetime(2027, 2, 20, tzinfo=UTC)
ACCEPTANCE = datetime(2027, 1, 15, tzinfo=UTC)


def _plan_facts(
    *,
    state: str | None = "running",
    acceptance_date: datetime | None = ACCEPTANCE,
    lead_time_days: int = 14,
    committed_date: datetime | None = None,
    forecast_date: datetime | None = None,
    actual_date: datetime | None = None,
) -> scheduling.PlanItemFacts:
    return scheduling.PlanItemFacts(
        state=state,
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        committed_date=committed_date,
        forecast_date=forecast_date,
        actual_date=actual_date,
    )


# ---------------------------------------------------------------------------
# SLA basis
# ---------------------------------------------------------------------------


def test_sla_basis_falls_back_to_acceptance_plus_lead_time() -> None:
    basis = scheduling.sla_basis(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        committed_date=None,
    )
    assert basis.basis_date == datetime(2027, 1, 29, tzinfo=UTC)
    assert basis.source is scheduling.DateSource.lead_time_fallback


def test_sla_basis_uses_committed_date_when_set() -> None:
    committed = datetime(2027, 2, 20, tzinfo=UTC)
    basis = scheduling.sla_basis(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        committed_date=committed,
    )
    assert basis.basis_date == committed
    assert basis.source is scheduling.DateSource.committed


def test_sla_basis_anchors_acceptance_to_utc_midnight() -> None:
    # 2027-01-15T14:30+02:00 == 2027-01-15T12:30Z -> UTC calendar date 2027-01-15.
    basis = scheduling.sla_basis(
        acceptance_date=datetime(
            2027, 1, 15, 14, 30, tzinfo=timezone(timedelta(hours=2))
        ),
        lead_time_days=14,
        committed_date=None,
    )
    assert basis.basis_date == datetime(2027, 1, 29, tzinfo=UTC)
    assert basis.source is scheduling.DateSource.lead_time_fallback

    late_day = scheduling.sla_basis(
        acceptance_date=datetime(2027, 1, 15, 23, 30, tzinfo=UTC),
        lead_time_days=14,
        committed_date=None,
    )
    assert late_day.basis_date == datetime(2027, 1, 29, tzinfo=UTC)


def test_sla_basis_has_no_date_or_source_without_acceptance_or_commitment() -> None:
    basis = scheduling.sla_basis(
        acceptance_date=None,
        lead_time_days=14,
        committed_date=None,
    )
    assert basis.basis_date is None
    assert basis.source is None


def test_public_vocabularies_and_state_sets() -> None:
    assert {item.value for item in scheduling.DateSource} == {
        "committed",
        "leadTimeFallback",
    }
    assert {item.value for item in scheduling.PlanDateStatus} == {
        "onTrack",
        "atRisk",
        "overdue",
        "complete",
        "notApplicable",
    }
    assert {item.value for item in scheduling.ProjectDerivedStatus} == {
        "complete",
        "cancelled",
        "rejected",
        "jeopardyHeld",
        "overdue",
        "atRisk",
        "onTrack",
    }
    assert scheduling.CLASSIFIED_FINAL_PLAN_ITEM_STATES == frozenset(
        {"completed", "failed", "skipped", "cancelled", "compensated"}
    )
    assert scheduling.COMPLETED_STATES == frozenset({"completed"})
    assert scheduling.NOT_APPLICABLE_STATES == frozenset(
        {"failed", "skipped", "cancelled", "compensated"}
    )


# ---------------------------------------------------------------------------
# effective_completion and derive_plan_item
# ---------------------------------------------------------------------------


def test_effective_completion_prefers_actual_date() -> None:
    actual = datetime(2027, 2, 10, 12, tzinfo=UTC)
    assert (
        scheduling.effective_completion(
            actual_date=actual,
            effective_forecast_date=datetime(2027, 2, 20, tzinfo=UTC),
        )
        == actual
    )


def test_effective_completion_falls_back_to_forecast() -> None:
    forecast = datetime(2027, 2, 20, tzinfo=UTC)
    assert (
        scheduling.effective_completion(
            actual_date=None, effective_forecast_date=forecast
        )
        == forecast
    )
    assert (
        scheduling.effective_completion(actual_date=None, effective_forecast_date=None)
        is None
    )


def test_derive_plan_item_committed_basis_at_risk_strict_default() -> None:
    derived = scheduling.derive_plan_item(
        facts=_plan_facts(
            committed_date=BASIS,
            forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        ),
        now=datetime(2027, 2, 19, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert derived.sla_basis_date == BASIS
    assert derived.sla_basis_source is scheduling.DateSource.committed
    assert derived.effective_forecast_date == datetime(2027, 2, 25, tzinfo=UTC)
    assert derived.at_risk is True
    assert derived.overdue is False
    assert derived.derived_status is scheduling.PlanDateStatus.at_risk


def test_derive_plan_item_forecast_on_or_before_basis_is_not_at_risk() -> None:
    on_basis = scheduling.derive_plan_item(
        facts=_plan_facts(committed_date=BASIS, forecast_date=BASIS),
        now=datetime(2027, 2, 19, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert on_basis.at_risk is False
    assert on_basis.derived_status is scheduling.PlanDateStatus.on_track

    before_basis = scheduling.derive_plan_item(
        facts=_plan_facts(
            committed_date=BASIS,
            forecast_date=datetime(2027, 2, 18, tzinfo=UTC),
        ),
        now=datetime(2027, 2, 19, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert before_basis.at_risk is False
    assert before_basis.derived_status is scheduling.PlanDateStatus.on_track


def test_derive_plan_item_ten_day_window_and_reset_to_zero() -> None:
    facts = _plan_facts(
        committed_date=BASIS,
        forecast_date=datetime(2027, 2, 18, tzinfo=UTC),
    )
    now = datetime(2027, 2, 19, tzinfo=UTC)

    wide = scheduling.derive_plan_item(facts=facts, now=now, at_risk_window_days=10)
    assert wide.at_risk is True
    assert wide.derived_status is scheduling.PlanDateStatus.at_risk

    reset = scheduling.derive_plan_item(facts=facts, now=now, at_risk_window_days=0)
    assert reset.at_risk is False
    assert reset.derived_status is scheduling.PlanDateStatus.on_track


def test_derive_plan_item_overdue_never_at_risk() -> None:
    facts = _plan_facts(
        committed_date=BASIS,
        forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        state="running",
    )
    derived = scheduling.derive_plan_item(
        facts=facts,
        now=datetime(2027, 2, 21, tzinfo=UTC),
        at_risk_window_days=10,
    )
    assert derived.overdue is True
    assert derived.at_risk is False
    assert derived.derived_status is scheduling.PlanDateStatus.overdue

    within_window = scheduling.derive_plan_item(
        facts=_plan_facts(
            committed_date=BASIS,
            forecast_date=datetime(2027, 2, 15, tzinfo=UTC),
        ),
        now=datetime(2027, 2, 21, tzinfo=UTC),
        at_risk_window_days=10,
    )
    assert within_window.overdue is True
    assert within_window.at_risk is False
    assert within_window.derived_status is scheduling.PlanDateStatus.overdue


def test_derive_plan_item_at_basis_instant_is_not_yet_overdue() -> None:
    derived = scheduling.derive_plan_item(
        facts=_plan_facts(
            committed_date=BASIS,
            forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        ),
        now=BASIS,
        at_risk_window_days=0,
    )
    assert derived.overdue is False
    assert derived.at_risk is True
    assert derived.derived_status is scheduling.PlanDateStatus.at_risk


def test_derive_plan_item_completed_records_actual_date() -> None:
    actual = datetime(2027, 2, 22, tzinfo=UTC)
    derived = scheduling.derive_plan_item(
        facts=_plan_facts(
            state="completed",
            committed_date=BASIS,
            forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
            actual_date=actual,
        ),
        now=datetime(2027, 2, 23, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert derived.effective_forecast_date == actual
    assert derived.at_risk is False
    assert derived.overdue is False
    assert derived.derived_status is scheduling.PlanDateStatus.complete


def test_derive_plan_item_final_states_are_not_applicable_and_never_overdue() -> None:
    for state in ("failed", "skipped", "cancelled", "compensated"):
        derived = scheduling.derive_plan_item(
            facts=_plan_facts(
                state=state,
                committed_date=BASIS,
                forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
            ),
            now=datetime(2027, 2, 21, tzinfo=UTC),
            at_risk_window_days=0,
        )
        assert derived.overdue is False
        assert derived.at_risk is False
        assert derived.derived_status is scheduling.PlanDateStatus.not_applicable


def test_derive_plan_item_rolled_over_continues_in_flight() -> None:
    facts = _plan_facts(
        state="rolled_over",
        committed_date=BASIS,
        forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    before = scheduling.derive_plan_item(
        facts=facts,
        now=datetime(2027, 2, 19, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert before.at_risk is True
    assert before.overdue is False
    assert before.derived_status is scheduling.PlanDateStatus.at_risk

    after = scheduling.derive_plan_item(
        facts=facts,
        now=datetime(2027, 2, 21, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert after.overdue is True
    assert after.at_risk is False
    assert after.derived_status is scheduling.PlanDateStatus.overdue

    on_track = scheduling.derive_plan_item(
        facts=_plan_facts(
            state="rolled_over",
            committed_date=BASIS,
            forecast_date=datetime(2027, 2, 15, tzinfo=UTC),
        ),
        now=datetime(2027, 2, 19, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert on_track.derived_status is scheduling.PlanDateStatus.on_track


def test_derive_plan_item_lead_time_fallback_basis() -> None:
    derived = scheduling.derive_plan_item(
        facts=_plan_facts(
            state="running",
            acceptance_date=ACCEPTANCE,
            lead_time_days=14,
            committed_date=None,
            forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
        ),
        now=datetime(2027, 1, 20, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert derived.sla_basis_date == datetime(2027, 1, 29, tzinfo=UTC)
    assert derived.sla_basis_source is scheduling.DateSource.lead_time_fallback
    assert derived.at_risk is False
    assert derived.derived_status is scheduling.PlanDateStatus.on_track


def test_derive_plan_item_missing_basis_or_forecast_is_on_track() -> None:
    no_basis = scheduling.derive_plan_item(
        facts=_plan_facts(
            acceptance_date=None,
            committed_date=None,
            forecast_date=None,
        ),
        now=datetime(2027, 2, 21, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert no_basis.sla_basis_date is None
    assert no_basis.sla_basis_source is None
    assert no_basis.overdue is False
    assert no_basis.at_risk is False
    assert no_basis.derived_status is scheduling.PlanDateStatus.on_track


@given(
    forecast_offset_days=st.integers(min_value=-30, max_value=30),
    now_offset_days=st.integers(min_value=-30, max_value=30),
    at_risk_window_days=st.integers(min_value=0, max_value=60),
    state=st.sampled_from(PLAN_ITEM_STATES),
)
def test_property_plan_item_derived_status_and_flags(
    forecast_offset_days: int,
    now_offset_days: int,
    at_risk_window_days: int,
    state: str,
) -> None:
    forecast = BASIS + timedelta(days=forecast_offset_days)
    now = BASIS + timedelta(days=now_offset_days)
    facts = _plan_facts(committed_date=BASIS, forecast_date=forecast, state=state)
    derived = scheduling.derive_plan_item(
        facts=facts, now=now, at_risk_window_days=at_risk_window_days
    )

    if state in scheduling.COMPLETED_STATES:
        assert derived.at_risk is False
        assert derived.overdue is False
        assert derived.derived_status is scheduling.PlanDateStatus.complete
        return
    if state in scheduling.NOT_APPLICABLE_STATES:
        assert derived.at_risk is False
        assert derived.overdue is False
        assert derived.derived_status is scheduling.PlanDateStatus.not_applicable
        return

    expected_overdue = now > BASIS
    assert derived.overdue is expected_overdue
    if expected_overdue:
        assert derived.at_risk is False
        assert derived.derived_status is scheduling.PlanDateStatus.overdue
        return

    threshold = (
        BASIS - timedelta(days=at_risk_window_days)
        if at_risk_window_days > 0
        else BASIS
    )
    expected_at_risk = forecast > threshold
    assert derived.at_risk is expected_at_risk
    expected_status = (
        scheduling.PlanDateStatus.at_risk
        if expected_at_risk
        else scheduling.PlanDateStatus.on_track
    )
    assert derived.derived_status is expected_status


@given(
    forecast_offset_days=st.integers(min_value=-30, max_value=30),
    now_offset_days=st.integers(min_value=-30, max_value=30),
)
def test_property_at_risk_window_ten_then_reset_to_zero(
    forecast_offset_days: int, now_offset_days: int
) -> None:
    forecast = BASIS + timedelta(days=forecast_offset_days)
    now = BASIS + timedelta(days=now_offset_days)
    facts = _plan_facts(committed_date=BASIS, forecast_date=forecast, state="running")

    strict = scheduling.derive_plan_item(facts=facts, now=now, at_risk_window_days=0)
    wide = scheduling.derive_plan_item(facts=facts, now=now, at_risk_window_days=10)
    reset = scheduling.derive_plan_item(facts=facts, now=now, at_risk_window_days=0)

    assert reset.at_risk is strict.at_risk
    if strict.at_risk:
        assert wide.at_risk is True
    if not strict.overdue:
        assert wide.at_risk is (forecast > BASIS - timedelta(days=10))


# ---------------------------------------------------------------------------
# Product and plan-item forecasts, site lead time
# ---------------------------------------------------------------------------


def _product_facts(
    key: str,
    *,
    depends_on: tuple[str, ...] = (),
    lead_time_days: int = 14,
    effective_completion: datetime | None = None,
) -> scheduling.ProductFacts:
    return scheduling.ProductFacts(
        key=key,
        depends_on=depends_on,
        lead_time_days=lead_time_days,
        effective_completion=effective_completion,
    )


def _item_facts(
    key: str,
    *,
    product_key: str = "P",
    state: str | None = "pending",
    forecast_date: datetime | None = None,
    actual_date: datetime | None = None,
) -> scheduling.ItemFacts:
    return scheduling.ItemFacts(
        key=key,
        product_key=product_key,
        state=state,
        forecast_date=forecast_date,
        actual_date=actual_date,
    )


def test_product_forecasts_independent_product_is_acceptance_plus_lead_time() -> None:
    forecasts = scheduling.product_forecasts(
        acceptance_date=ACCEPTANCE,
        products=[_product_facts("A")],
        lead_time_days=14,
    )
    assert forecasts == {"A": datetime(2027, 1, 29, tzinfo=UTC)}


def test_product_forecasts_dependent_product_uses_prerequisite_effective_completion() -> (
    None
):
    products = [
        _product_facts("A", effective_completion=datetime(2027, 2, 20, tzinfo=UTC)),
        _product_facts("B", depends_on=("A",)),
    ]
    forecasts = scheduling.product_forecasts(
        acceptance_date=ACCEPTANCE,
        products=products,
        lead_time_days=14,
    )
    assert forecasts == {
        "A": datetime(2027, 1, 29, tzinfo=UTC),
        "B": datetime(2027, 3, 6, tzinfo=UTC),
    }


def test_product_forecasts_dependent_product_falls_back_to_prerequisite_forecast() -> (
    None
):
    products = [
        _product_facts("A"),
        _product_facts("B", depends_on=("A",)),
    ]
    forecasts = scheduling.product_forecasts(
        acceptance_date=ACCEPTANCE,
        products=products,
        lead_time_days=14,
    )
    assert forecasts == {
        "A": datetime(2027, 1, 29, tzinfo=UTC),
        "B": datetime(2027, 2, 12, tzinfo=UTC),
    }


def test_product_forecasts_acceptance_floor_clamps_early_completion() -> None:
    products = [
        _product_facts("A", effective_completion=datetime(2027, 1, 10, tzinfo=UTC)),
        _product_facts("B", depends_on=("A",)),
    ]
    forecasts = scheduling.product_forecasts(
        acceptance_date=ACCEPTANCE,
        products=products,
        lead_time_days=14,
    )
    assert forecasts["B"] == datetime(2027, 1, 29, tzinfo=UTC)


def test_product_forecasts_cycle_is_safe() -> None:
    products = [
        _product_facts("A", depends_on=("B",)),
        _product_facts("B", depends_on=("A",)),
    ]
    forecasts = scheduling.product_forecasts(
        acceptance_date=ACCEPTANCE,
        products=products,
        lead_time_days=14,
    )
    assert set(forecasts) == {"A", "B"}


def test_product_forecasts_empty_products() -> None:
    assert (
        scheduling.product_forecasts(
            acceptance_date=ACCEPTANCE,
            products=[],
            lead_time_days=14,
        )
        == {}
    )


def test_plan_item_forecasts_independent_item_is_acceptance_plus_lead_time() -> None:
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={},
        products={"P": ()},
        items=[_item_facts("pi-a")],
    )
    assert forecasts == {"pi-a": datetime(2027, 1, 29, tzinfo=UTC)}


def test_plan_item_forecasts_late_completion_recomputes_downstream() -> None:
    items = [
        _item_facts(
            "pi-a",
            state="completed",
            forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
            actual_date=datetime(2027, 2, 20, tzinfo=UTC),
        ),
        _item_facts(
            "pi-b", state="running", forecast_date=datetime(2027, 1, 29, tzinfo=UTC)
        ),
        _item_facts(
            "pi-c", state="running", forecast_date=datetime(2027, 1, 29, tzinfo=UTC)
        ),
        _item_facts(
            "pi-d", state="running", forecast_date=datetime(2027, 1, 29, tzinfo=UTC)
        ),
    ]
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={"pi-b": ("pi-a",), "pi-c": ("pi-b",)},
        products={"P": ()},
        items=items,
    )
    assert forecasts == {
        "pi-a": datetime(2027, 2, 20, tzinfo=UTC),
        "pi-b": datetime(2027, 2, 20, tzinfo=UTC),
        "pi-c": datetime(2027, 2, 20, tzinfo=UTC),
        "pi-d": datetime(2027, 1, 29, tzinfo=UTC),
    }


def test_plan_item_forecasts_early_completion_stays_at_product_floor() -> None:
    items = [
        _item_facts(
            "pi-a",
            state="completed",
            forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
            actual_date=datetime(2027, 1, 20, tzinfo=UTC),
        ),
        _item_facts(
            "pi-b", state="running", forecast_date=datetime(2027, 1, 29, tzinfo=UTC)
        ),
    ]
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={"pi-b": ("pi-a",)},
        products={"P": ()},
        items=items,
    )
    assert forecasts["pi-b"] == datetime(2027, 1, 29, tzinfo=UTC)


def test_plan_item_forecasts_dependent_product_forecasts_after_prerequisite() -> None:
    items = [
        _item_facts("pi-a1", product_key="A", state="pending"),
        _item_facts("pi-b1", product_key="B", state="pending"),
    ]
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={},
        products={"A": (), "B": ("A",)},
        items=items,
    )
    assert forecasts == {
        "pi-a1": datetime(2027, 1, 29, tzinfo=UTC),
        "pi-b1": datetime(2027, 2, 12, tzinfo=UTC),
    }


def test_plan_item_forecasts_late_prerequisite_product_slips_dependent_product() -> (
    None
):
    items = [
        _item_facts(
            "pi-a1",
            product_key="A",
            state="completed",
            forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
            actual_date=datetime(2027, 2, 20, tzinfo=UTC),
        ),
        _item_facts("pi-b1", product_key="B", state="pending"),
    ]
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={},
        products={"A": (), "B": ("A",)},
        items=items,
    )
    assert forecasts["pi-a1"] == datetime(2027, 2, 20, tzinfo=UTC)
    assert forecasts["pi-b1"] == datetime(2027, 3, 6, tzinfo=UTC)


def test_plan_item_forecasts_completed_item_forecast_equals_actual_date() -> None:
    actual = datetime(2027, 2, 10, 12, tzinfo=UTC)
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={},
        products={"P": ()},
        items=[
            _item_facts(
                "pi-1",
                state="completed",
                forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
                actual_date=actual,
            )
        ],
    )
    assert forecasts["pi-1"] == actual


def test_plan_item_forecasts_completed_item_ignores_dependency_forecast() -> None:
    items = [
        _item_facts(
            "pi-a",
            state="completed",
            actual_date=datetime(2027, 1, 20, tzinfo=UTC),
        ),
        _item_facts(
            "pi-b",
            state="completed",
            actual_date=datetime(2027, 1, 25, tzinfo=UTC),
        ),
    ]
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={"pi-b": ("pi-a",)},
        products={"P": ()},
        items=items,
    )
    assert forecasts["pi-b"] == datetime(2027, 1, 25, tzinfo=UTC)


def test_plan_item_forecasts_without_acceptance_or_forecasts_are_none() -> None:
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=None,
        lead_time_days=14,
        dependencies={},
        products={"P": ()},
        items=[_item_facts("pi-x")],
    )
    assert forecasts == {"pi-x": None}


def test_plan_item_forecasts_item_cycle_is_safe() -> None:
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={"pi-a": ("pi-b",), "pi-b": ("pi-a",)},
        products={"P": ()},
        items=[_item_facts("pi-a"), _item_facts("pi-b")],
    )
    assert set(forecasts) == {"pi-a", "pi-b"}


def test_site_lead_time_days_independent_products_is_default_lead_time() -> None:
    products = [_product_facts("A"), _product_facts("B")]
    assert scheduling.site_lead_time_days(products=products) == 14


def test_site_lead_time_days_relies_on_chain_sums_lead_times() -> None:
    products = [
        _product_facts("A"),
        _product_facts("B", depends_on=("A",)),
    ]
    assert scheduling.site_lead_time_days(products=products) == 28


def test_site_lead_time_days_three_level_chain() -> None:
    products = [
        _product_facts("A"),
        _product_facts("B", depends_on=("A",)),
        _product_facts("C", depends_on=("B",)),
    ]
    assert scheduling.site_lead_time_days(products=products) == 42


def test_site_lead_time_days_empty_products_is_zero() -> None:
    assert scheduling.site_lead_time_days(products=[]) == 0


def test_site_lead_time_days_cycle_is_bounded() -> None:
    products = [
        _product_facts("A", depends_on=("B",)),
        _product_facts("B", depends_on=("A",)),
    ]
    assert scheduling.site_lead_time_days(products=products) >= 14


@given(
    lead_time_days=st.integers(min_value=1, max_value=365),
    count=st.integers(min_value=1, max_value=6),
)
def test_property_site_lead_time_independent_products(
    lead_time_days: int, count: int
) -> None:
    products = [
        _product_facts(f"P{i}", lead_time_days=lead_time_days) for i in range(count)
    ]
    assert scheduling.site_lead_time_days(products=products) == lead_time_days


@given(
    lead_time_days=st.integers(min_value=1, max_value=365),
    levels=st.integers(min_value=1, max_value=6),
)
def test_property_site_lead_time_chain(lead_time_days: int, levels: int) -> None:
    products = [
        _product_facts(
            f"P{i}",
            depends_on=() if i == 0 else (f"P{i - 1}",),
            lead_time_days=lead_time_days,
        )
        for i in range(levels)
    ]
    assert scheduling.site_lead_time_days(products=products) == lead_time_days * levels


@given(
    lead_time_days=st.integers(min_value=1, max_value=60),
    levels=st.integers(min_value=1, max_value=6),
)
def test_property_dependent_product_forecast_accumulates_lead_time(
    lead_time_days: int, levels: int
) -> None:
    products = [
        _product_facts(
            f"P{i}",
            depends_on=() if i == 0 else (f"P{i - 1}",),
            lead_time_days=lead_time_days,
        )
        for i in range(levels)
    ]
    forecasts = scheduling.product_forecasts(
        acceptance_date=ACCEPTANCE,
        products=products,
        lead_time_days=lead_time_days,
    )
    for i in range(levels):
        assert forecasts[f"P{i}"] == ACCEPTANCE + timedelta(
            days=lead_time_days * (i + 1)
        )


@given(actual_offset_days=st.integers(min_value=0, max_value=40))
def test_property_completion_early_versus_late(actual_offset_days: int) -> None:
    floor = ACCEPTANCE + timedelta(days=14)
    actual = ACCEPTANCE + timedelta(days=actual_offset_days)
    items = [
        _item_facts("pi-a", state="completed", actual_date=actual),
        _item_facts("pi-b", state="running"),
    ]
    forecasts = scheduling.plan_item_forecasts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        dependencies={"pi-b": ("pi-a",)},
        products={"P": ()},
        items=items,
    )
    assert forecasts["pi-a"] == actual
    assert forecasts["pi-b"] == max(floor, actual)


# ---------------------------------------------------------------------------
# Project-management derived status, forecast roll-up and site aggregation
# ---------------------------------------------------------------------------


def _project_facts(
    *,
    order_state: str = "inProgress",
    acceptance_date: datetime | None = ACCEPTANCE,
    lead_time_days: int = 14,
    committed_date: datetime | None = BASIS,
    complete: bool = False,
    computed_forecast_date: datetime | None = None,
    forecast_override_date: datetime | None = None,
) -> scheduling.ProjectFacts:
    return scheduling.ProjectFacts(
        order_state=order_state,
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        committed_date=committed_date,
        complete=complete,
        computed_forecast_date=computed_forecast_date,
        forecast_override_date=forecast_override_date,
    )


def _service_facts(
    key: str,
    *,
    depends_on: tuple[str, ...] = (),
    computed_forecast_date: datetime | None = None,
    forecast_override_date: datetime | None = None,
    actual_date: datetime | None = None,
    complete: bool = False,
) -> scheduling.ServiceFacts:
    return scheduling.ServiceFacts(
        key=key,
        depends_on=depends_on,
        computed_forecast_date=computed_forecast_date,
        forecast_override_date=forecast_override_date,
        actual_date=actual_date,
        complete=complete,
    )


def test_derive_project_status_forecast_past_basis_is_at_risk() -> None:
    facts = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    status = scheduling.derive_project_status(
        facts=facts,
        now=datetime(2027, 2, 19, tzinfo=UTC),
        at_risk_window_days=0,
    )
    assert status is scheduling.ProjectDerivedStatus.at_risk


def test_derive_project_status_strict_default_window_zero() -> None:
    on_basis = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=BASIS,
    )
    assert (
        scheduling.derive_project_status(
            facts=on_basis,
            now=datetime(2027, 2, 19, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.on_track
    )
    before_basis = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 15, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=before_basis,
            now=datetime(2027, 2, 19, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.on_track
    )


def test_derive_project_status_ten_day_window_and_reset_to_zero() -> None:
    facts = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 18, tzinfo=UTC),
    )
    now = datetime(2027, 2, 19, tzinfo=UTC)
    assert (
        scheduling.derive_project_status(facts=facts, now=now, at_risk_window_days=10)
        is scheduling.ProjectDerivedStatus.at_risk
    )
    assert (
        scheduling.derive_project_status(facts=facts, now=now, at_risk_window_days=0)
        is scheduling.ProjectDerivedStatus.on_track
    )


def test_derive_project_status_overdue_after_basis_never_at_risk() -> None:
    facts = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    status = scheduling.derive_project_status(
        facts=facts,
        now=datetime(2027, 2, 21, tzinfo=UTC),
        at_risk_window_days=10,
    )
    assert status is scheduling.ProjectDerivedStatus.overdue


def test_derive_project_status_at_basis_instant_is_at_risk_not_overdue() -> None:
    facts = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    status = scheduling.derive_project_status(
        facts=facts,
        now=BASIS,
        at_risk_window_days=0,
    )
    assert status is scheduling.ProjectDerivedStatus.at_risk


def test_derive_project_status_complete_wins_precedence() -> None:
    facts = _project_facts(
        order_state="cancelled",
        committed_date=BASIS,
        complete=True,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=facts,
            now=datetime(2027, 3, 1, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.complete
    )


def test_derive_project_status_cancelled_order_is_cancelled_and_never_overdue() -> None:
    facts = _project_facts(
        order_state="cancelled",
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=facts,
            now=datetime(2027, 3, 1, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.cancelled
    )


def test_derive_project_status_rejected_for_rejected_or_failed_order() -> None:
    for order_state in ("rejected", "failed"):
        facts = _project_facts(
            order_state=order_state,
            committed_date=BASIS,
            computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        )
        assert (
            scheduling.derive_project_status(
                facts=facts,
                now=datetime(2027, 3, 1, tzinfo=UTC),
                at_risk_window_days=0,
            )
            is scheduling.ProjectDerivedStatus.rejected
        )


def test_derive_project_status_held_order_is_jeopardy_held() -> None:
    facts = _project_facts(
        order_state="held",
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=facts,
            now=datetime(2027, 3, 1, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.jeopardy_held
    )


def test_derive_project_status_committed_date_replaces_lead_time_fallback() -> None:
    fallback_facts = _project_facts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        committed_date=None,
        computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=fallback_facts,
            now=datetime(2027, 1, 30, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.overdue
    )
    committed_facts = _project_facts(
        acceptance_date=ACCEPTANCE,
        lead_time_days=14,
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=committed_facts,
            now=datetime(2027, 1, 30, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.on_track
    )


def test_derive_project_status_lead_time_fallback_anchors_acceptance() -> None:
    acceptance = datetime(2027, 1, 15, 13, 45, tzinfo=UTC)
    on_basis = _project_facts(
        acceptance_date=acceptance,
        lead_time_days=14,
        committed_date=None,
        computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=on_basis,
            now=datetime(2027, 1, 28, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.on_track
    )
    slipping = _project_facts(
        acceptance_date=acceptance,
        lead_time_days=14,
        committed_date=None,
        computed_forecast_date=datetime(2027, 1, 30, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=slipping,
            now=datetime(2027, 1, 28, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.at_risk
    )


def test_derive_project_status_override_precedence_and_clear() -> None:
    overridden = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        forecast_override_date=datetime(2027, 2, 5, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=overridden,
            now=datetime(2027, 2, 19, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.on_track
    )
    cleared = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        forecast_override_date=None,
    )
    assert (
        scheduling.derive_project_status(
            facts=cleared,
            now=datetime(2027, 2, 19, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.at_risk
    )
    slipping_override = _project_facts(
        committed_date=BASIS,
        computed_forecast_date=datetime(2027, 2, 5, tzinfo=UTC),
        forecast_override_date=datetime(2027, 2, 25, tzinfo=UTC),
    )
    assert (
        scheduling.derive_project_status(
            facts=slipping_override,
            now=datetime(2027, 2, 19, tzinfo=UTC),
            at_risk_window_days=0,
        )
        is scheduling.ProjectDerivedStatus.at_risk
    )


def test_site_and_milestone_forecast_is_latest_effective_completion() -> None:
    services = [
        _service_facts("A", computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC)),
        _service_facts(
            "B",
            depends_on=("A",),
            computed_forecast_date=datetime(2027, 2, 12, tzinfo=UTC),
        ),
    ]
    assert scheduling.site_and_milestone_forecast(services=services) == datetime(
        2027, 2, 12, tzinfo=UTC
    )


def test_site_and_milestone_forecast_override_replaces_effective_and_clear_restores() -> (
    None
):
    with_override = [
        _service_facts("A", computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC)),
        _service_facts(
            "B",
            depends_on=("A",),
            computed_forecast_date=datetime(2027, 2, 12, tzinfo=UTC),
            forecast_override_date=datetime(2027, 2, 5, tzinfo=UTC),
        ),
    ]
    assert scheduling.site_and_milestone_forecast(services=with_override) == datetime(
        2027, 2, 5, tzinfo=UTC
    )

    cleared = [
        _service_facts("A", computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC)),
        _service_facts(
            "B",
            depends_on=("A",),
            computed_forecast_date=datetime(2027, 2, 12, tzinfo=UTC),
            forecast_override_date=None,
        ),
    ]
    assert scheduling.site_and_milestone_forecast(services=cleared) == datetime(
        2027, 2, 12, tzinfo=UTC
    )


def test_site_and_milestone_forecast_completed_service_uses_actual_date() -> None:
    services = [
        _service_facts("A", computed_forecast_date=datetime(2027, 1, 29, tzinfo=UTC)),
        _service_facts(
            "B",
            computed_forecast_date=datetime(2027, 2, 12, tzinfo=UTC),
            actual_date=datetime(2027, 3, 1, tzinfo=UTC),
            complete=True,
        ),
    ]
    assert scheduling.site_and_milestone_forecast(services=services) == datetime(
        2027, 3, 1, tzinfo=UTC
    )


def test_site_and_milestone_forecast_empty_and_undefined_are_none() -> None:
    assert scheduling.site_and_milestone_forecast(services=[]) is None
    assert (
        scheduling.site_and_milestone_forecast(services=[_service_facts("A")]) is None
    )
    fallback = [
        _service_facts(
            "A",
            computed_forecast_date=datetime(2027, 2, 12, tzinfo=UTC),
            complete=True,
        )
    ]
    assert scheduling.site_and_milestone_forecast(services=fallback) == datetime(
        2027, 2, 12, tzinfo=UTC
    )


def test_aggregate_site_status_all_complete() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.complete,
            scheduling.ProjectDerivedStatus.complete,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.complete


def test_aggregate_site_status_all_cancelled() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.cancelled,
            scheduling.ProjectDerivedStatus.cancelled,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.cancelled


def test_aggregate_site_status_precedence_rejected_over_others() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.rejected,
            scheduling.ProjectDerivedStatus.jeopardy_held,
            scheduling.ProjectDerivedStatus.overdue,
            scheduling.ProjectDerivedStatus.at_risk,
            scheduling.ProjectDerivedStatus.on_track,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.rejected


def test_aggregate_site_status_precedence_held_over_overdue() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.jeopardy_held,
            scheduling.ProjectDerivedStatus.overdue,
            scheduling.ProjectDerivedStatus.at_risk,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.jeopardy_held


def test_aggregate_site_status_precedence_overdue_over_at_risk() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.overdue,
            scheduling.ProjectDerivedStatus.at_risk,
            scheduling.ProjectDerivedStatus.on_track,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.overdue


def test_aggregate_site_status_at_risk_when_any_service_at_risk() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.at_risk,
            scheduling.ProjectDerivedStatus.on_track,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.at_risk


def test_aggregate_site_status_all_on_track() -> None:
    status = scheduling.aggregate_site_status(
        service_statuses=[
            scheduling.ProjectDerivedStatus.on_track,
            scheduling.ProjectDerivedStatus.on_track,
        ]
    )
    assert status is scheduling.ProjectDerivedStatus.on_track


def test_aggregate_site_status_no_services_is_on_track() -> None:
    assert (
        scheduling.aggregate_site_status(service_statuses=[])
        is scheduling.ProjectDerivedStatus.on_track
    )


@given(
    order_state=st.sampled_from(
        [
            "inProgress",
            "acknowledged",
            "completed",
            "partial",
            "held",
            "rejected",
            "failed",
            "cancelled",
        ]
    ),
    complete=st.booleans(),
    forecast_offset_days=st.integers(min_value=-30, max_value=30),
    now_offset_days=st.integers(min_value=-30, max_value=30),
    at_risk_window_days=st.integers(min_value=0, max_value=60),
    override_offset_days=st.one_of(st.none(), st.integers(min_value=-30, max_value=30)),
)
def test_property_project_derived_status_precedence(
    order_state: str,
    complete: bool,
    forecast_offset_days: int,
    now_offset_days: int,
    at_risk_window_days: int,
    override_offset_days: int | None,
) -> None:
    computed = BASIS + timedelta(days=forecast_offset_days)
    override = (
        None
        if override_offset_days is None
        else BASIS + timedelta(days=override_offset_days)
    )
    now = BASIS + timedelta(days=now_offset_days)
    facts = _project_facts(
        order_state=order_state,
        committed_date=BASIS,
        complete=complete,
        computed_forecast_date=computed,
        forecast_override_date=override,
    )
    status = scheduling.derive_project_status(
        facts=facts, now=now, at_risk_window_days=at_risk_window_days
    )

    effective = override if override is not None else computed
    if complete:
        expected = scheduling.ProjectDerivedStatus.complete
    elif order_state == "cancelled":
        expected = scheduling.ProjectDerivedStatus.cancelled
    elif order_state in ("rejected", "failed"):
        expected = scheduling.ProjectDerivedStatus.rejected
    elif order_state == "held":
        expected = scheduling.ProjectDerivedStatus.jeopardy_held
    elif now > BASIS:
        expected = scheduling.ProjectDerivedStatus.overdue
    else:
        threshold = (
            BASIS - timedelta(days=at_risk_window_days)
            if at_risk_window_days > 0
            else BASIS
        )
        expected = (
            scheduling.ProjectDerivedStatus.at_risk
            if effective > threshold
            else scheduling.ProjectDerivedStatus.on_track
        )
    assert status is expected


@given(
    forecast_offset_days=st.integers(min_value=-30, max_value=30),
    now_offset_days=st.integers(min_value=-30, max_value=30),
)
def test_property_project_window_ten_then_reset_to_zero(
    forecast_offset_days: int, now_offset_days: int
) -> None:
    computed = BASIS + timedelta(days=forecast_offset_days)
    now = BASIS + timedelta(days=now_offset_days)
    facts = _project_facts(
        order_state="inProgress",
        committed_date=BASIS,
        computed_forecast_date=computed,
    )
    strict = scheduling.derive_project_status(
        facts=facts, now=now, at_risk_window_days=0
    )
    wide = scheduling.derive_project_status(
        facts=facts, now=now, at_risk_window_days=10
    )
    reset = scheduling.derive_project_status(
        facts=facts, now=now, at_risk_window_days=0
    )
    assert reset is strict
    if now > BASIS:
        assert strict is scheduling.ProjectDerivedStatus.overdue
        assert wide is scheduling.ProjectDerivedStatus.overdue
        return
    expected_wide = (
        scheduling.ProjectDerivedStatus.at_risk
        if computed > BASIS - timedelta(days=10)
        else scheduling.ProjectDerivedStatus.on_track
    )
    assert wide is expected_wide


@given(status=st.sampled_from(list(scheduling.ProjectDerivedStatus)))
def test_property_aggregate_site_status_single_service(
    status: scheduling.ProjectDerivedStatus,
) -> None:
    assert scheduling.aggregate_site_status(service_statuses=[status]) is status


# ---------------------------------------------------------------------------
# Shared fixture set (ADR-0040) and its loader
# ---------------------------------------------------------------------------


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _parse_required_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed


FIXTURE_GROUPS = (
    "slaBasis",
    "planItemDerived",
    "productForecasts",
    "planItemForecasts",
    "siteLeadTime",
    "projectDerivedStatus",
    "siteForecast",
    "aggregateSiteStatus",
)


def test_scheduling_cases_loader_returns_shared_fixture_document() -> None:
    document = scheduling_testing.scheduling_cases()
    assert document["formatVersion"] == 1
    assert document["defaultLeadTimeDays"] == 14
    assert document["defaultAtRiskWindowDays"] == 0
    cases = document["cases"]
    for group in FIXTURE_GROUPS:
        assert group in cases
        assert cases[group], f"{group} has no fixture cases"


def test_shared_fixture_cases_sla_basis() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["slaBasis"]:
        basis = scheduling.sla_basis(
            acceptance_date=_parse_dt(case["acceptanceDate"]),
            lead_time_days=case["leadTimeDays"],
            committed_date=_parse_dt(case["committedDate"]),
        )
        assert basis.basis_date == _parse_dt(case["expectedBasisDate"]), case["name"]
        expected_source = case["expectedSource"]
        actual_source = basis.source.value if basis.source is not None else None
        assert actual_source == expected_source, case["name"]


def test_shared_fixture_cases_plan_item_derived() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["planItemDerived"]:
        facts_json = case["facts"]
        facts = scheduling.PlanItemFacts(
            state=facts_json["state"],
            acceptance_date=_parse_dt(facts_json["acceptanceDate"]),
            lead_time_days=facts_json["leadTimeDays"],
            committed_date=_parse_dt(facts_json["committedDate"]),
            forecast_date=_parse_dt(facts_json["forecastDate"]),
            actual_date=_parse_dt(facts_json["actualDate"]),
        )
        derived = scheduling.derive_plan_item(
            facts=facts,
            now=_parse_required_dt(case["now"]),
            at_risk_window_days=case["atRiskWindowDays"],
        )
        expected = case["expected"]
        assert derived.effective_forecast_date == _parse_dt(
            expected["effectiveForecastDate"]
        ), case["name"]
        assert derived.sla_basis_date == _parse_dt(expected["slaBasisDate"]), case[
            "name"
        ]
        expected_source = expected["slaBasisSource"]
        actual_source = (
            derived.sla_basis_source.value
            if derived.sla_basis_source is not None
            else None
        )
        assert actual_source == expected_source, case["name"]
        assert derived.at_risk is expected["atRisk"], case["name"]
        assert derived.overdue is expected["overdue"], case["name"]
        expected_status = expected["derivedStatus"]
        actual_status = (
            derived.derived_status.value if derived.derived_status is not None else None
        )
        assert actual_status == expected_status, case["name"]


def test_shared_fixture_cases_product_forecasts() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["productForecasts"]:
        products = [
            scheduling.ProductFacts(
                key=product["key"],
                depends_on=tuple(product["dependsOn"]),
                lead_time_days=product["leadTimeDays"],
                effective_completion=_parse_dt(product["effectiveCompletion"]),
            )
            for product in case["products"]
        ]
        forecasts = scheduling.product_forecasts(
            acceptance_date=_parse_dt(case["acceptanceDate"]),
            products=products,
            lead_time_days=case["leadTimeDays"],
        )
        expected = {key: _parse_dt(value) for key, value in case["expected"].items()}
        assert forecasts == expected, case["name"]


def test_shared_fixture_cases_plan_item_forecasts() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["planItemForecasts"]:
        products = {key: tuple(values) for key, values in case["products"].items()}
        dependencies = {
            key: tuple(values) for key, values in case["dependencies"].items()
        }
        items = [
            scheduling.ItemFacts(
                key=item["key"],
                product_key=item["productKey"],
                state=item["state"],
                forecast_date=_parse_dt(item["forecastDate"]),
                actual_date=_parse_dt(item["actualDate"]),
            )
            for item in case["items"]
        ]
        forecasts = scheduling.plan_item_forecasts(
            acceptance_date=_parse_dt(case["acceptanceDate"]),
            lead_time_days=case["leadTimeDays"],
            dependencies=dependencies,
            products=products,
            items=items,
        )
        expected = {key: _parse_dt(value) for key, value in case["expected"].items()}
        assert forecasts == expected, case["name"]


def test_shared_fixture_cases_site_lead_time() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["siteLeadTime"]:
        products = [
            scheduling.ProductFacts(
                key=product["key"],
                depends_on=tuple(product["dependsOn"]),
                lead_time_days=product["leadTimeDays"],
            )
            for product in case["products"]
        ]
        assert (
            scheduling.site_lead_time_days(products=products)
            == case["expectedSiteLeadTimeDays"]
        ), case["name"]


def test_shared_fixture_cases_project_derived_status() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["projectDerivedStatus"]:
        facts_json = case["facts"]
        facts = scheduling.ProjectFacts(
            order_state=facts_json["orderState"],
            acceptance_date=_parse_dt(facts_json["acceptanceDate"]),
            lead_time_days=facts_json["leadTimeDays"],
            committed_date=_parse_dt(facts_json["committedDate"]),
            complete=facts_json["complete"],
            computed_forecast_date=_parse_dt(facts_json["computedForecastDate"]),
            forecast_override_date=_parse_dt(facts_json["forecastOverrideDate"]),
        )
        status = scheduling.derive_project_status(
            facts=facts,
            now=_parse_required_dt(case["now"]),
            at_risk_window_days=case["atRiskWindowDays"],
        )
        assert status.value == case["expectedDerivedStatus"], case["name"]


def test_shared_fixture_cases_site_forecast() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["siteForecast"]:
        services = [
            scheduling.ServiceFacts(
                key=service["key"],
                depends_on=tuple(service["dependsOn"]),
                computed_forecast_date=_parse_dt(service["computedForecastDate"]),
                forecast_override_date=_parse_dt(service["forecastOverrideDate"]),
                actual_date=_parse_dt(service["actualDate"]),
                complete=service["complete"],
            )
            for service in case["services"]
        ]
        assert scheduling.site_and_milestone_forecast(services=services) == _parse_dt(
            case["expectedForecastDate"]
        ), case["name"]


def test_shared_fixture_cases_aggregate_site_status() -> None:
    for case in scheduling_testing.scheduling_cases()["cases"]["aggregateSiteStatus"]:
        statuses = [
            scheduling.ProjectDerivedStatus(value) for value in case["serviceStatuses"]
        ]
        status = scheduling.aggregate_site_status(service_statuses=statuses)
        assert status.value == case["expectedDerivedStatus"], case["name"]
