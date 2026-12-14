"""Unit tests for the config and scenario handlers (task 4.2, design §1, §5.3).

Scenarios "Live scenario switch during a run" and "Invalid configuration is
rejected", the TM-CPQ-02 channel-target pattern rejections, and the
``fields=`` allow-lists.
"""

from __future__ import annotations

from typing import Any

from cpq_simulator.domain import SCENARIO_NAMES, validate_scenario_name
from cpq_simulator.seed import SEED_TEMPLATES

PUBLIC_TARGET = "https://abc123.execute-api.us-east-2.amazonaws.com"


def _point_at_stub(client: Any) -> None:
    status, _payload, _headers = client.call(
        "PUT", "/config", {"targetUrl": PUBLIC_TARGET}
    )
    assert status == 200


def test_get_config_reports_server_managed_state(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, config, _headers = client.call("GET", "/config")
    assert status == 200
    assert config["scenario"] == "happy"
    assert config["submissionCounter"] == 0  # server-managed, read-only
    assert "updatedAt" in config
    assert "targetUrl" not in config  # null is the fail-safe default (omitted)


#: The contract ``SimulatorConfig`` fields (contracts/openapi/simulators/
#: cpq.yaml) — the only keys a config body may carry.
_CONFIG_CONTRACT_FIELDS = frozenset(
    {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "readTimeoutMs",
        "retryPolicy",
        "targetUrl",
        "channel",
        "submissionCounter",
        "updatedAt",
    }
)


def test_config_bodies_carry_no_storage_keys(api: Any) -> None:
    """RC-2: GET/PUT /config project onto the contract's SimulatorConfig.

    The raw store item carries the DynamoDB keys (``pk``/``sk``/``entity``);
    they never leave the store — every config body is projected onto the
    contract fields.
    """
    client, _target, _sqs, _events, _db = api
    status, config, _headers = client.call("GET", "/config")
    assert status == 200
    assert set(config) <= _CONFIG_CONTRACT_FIELDS
    status, config, _headers = client.call("PUT", "/config", {"seed": "demo-seed-2"})
    assert status == 200
    assert set(config) <= _CONFIG_CONTRACT_FIELDS
    status, config, _headers = client.call("PUT", "/scenario", {"scenario": "slow"})
    assert status == 200
    assert set(config) <= _CONFIG_CONTRACT_FIELDS
    # the projection keeps every documented field the store holds
    assert {"scenario", "seed", "retryPolicy", "channel", "submissionCounter"} <= set(
        config
    )


def test_live_scenario_switch_during_a_run(api: Any) -> None:
    """Spec: switching to ``slow`` mid-run carries the latency, no redeployment."""
    client, _target, _sqs, _events, _db = api
    _point_at_stub(client)
    status, config, _headers = client.call("PUT", "/scenario", {"scenario": "slow"})
    assert status == 200
    assert config["scenario"] == "slow"
    # a submission under the new scenario carries the scenario's latency
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "slow-1"}
    )
    assert status == 201
    assert record["scenario"] == "slow"
    assert record["attemptLog"][0]["plannedLatencyMs"] >= 0
    # the slow scenario's default latency (2000) drives the planned draw
    assert record["attemptLog"][0]["plannedLatencyMs"] <= 2000


def test_invalid_failure_rate_is_rejected_and_previous_kept(api: Any) -> None:
    """Spec: 'Invalid configuration is rejected' — failureRate 150 → 400."""
    client, _target, _sqs, _events, _db = api
    _point_at_stub(client)
    status, payload, _headers = client.call("PUT", "/config", {"failureRate": 150})
    assert status == 400
    assert payload["reason"] == "InvalidInput"
    assert "failureRate" in payload["message"]
    # the previous configuration remains in effect
    _status, config, _headers = client.call("GET", "/config")
    assert config["targetUrl"] == PUBLIC_TARGET


