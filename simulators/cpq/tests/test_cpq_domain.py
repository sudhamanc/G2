"""Unit tests for the pure domain logic (tasks 2.1–2.3, design §3).

Scenario scripts, the seeded-RNG derivation, identity resolution, retry policy,
the budget guard and the order builders (structural substitution, TM-CPQ-03).
"""

from __future__ import annotations

from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError

from cpq_simulator.domain import (
    BUDGET_MS,
    SCENARIO_SCRIPTS,
    AttemptOutcome,
    Identity,
    RetryPolicy,
    attempt_outcome,
    backoff_before_ms,
    build_cancel_product_order,
    build_product_order,
    check_injection_budget,
    is_retryable_status,
    resolve_identity,
    resolve_injection,
    total_backoff_ms,
    validate_channel,
    validate_identity_value,
    validate_scenario_name,
    worst_case_total_ms,
)

# ---------------------------------------------------------------------------
# Task 2.1 — scenario scripts, seeded RNG, identity resolution
# ---------------------------------------------------------------------------


def test_seeded_scripts_match_the_design_table() -> None:
    """The seeded scripts carry the design §3.1 table's values — seven
    delivered + the five lifecycle-demo legs (allow-retired-versions-for-
    lifecycle-orders §6.3) = twelve."""
    assert set(SCENARIO_SCRIPTS) == {
        "happy",
        "invalid-payload",
        "duplicate-submission",
        "revision",
        "cancellation",
        "slow",
        "downstream-error",
        "retired-disconnect",
        "retired-change",
        "retired-new-sales",
        "retired-revision",
        "retired-revision-rejected",
    }
    happy = SCENARIO_SCRIPTS["happy"]
    assert happy.template_id == "tpl-ott-dia-3site"
    assert happy.kind == "order"
    assert happy.identity == "new"
    assert not happy.requires_related_order_id
    dup = SCENARIO_SCRIPTS["duplicate-submission"]
    assert dup.identity == "repeat-last"
    rev = SCENARIO_SCRIPTS["revision"]
    assert rev.requires_related_order_id and rev.template_id == "tpl-ott-dia-revision"
    cancel = SCENARIO_SCRIPTS["cancellation"]
    assert cancel.kind == "cancellation" and cancel.template_id == ""
    assert cancel.requires_related_order_id
    slow = SCENARIO_SCRIPTS["slow"]
    assert slow.injection_latency_ms == 2000 and slow.injection_failure_rate == 0
    downstream = SCENARIO_SCRIPTS["downstream-error"]
    assert (
        downstream.injection_latency_ms == 0
        and downstream.injection_failure_rate == 100
    )


def test_lifecycle_scripts_match_the_design_table() -> None:
    """The five lifecycle-demo scenario scripts (§6.3 table): the right
    templates, all deterministic (latency 0, failure 0 — the rejected legs
    follow the ``invalid-payload`` precedent: recorded, never retried), the
    revision pair requiring a related order."""
    expected = {
        "retired-disconnect": ("tpl-retired-disconnect", False),
        "retired-change": ("tpl-retired-change", False),
        "retired-new-sales": ("tpl-retired-new-sales", False),
        "retired-revision": ("tpl-retired-revision-modify", True),
        "retired-revision-rejected": ("tpl-retired-revision-add", True),
    }
    for name, (template_id, requires_related) in expected.items():
        script = SCENARIO_SCRIPTS[name]
        assert script.template_id == template_id
        assert script.kind == "order"
        assert script.identity == "new"
        assert script.requires_related_order_id is requires_related
        assert script.injection_latency_ms == 0
        assert script.injection_failure_rate == 0


def test_scenario_script_round_trips_through_its_item_shape() -> None:
    for script in SCENARIO_SCRIPTS.values():
        from cpq_simulator.domain import ScenarioScript

        assert ScenarioScript.from_item(script.to_item()) == script


def test_validate_scenario_name_rejects_unknown() -> None:
    assert validate_scenario_name("slow") == "slow"
    with pytest.raises(TmfApiError) as exc:
        validate_scenario_name("nope")
    assert exc.value.kind.value == 400


def test_injection_resolution_config_override_wins_else_scenario_default() -> None:
    slow = SCENARIO_SCRIPTS["slow"]
    assert resolve_injection(None, None, slow) == (2000, 0)
    # config override applies over any scenario (the demo story)
    assert resolve_injection(500, 100, slow) == (500, 100)
    assert resolve_injection(None, 42, SCENARIO_SCRIPTS["happy"]) == (0, 42)


