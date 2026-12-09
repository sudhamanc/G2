"""Unit tests for router dispatch and the auth/admin gate (task 4.1).

Real RS256 JWTs against the fake JWKS: 401 TMF shape with no state change,
403 for an authenticated non-admin with no state change, M2M token rejected
(wrong audience), and dispatch of every route.
"""

from __future__ import annotations

from typing import Any

from cpq_testkit import ADMIN_TOKEN, EXPIRED_TOKEN, M2M_TOKEN, PM_TOKEN

#: Every contract route (11 operations) and the status a valid admin call gets.
#: (POST /submissions is exercised in the submission tests — it needs a
#: target-facing identity and the control Idempotency-Key.)
ROUTE_PROBES: list[tuple[str, str, Any, int]] = [
    ("GET", "/config", None, 200),
    ("PUT", "/config", {}, 200),
    ("PUT", "/scenario", {"scenario": "happy"}, 200),
    ("GET", "/scenarios", None, 200),
    ("GET", "/templates", None, 200),
    ("GET", "/templates/tpl-ott-dia-3site", None, 200),
    ("GET", "/submissions", None, 200),
    ("GET", "/submissions/does-not-exist", None, 404),
    ("POST", "/reset", None, 200),
    ("POST", "/seed", None, 200),
]


def test_every_route_dispatches_for_an_admin(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    for method, path, body, expected in ROUTE_PROBES:
        headers = (
            {"Idempotency-Key": f"probe-{method}-{path}"} if method == "POST" else None
        )
        status, _payload, _headers = client.call(method, path, body, headers=headers)
        assert status == expected, f"{method} {path} → {status} (expected {expected})"


def test_unknown_route_is_a_tmf_404(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call("GET", "/nonsense")
    assert status == 404
    assert payload["code"] == "404" and payload["reason"]


def test_outside_base_path_is_a_tmf_404(api: Any) -> None:
    from galaxy_common.testing import make_api_event

    from cpq_simulator import router

    _client, _target, _sqs, _events, _db = api
    event = make_api_event(
        method="GET",
        path="/tmf-api/whatever",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404


def test_unauthenticated_caller_is_rejected_with_no_state_change(api: Any) -> None:
    """Spec: 'Unauthenticated caller is rejected' — 401 TMF shape, nothing recorded."""
    client, _target, _sqs, _events, _db = api
    for token in (None, EXPIRED_TOKEN):
        status, payload, _headers = client.call(
            "POST",
            "/submissions",
            {"channel": "sync"},
            token=token,
            headers={"Idempotency-Key": "k1"},
        )
        assert status == 401
        assert payload["code"] == "401" and payload["reason"]
    # no submission recorded
    status, body, headers = client.call("GET", "/submissions")
    assert status == 200
    assert body == []
    assert headers["x-total-count"] == "0"


def test_m2m_token_is_rejected_wrong_audience(api: Any) -> None:
    """T-2: the control API's audience is the PKCE web client only."""
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call("GET", "/config", token=M2M_TOKEN)
    assert status == 401
    assert payload["reason"] == "InvalidAudience"


def test_caller_without_the_admin_role_is_forbidden(api: Any) -> None:
    """Spec: 'Caller without the admin role is forbidden' — 403, scenario unchanged."""
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call(
        "PUT", "/scenario", {"scenario": "slow"}, token=PM_TOKEN
    )
    assert status == 403
    assert payload["code"] == "403" and payload["reason"] == "Forbidden"
    # the scenario is unchanged
    _status, config, _headers = client.call("GET", "/config")
    assert config["scenario"] == "happy"


def test_admin_is_authorized(api: Any) -> None:
    """Spec: 'Admin is authorized' — 200 and the scenario is changed."""
    client, _target, _sqs, _events, _db = api
    status, config, _headers = client.call("PUT", "/scenario", {"scenario": "slow"})
    assert status == 200
    assert config["scenario"] == "slow"


def test_correlation_id_is_echoed_and_regenerated_when_invalid(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    _status, _payload, headers = client.call(
        "GET", "/config", headers={"X-Correlation-Id": "corr-test-1"}
    )
    assert headers["x-correlation-id"] == "corr-test-1"
    # an invalid inbound id is replaced, never echoed
    _status, _payload, headers = client.call(
        "GET", "/config", headers={"X-Correlation-Id": "bad id\nwith junk"}
    )
    assert headers["x-correlation-id"] != "bad id\nwith junk"
    assert headers["x-correlation-id"]


def test_body_size_is_bounded(api: Any) -> None:
    client, _target, _sqs, _events, _db = api
    big = {"scenario": "happy", "padding": "x" * (70 * 1024)}
    status, payload, _headers = client.call("PUT", "/config", big)
    assert status == 400
    assert payload["reason"] == "InvalidInput"