def test_negative_latency_is_rejected(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call("PUT", "/config", {"latencyMs": -1})
    assert status == 400
    assert "latencyMs" in payload["message"]


def test_denormalized_failure_rate_is_accepted(api: Any) -> None:
    """TEST-CPQ-2: a schema-valid denormalized failureRate never answers 500.

    ``2.2250738585072014e-308`` is a valid contract number (0–100) but a
    denormalized double DynamoDB cannot represent; the store clamps it to
    zero (a denormalized probability is effectively zero), so the write
    succeeds with 200 instead of failing with ``decimal.Underflow``.
    """
    client, _target, _sqs, _events, _db = api
    _point_at_stub(client)
    status, config, _headers = client.call(
        "PUT", "/config", {"failureRate": 2.2250738585072014e-308}
    )
    assert status == 200
    assert config["failureRate"] == 0  # clamped: denormalized ≈ zero
    # the rest of the configuration is untouched
    assert config["targetUrl"] == PUBLIC_TARGET


def test_ssrf_blocked_target_url_is_rejected(api: Any) -> None:
    """The SSRF guard runs on every config write (design §8)."""
    client, _target, _sqs, _events, _db = api
    for blocked in (
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1",
        "https://10.0.0.1",
        "http://public.example.com",  # not https
    ):
        status, payload, _headers = client.call(
            "PUT", "/config", {"targetUrl": blocked}
        )
        assert status == 400, blocked
        assert payload["reason"] == "InvalidInput"
    # the previous config is still in effect (none set)
    _status, config, _headers = client.call("GET", "/config")
    assert "targetUrl" not in config


def test_valid_target_url_is_accepted(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, config, _headers = client.call(
        "PUT", "/config", {"targetUrl": PUBLIC_TARGET}
    )
    assert status == 200
    assert config["targetUrl"] == PUBLIC_TARGET
    # null is valid again (the fail-safe default)
    status, config, _headers = client.call("PUT", "/config", {"targetUrl": None})
    assert status == 200
    assert "targetUrl" not in config


def test_unknown_scenario_is_rejected(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call("PUT", "/scenario", {"scenario": "nope"})
    assert status == 400
    assert "scenario" in payload["message"]
    _status, config, _headers = client.call("GET", "/config")
    assert config["scenario"] == "happy"  # previous remains


def test_closed_payload_rejects_server_managed_and_unknown_keys(api: Any) -> None:
    """T-7: the payload is closed — a key outside the allowlist → 400 naming it."""
    client, _target, _sqs, _events, _db = api
    for key in ("submissionCounter", "id", "href", "@type", "seededAt"):
        status, payload, _headers = client.call("PUT", "/config", {key: 1})
        assert status == 400, key
        assert key in payload["message"]
    # the counter is preserved across config changes
    _point_at_stub(client)
    client.call("POST", "/submissions", {}, headers={"Idempotency-Key": "c-1"})
    _status, config, _headers = client.call("GET", "/config")
    counter_before = config["submissionCounter"]
    assert counter_before == 1  # the submission ran and incremented the counter
    client.call("PUT", "/config", {"scenario": "happy"})
    _status, config, _headers = client.call("GET", "/config")
    assert config["submissionCounter"] == counter_before


def test_channel_validation(api: Any) -> None:
    """TM-CPQ-02: sync forbids kind/target; async requires them; patterns."""
    client, _target, _sqs, _events, _db = api
    # sync forbids kind/target
    status, payload, _headers = client.call(
        "PUT",
        "/config",
        {
            "channel": {
                "mode": "sync",
                "kind": "sqs",
                "target": "https://sqs.us-east-2.amazonaws.com/123456789012/q",
            }
        },
    )
    assert status == 400
    # async requires kind + target
    status, payload, _headers = client.call(
        "PUT", "/config", {"channel": {"mode": "async"}}
    )
    assert status == 400
    # valid sqs target
    status, config, _headers = client.call(
        "PUT",
        "/config",
        {
            "channel": {
                "mode": "async",
                "kind": "sqs",
                "target": "https://sqs.us-east-2.amazonaws.com/123456789012/order-intake",
            }
        },
    )
    assert status == 200
    assert config["channel"]["kind"] == "sqs"
    # valid eventbridge target
    status, config, _headers = client.call(
        "PUT",
        "/config",
        {
            "channel": {
                "mode": "async",
                "kind": "eventbridge",
                "target": "arn:aws:events:us-east-2:123456789012:event-bus/galaxy-dev",
            }
        },
    )
    assert status == 200
    assert config["channel"]["kind"] == "eventbridge"
    # TM-CPQ-02 pattern rejections
    for bad_target in (
        "https://sqs.us-east-2.amazonaws.com/123/order",  # short account id
        "http://sqs.us-east-2.amazonaws.com/123456789012/q",  # not https
        "https://example.com/123456789012/q",  # not an SQS host
    ):
        status, payload, _headers = client.call(
            "PUT",
            "/config",
            {"channel": {"mode": "async", "kind": "sqs", "target": bad_target}},
        )
        assert status == 400, bad_target
    status, payload, _headers = client.call(
        "PUT",
        "/config",
        {
            "channel": {
                "mode": "async",
                "kind": "eventbridge",
                "target": "arn:aws:events:us-east-2:123456789012:bus/galaxy",
            }
        },
    )
    assert status == 400
    # closed channel payload
    status, payload, _headers = client.call(
        "PUT", "/config", {"channel": {"mode": "sync", "priority": "high"}}
    )
    assert status == 400
    assert "priority" in payload["message"]


def test_budget_guard_rejects_over_budget_config(api: Any) -> None:
    """The worst-case total must fit 270 s (design §5)."""
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call(
        "PUT",
        "/config",
        {
            "latencyMs": 60000,
            "readTimeoutMs": 30000,
            "retryPolicy": {
                "maxAttempts": 5,
                "initialIntervalMs": 10000,
                "backoffCoefficient": 3.0,
                "maxIntervalMs": 30000,
            },
        },
    )
    assert status == 400
    assert "budget" in payload["message"]


def test_list_scenarios_returns_the_twelve_seeded_scripts(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, scenarios, _headers = client.call("GET", "/scenarios")
    assert status == 200
    assert {s["name"] for s in scenarios} == {
        "happy",
        "invalid-payload",
        "duplicate-submission",
        "revision",
        "cancellation",
        "slow",
        "downstream-error",
        # the lifecycle-demo legs (allow-retired-versions-for-lifecycle-orders)
        "retired-disconnect",
        "retired-change",
        "retired-new-sales",
        "retired-revision",
        "retired-revision-rejected",
    }
    happy = next(s for s in scenarios if s["name"] == "happy")
    assert happy["templateId"] == "tpl-ott-dia-3site"
    assert happy["injection"] == {"latencyMs": 0, "failureRate": 0}
    # The revision legs require a related order; the rest do not.
    retired_rev = next(s for s in scenarios if s["name"] == "retired-revision")
    assert retired_rev["requiresRelatedOrderId"] is True
    retired_new = next(s for s in scenarios if s["name"] == "retired-new-sales")
    assert retired_new["requiresRelatedOrderId"] is False
    # Every scenario name the config validator accepts is listed here.
    for name in SCENARIO_NAMES:
        assert validate_scenario_name(name) == name


def test_list_templates_paging_and_headers(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, templates, headers = client.call("GET", "/templates")
    assert status == 200
    assert len(templates) == len(SEED_TEMPLATES)
    assert headers["x-total-count"] == str(len(SEED_TEMPLATES))
    assert headers["x-result-count"] == str(len(SEED_TEMPLATES))
    ids = {t["id"] for t in templates}
    assert ids == set(SEED_TEMPLATES)
    # a page smaller than the collection
    status, page, headers = client.call("GET", "/templates", query="offset=0&limit=2")
    assert status == 200
    assert len(page) == 2
    assert headers["x-total-count"] == str(len(SEED_TEMPLATES))
    assert headers["x-result-count"] == "2"


def test_get_template_by_id_and_unknown_404(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, template, _headers = client.call("GET", "/templates/tpl-ott-dia-3site")
    assert status == 200
    assert template["@type"] == "OrderTemplate"
    assert template["href"] == "/_sim/cpq/templates/tpl-ott-dia-3site"
    assert len(template["productOrder"]["place"]) == 3
    status, payload, _headers = client.call("GET", "/templates/nope")
    assert status == 404
    assert payload["reason"] == "NotFound"


def test_fields_selection_and_unknown_attribute_400(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, templates, _headers = client.call(
        "GET", "/templates", query="fields=id,name"
    )
    assert status == 200
    # The contract's required fields (id, href, @type, name) always ride along
    # under fields= selection (TEST-CPQ-1).
    assert all(set(t) == {"id", "href", "@type", "name"} for t in templates)
    # nested productOrder selection
    status, templates, _headers = client.call(
        "GET", "/templates/tpl-ott-dia-3site", query="fields=id,productOrder.place"
    )
    assert status == 200
    assert set(templates) == {"id", "href", "@type", "name", "productOrder"}
    assert "place" in templates["productOrder"]
    # unknown attribute → 400
    status, payload, _headers = client.call("GET", "/templates", query="fields=bogus")
    assert status == 400
    assert "bogus" in payload["message"]
    status, payload, _headers = client.call(
        "GET", "/templates/tpl-ott-dia-3site", query="fields=productOrder.nope"
    )
    assert status == 400


def test_fields_selection_keeps_required_identity_fields(api: Any) -> None:
    """TEST-CPQ-1: a projection can never violate the declared schema.

    ``OrderTemplate.required = [id, href, @type, name]`` — even a selection
    naming a single non-identity attribute keeps every required field, so a
    generated API client can always parse the body.
    """
    client, _target, _sqs, _events, _db = api
    status, templates, _headers = client.call("GET", "/templates", query="fields=name")
    assert status == 200
    assert templates
    for template in templates:
        assert {"id", "href", "@type", "name"} <= set(template)
    status, template, _headers = client.call(
        "GET", "/templates/tpl-ott-dia-3site", query="fields=description"
    )
    assert status == 200
    assert {"id", "href", "@type", "name"} <= set(template)


def test_paging_bounds(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, _payload, _headers = client.call("GET", "/templates", query="limit=1001")
    assert status == 400
    status, _payload, _headers = client.call("GET", "/templates", query="offset=-1")
    assert status == 400
    status, _payload, _headers = client.call("GET", "/templates", query="limit=abc")
    assert status == 400