def test_same_key_gives_identical_outcome_and_different_seed_differs() -> None:
    """'Same seed replays identically' at the derivation level (design §3.2)."""
    a = attempt_outcome("seed-1", "downstream-error", 3, 1, 100, 2000)
    b = attempt_outcome("seed-1", "downstream-error", 3, 1, 100, 2000)
    assert a == b
    c = attempt_outcome("seed-2", "downstream-error", 3, 1, 100, 2000)
    # a different seed draws independently (not guaranteed different on every
    # input, so assert the derivations are reproducible, not that they differ)
    assert c == attempt_outcome("seed-2", "downstream-error", 3, 1, 100, 2000)
    # over a sample of seeds the failure pattern differs — the seed matters
    outcomes = {
        attempt_outcome(f"seed-{i}", "downstream-error", 1, 1, 50, 0).fails
        for i in range(40)
    }
    assert outcomes == {True, False}


def test_per_attempt_draws_are_independent() -> None:
    """Retries of one submission get independent draws (the attempt index)."""
    draws = [
        attempt_outcome("seed-1", "downstream-error", 7, attempt, 50, 0).fails
        for attempt in range(1, 25)
    ]
    assert set(draws) == {True, False}


def test_failure_rate_bounds_are_exact() -> None:
    assert attempt_outcome("s", "x", 1, 1, 0, 0).fails is False
    assert attempt_outcome("s", "x", 1, 1, 100, 0).fails is True


def test_planned_latency_is_bounded_by_the_configured_value() -> None:
    for counter in range(5):
        outcome = attempt_outcome("s", "slow", counter, 1, 0, 2000)
        assert 0 <= outcome.planned_latency_ms <= 2000
    assert attempt_outcome("s", "slow", 1, 1, 0, 0).planned_latency_ms == 0


def test_different_templates_get_distinct_identities() -> None:
    """Spec: 'Different templates get distinct identities' (identity branch)."""
    happy = SCENARIO_SCRIPTS["happy"]
    invalid = SCENARIO_SCRIPTS["invalid-payload"]
    first = resolve_identity(scenario=happy, counter=1, template_id=happy.template_id)
    second = resolve_identity(
        scenario=invalid, counter=1, template_id=invalid.template_id
    )
    assert first.external_id != second.external_id
    assert first.idempotency_key != second.idempotency_key
    assert first.external_id == "cpq-tpl-ott-dia-3site-1"
    assert first.idempotency_key == "cpq-key-tpl-ott-dia-3site-1"


def test_explicit_trigger_identity_wins_over_derived() -> None:
    happy = SCENARIO_SCRIPTS["happy"]
    identity = resolve_identity(
        scenario=happy,
        counter=1,
        template_id=happy.template_id,
        external_id="ext-1",
        idempotency_key="key-1",
    )
    assert identity == Identity(external_id="ext-1", idempotency_key="key-1")


def test_duplicate_submission_returns_the_original_result_identity_branch() -> None:
    """Spec: 'Duplicate submission returns the original result' (identity)."""
    dup = SCENARIO_SCRIPTS["duplicate-submission"]
    prior = Identity(
        external_id="cpq-tpl-ott-dia-3site-1",
        idempotency_key="cpq-key-tpl-ott-dia-3site-1",
    )
    repeated = resolve_identity(
        scenario=dup, counter=2, template_id=dup.template_id, prior=prior
    )
    assert repeated == prior


def test_repeat_last_without_a_prior_submission_is_400() -> None:
    dup = SCENARIO_SCRIPTS["duplicate-submission"]
    with pytest.raises(TmfApiError) as exc:
        resolve_identity(
            scenario=dup, counter=1, template_id=dup.template_id, prior=None
        )
    assert exc.value.kind.value == 400
    assert "prior submission" in (exc.value.message or "")


# ---------------------------------------------------------------------------
# Task 2.2 — order builders (structural substitution, TM-CPQ-03)
# ---------------------------------------------------------------------------

#: A compact stand-in for the seeded three-site template document.
THREE_SITE_TEMPLATE: dict[str, Any] = {
    "@type": "ProductOrder",
    "externalId": [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "id": "{{externalId}}",
        }
    ],
    "category": "enterprise",
    "productOrderItem": [
        {
            "id": "1",
            "action": "add",
            "product": {
                "@type": "Product",
                "productSpecification": {"id": "ps-ott-security-dia", "version": "1"},
                "productCharacteristic": [{"name": "bandwidthMbps", "value": 1000}],
            },
        }
    ],
    "place": [
        {"@type": "GeographicSite", "name": "Site A", "code": "site-a"},
        {"@type": "GeographicSite", "name": "Site B", "code": "site-b"},
        {"@type": "GeographicSite", "name": "Site C", "code": "site-c"},
    ],
    "relatedParty": [
        {
            "role": "customer",
            "partyOrPartyRole": {"@type": "PartyRef", "id": "party-acme"},
        }
    ],
    "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
}


def test_build_product_order_substitutes_placeholders_structurally() -> None:
    order = build_product_order(
        THREE_SITE_TEMPLATE,
        external_id="cpq-tpl-1",
        related_order_id=None,
    )
    assert order["externalId"][0]["id"] == "cpq-tpl-1"
    # three place entries, one per site (spec: multi-site order)
    assert len(order["place"]) == 3
    # every item carries an action in the TMF622 enum
    actions = {item["action"] for item in order["productOrderItem"]}
    assert actions <= {"add", "modify", "delete", "noChange"}
    # the template document is never mutated (deep copy)
    assert THREE_SITE_TEMPLATE["externalId"][0]["id"] == "{{externalId}}"
    assert "creationDate" not in THREE_SITE_TEMPLATE


def test_build_product_order_never_stamps_server_assigned_fields() -> None:
    """m-0280 / m-0283 (Option A): TMF622 ``creationDate`` and ``state`` are
    server-assigned; product-ordering's closed ``ProductOrderCreate`` payload
    rejects them with a 400 naming the key — the builder must not stamp them."""
    order = build_product_order(
        THREE_SITE_TEMPLATE,
        external_id="cpq-tpl-1",
        related_order_id=None,
    )
    assert "creationDate" not in order
    assert "state" not in order


def test_revision_shape_references_the_related_order() -> None:
    revision_template = {
        "@type": "ProductOrder",
        "externalId": [{"@type": "ExternalIdentifier", "id": "{{externalId}}"}],
        "productOrderItem": [
            {"id": "1", "action": "modify", "product": {"@type": "Product"}}
        ],
        "orderRelationship": [
            {"id": "{{relatedOrderId}}", "relationshipType": "supplements"}
        ],
    }
    order = build_product_order(
        revision_template,
        external_id="cpq-rev-1",
        related_order_id="po-1",
    )
    assert order["orderRelationship"][0]["id"] == "po-1"
    assert order["productOrderItem"][0]["action"] == "modify"


HOSTILE = (
    '"}, {"nested": true}]}'  # quotes + braces: would break serialized substitution
)


@pytest.mark.parametrize("field", ["externalId", "relatedOrderId", "idempotencyKey"])
def test_hostile_identity_values_are_rejected_at_the_boundary(field: str) -> None:
    """TM-CPQ-03: hostile values never reach the builder (400 at the boundary)."""
    with pytest.raises(TmfApiError) as exc:
        validate_identity_value(HOSTILE, field)
    assert exc.value.kind.value == 400
    assert field in (exc.value.message or "")


@pytest.mark.parametrize(
    "value", ["", "a" * 65, "with space", "with/slash", "with\nnewline", 42, None]
)
def test_identity_values_outside_the_pattern_are_rejected(value: Any) -> None:
    with pytest.raises(TmfApiError):
        validate_identity_value(value, "externalId")


def test_hostile_related_order_id_cannot_alter_the_document_structure() -> None:
    """TM-CPQ-03: even if a hostile value reached the builder, the built
    document stays a valid TMF622 instance — substitution is structural."""
    # Bypass the boundary (defence in depth): the builder re-validates, so a
    # hostile value is rejected here too.
    with pytest.raises(TmfApiError):
        build_product_order(
            THREE_SITE_TEMPLATE,
            external_id="cpq-tpl-1",
            related_order_id=HOSTILE,
        )
    # And a value that passes the pattern can only ever land inside a string
    # scalar: the document's structure (keys, nesting, list lengths) is intact.
    order = build_product_order(
        THREE_SITE_TEMPLATE,
        external_id="cpq-tpl-1",
        related_order_id="po-1",
    )
    assert isinstance(order, dict)
    assert order["@type"] == "ProductOrder"
    assert len(order["place"]) == 3
    assert isinstance(order["productOrderItem"], list)
    assert (
        order["productOrderItem"][0]["product"]["productSpecification"]["id"]
        == "ps-ott-security-dia"
    )


def test_build_product_order_rejects_hostile_external_id() -> None:
    with pytest.raises(TmfApiError):
        build_product_order(
            THREE_SITE_TEMPLATE,
            external_id=HOSTILE,
            related_order_id=None,
        )


def test_cancel_product_order_builder_shape() -> None:
    """m-0280 / m-0283 (Option A): the closed ``CancelProductOrderCreate``
    payload is ``{productOrder, cancellationReason, requestedCancellationDate}``
    — no ``state``/``creationDate`` (server-assigned per TMF622)."""
    cancel = build_cancel_product_order("po-1")
    assert cancel == {
        "@type": "CancelProductOrder",
        "productOrder": {"id": "po-1", "@type": "ProductOrderRef"},
        "cancellationReason": "customer-requested",
    }


def test_cancel_product_order_rejects_hostile_related_order_id() -> None:
    with pytest.raises(TmfApiError):
        build_cancel_product_order(HOSTILE)


# ---------------------------------------------------------------------------
# Task 2.3 — retry policy and the bounded-injection budget
# ---------------------------------------------------------------------------


def test_default_retry_policy() -> None:
    policy = RetryPolicy()
    assert (policy.max_attempts, policy.initial_interval_ms) == (3, 500)
    assert (policy.backoff_coefficient, policy.max_interval_ms) == (2.0, 5000)
    assert policy.to_dict() == RetryPolicy.from_dict(policy.to_dict()).to_dict()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_attempts", 0),
        ("max_attempts", 6),
        ("initial_interval_ms", 99),
        ("initial_interval_ms", 10001),
        ("backoff_coefficient", 0.9),
        ("backoff_coefficient", 3.1),
        ("max_interval_ms", 999),
        ("max_interval_ms", 30001),
    ],
)
def test_retry_policy_bounds_are_enforced(field: str, value: Any) -> None:
    with pytest.raises(TmfApiError) as exc:
        RetryPolicy(**{field: value})
    assert exc.value.kind.value == 400


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("maxAttempts", []),
        ("maxAttempts", "3"),
        ("maxAttempts", True),
        ("initialIntervalMs", {}),
        ("backoffCoefficient", "2.0"),
        ("backoffCoefficient", None),
        ("maxIntervalMs", [1000]),
    ],
)
def test_retry_policy_from_dict_rejects_non_numeric_with_400(
    field: str, value: Any
) -> None:
    """TEST-CPQ-2 class: a malformed retryPolicy value is a TMF 400, never 500.

    ``from_dict`` must not leak ``TypeError``/``ValueError`` from ``int()`` /
    ``float()`` — the contract suite's generated case ``maxAttempts: []``
    answered 500 before the fix.
    """
    with pytest.raises(TmfApiError) as exc:
        RetryPolicy.from_dict({field: value})
    assert exc.value.kind.value == 400
    assert field in exc.value.message


def test_backoff_formula() -> None:
    policy = RetryPolicy(
        initial_interval_ms=500, backoff_coefficient=2.0, max_interval_ms=5000
    )
    assert backoff_before_ms(policy, 1) == 500
    assert backoff_before_ms(policy, 2) == 1000
    assert backoff_before_ms(policy, 3) == 2000
    assert backoff_before_ms(policy, 4) == 4000
    assert backoff_before_ms(policy, 5) == 5000  # capped
    assert backoff_before_ms(policy, 9) == 5000
    # total over attempts 2..max_attempts for the default policy
    assert total_backoff_ms(RetryPolicy()) == 1000 + 2000


def test_backoff_coefficient_one_is_linear() -> None:
    policy = RetryPolicy(
        initial_interval_ms=100, backoff_coefficient=1.0, max_interval_ms=10000
    )
    assert [backoff_before_ms(policy, n) for n in range(1, 5)] == [100, 100, 100, 100]


@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        (500, True),
        (502, True),
        (503, True),
        (504, True),
        (429, True),
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (409, False),
        (422, False),
        (201, False),
        (None, False),  # timeouts/connection errors are classified by the loop
    ],
)
def test_retryable_classification(status: int | None, retryable: bool) -> None:
    assert is_retryable_status(status) is retryable


def test_budget_just_under_and_just_over() -> None:
    """The budget boundary: worst-case total must fit 270 s (design §5)."""
    # 1 attempt × (0 + 1000) + no backoff = 1000 ms — far under.
    check_injection_budget(RetryPolicy(max_attempts=1), 0, 1000)
    # Construct a total exactly at the boundary and one ms over.
    # maxAttempts=3, latency=0, readTimeout=89000? readTimeout is bounded to
    # 30000, so build the boundary from the retry side: 3 × (0 + 30000) = 90000
    # plus backoffs; use latency to reach exactly 270000.
    policy = RetryPolicy(
        max_attempts=3,
        initial_interval_ms=100,
        backoff_coefficient=1.0,
        max_interval_ms=1000,
    )
    # total = 3 × (latency + 30000) + (100 + 100) = 3·latency + 90200
    latency_at_boundary = (BUDGET_MS - 90200) // 3  # 59933
    assert worst_case_total_ms(policy, latency_at_boundary, 30000) <= BUDGET_MS
    check_injection_budget(policy, latency_at_boundary, 30000)
    with pytest.raises(TmfApiError) as exc:
        check_injection_budget(policy, latency_at_boundary + 1, 30000)
    assert exc.value.kind.value == 400
    assert "budget" in (exc.value.message or "")


def test_budget_rejects_the_demo_over_cap_config() -> None:
    """A 60 s single-attempt latency with 5 attempts and long backoffs is over."""
    policy = RetryPolicy(
        max_attempts=5, initial_interval_ms=10000, max_interval_ms=30000
    )
    with pytest.raises(TmfApiError):
        check_injection_budget(policy, 60000, 30000)


def test_demo_configs_stay_under_the_budget() -> None:
    """slow (2 s) and downstream-error (short backoffs) stay well under 270 s."""
    check_injection_budget(RetryPolicy(), 2000, 10000)  # slow scenario
    check_injection_budget(RetryPolicy(), 0, 10000)  # downstream-error


# ---------------------------------------------------------------------------
# Channel validation (design §5.3; TM-CPQ-02 patterns)
# ---------------------------------------------------------------------------


def test_channel_sync_forbids_kind_and_target() -> None:
    assert validate_channel({"mode": "sync"}) == {"mode": "sync"}
    with pytest.raises(TmfApiError):
        validate_channel(
            {
                "mode": "sync",
                "kind": "sqs",
                "target": "https://sqs.us-east-2.amazonaws.com/123456789012/q",
            }
        )


def test_channel_async_requires_kind_and_target() -> None:
    with pytest.raises(TmfApiError):
        validate_channel({"mode": "async"})
    with pytest.raises(TmfApiError):
        validate_channel({"mode": "async", "kind": "sqs"})


def test_channel_target_patterns() -> None:
    ok_sqs = validate_channel(
        {
            "mode": "async",
            "kind": "sqs",
            "target": "https://sqs.us-east-2.amazonaws.com/123456789012/order-intake",
        }
    )
    assert ok_sqs["kind"] == "sqs"
    ok_eb = validate_channel(
        {
            "mode": "async",
            "kind": "eventbridge",
            "target": "arn:aws:events:us-east-2:123456789012:event-bus/galaxy-dev",
        }
    )
    assert ok_eb["kind"] == "eventbridge"
    # TM-CPQ-02 rejections
    for bad in (
        "https://sqs.us-east-2.amazonaws.com/123/order",  # short account id
        "http://sqs.us-east-2.amazonaws.com/123456789012/q",  # not https
        "https://example.com/123456789012/q",  # not an SQS host
        "arn:aws:events:us-east-2:123456789012:bus/galaxy",  # not event-bus
        "arn:aws:sqs:us-east-2:123456789012:q",  # wrong service
    ):
        with pytest.raises(TmfApiError):
            validate_channel(
                {
                    "mode": "async",
                    "kind": "sqs" if bad.startswith("https") else "eventbridge",
                    "target": bad,
                }
            )


def test_channel_rejects_unknown_keys_naming_the_key() -> None:
    with pytest.raises(TmfApiError) as exc:
        validate_channel({"mode": "sync", "priority": "high"})
    assert exc.value.kind.value == 400
    assert "priority" in (exc.value.message or "")


def test_attempt_outcome_type() -> None:
    assert isinstance(attempt_outcome("s", "x", 1, 1, 0, 0), AttemptOutcome)
