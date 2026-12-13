"""The test-scoped stub target (add-integration-hub D15, ADR-0008 pattern 3).

A minimal, contract-conformant **vendor fulfillment system** that stands in
for the change-8 simulators so the real-AWS integration suite and the demo
run before the simulators exist. It is test-scoped infrastructure: **retired
or absorbed when the Cosmos/OSO simulators land — it must never become a
de-facto simulator.**

Behaviour (the registry entry points at it):

- ``POST /services/activations`` — accept → ``202 {activationId}``, then
  call back to the hub's receiver with a valid HMAC (the registry callback
  secret). The callback is delivered **synchronously, before the 202
  returns** (IH-8.4-1): Lambda freezes the execution environment after the
  response, so a background thread's POST would be suspended and never
  complete — the configured callback delay is simulated with a bounded
  inline sleep instead. A failed POST is retried inline within a bounded
  budget and, when exhausted, logged — the activation flips to ``completed``
  only on a 2xx (m-1292: a silently swallowed post left the plan item
  waiting forever);
- ``GET /services/activations/{id}`` — status ``pending`` → ``completed``;
- ``GET /health`` — ``200``.

Scenario controls ride on request headers (the same vocabulary the skill
fixes for real simulators, so tests port to change 8 unchanged):
``X-Stub-Scenario: happy|reject|never-callback|slow|flaky``,
``X-Stub-Callback-Delay-Ms``, ``X-Stub-Latency-Ms`` — plus a seed env
(``GALAXY_STUB_SEED``, design D15) mixed into the id digest for
traceability. The activation id is **derived from the forwarded
``Idempotency-Key``** (m-1255/m-1273): unique per logical activation, so two
cold starts can never regenerate an id the hub's correlation store still
holds (the seeded counter alone reset per cold start and regenerated held
ids → ``duplicate-external-ref``), and stable across retries of the same
activation — the dedupe intent survives the cold start that wiped the
in-memory map. The stub dedupes on the forwarded ``Idempotency-Key`` (the
spec scenario's stub target).

The deployed wiring (integration-hub-stub-stack.ts) sets ``GALAXY_*`` env
names — the handler reads exactly those (CR-02): ``GALAXY_HUB_CALLBACK_URL``
(the receiver URL it signs its callbacks to), ``GALAXY_STUB_CALLBACK_SECRET_ARN``
(the registry callback secret, fetched at run time) and ``GALAXY_STUB_SEED``.
``GALAXY_STUB_CALLBACK_SECRET`` (an inline secret value) is the **test-only**
fallback for the local suites — never set by the stack.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

__all__ = ["StubState", "handler", "make_handler"]

_logger = logging.getLogger(__name__)

#: The scenario vocabulary (the skill's control names — change-8 portable).
SCENARIOS = frozenset({"happy", "reject", "never-callback", "slow", "flaky"})

#: The callback delay cap (seconds). The deployed stub's Lambda timeout is
#: 30 s and the delivery is synchronous (IH-8.4-1), so a configured delay is
#: clamped to leave headroom for the secret fetch and the POST itself.
MAX_CALLBACK_DELAY_S = 20.0

#: The bounded callback-POST retry (m-1292). A failed POST used to be
#: silently swallowed: ``_default_poster`` returns 0 on URLError/timeout and
#: ``_accept`` ignored the return code, so the hub never received the
#: completion while the activation flipped to ``completed`` — the plan item
#: waited forever with no timeout/jeopardy/fallout (the 10.2 smoke's site-B
#: secure-site item). The retries are inline (IH-8.4-1 — Lambda freezes the
#: environment after the response) and bounded by a total budget — the same
#: POST headroom the ``MAX_CALLBACK_DELAY_S`` clamp already assumes, so the
#: worst-case timing profile is unchanged and a fast failure (the observed
#: concurrent-delivery case) is retried within it. The activation flips to
#: ``completed`` ONLY on a 2xx, so an exhausted delivery stays visible on the
#: status endpoint and in the error logs instead of lying ``completed``. The
#: payload is idempotent at the hub (same ``activationId``; the durable wait
#: resumes once and a duplicate callback is benign), so a retry — including a
#: duplicate after a lost response — is safe. Hub-side redelivery cannot be
#: the fix: the hub has already answered 202 when the POST fails, and a
#: non-202 answer would only trigger an invoke retry whose idempotency dedupe
#: returns the original result WITHOUT re-sending the callback.
CALLBACK_POST_ATTEMPTS = 3
_CALLBACK_POST_BACKOFF_S = (0.5, 1.0)
_CALLBACK_POST_BUDGET_S = 10.0


class CallbackPoster(Protocol):
    """Posts the signed completion to the hub receiver (injectable)."""

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int: ...


def _default_poster(url: str, body: bytes, headers: dict[str, str]) -> int:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0


def _deliver_callback(
    post: CallbackPoster,
    url: str,
    raw: bytes,
    signed_headers: dict[str, str],
    sleep: Any,
) -> bool:
    """Post the signed completion with the bounded retry (m-1292); returns
    whether the hub accepted it (a 2xx). Never raises: every failure is
    logged at error level and the caller keeps the activation ``pending``
    instead of flipping it ``completed`` on a delivery that never landed."""
    deadline = time.monotonic() + _CALLBACK_POST_BUDGET_S
    for attempt in range(1, CALLBACK_POST_ATTEMPTS + 1):
        if attempt > 1:
            if time.monotonic() >= deadline:
                _logger.error(
                    "stub callback post budget exhausted; giving up",
                    extra={"callbackUrl": url, "attempts": attempt - 1},
                )
                return False
            sleep(
                _CALLBACK_POST_BACKOFF_S[
                    min(attempt - 2, len(_CALLBACK_POST_BACKOFF_S) - 1)
                ]
            )
        try:
            status = post(url, raw, signed_headers)
        except Exception as exc:  # noqa: BLE001 — a custom poster may raise
            status = 0
            _logger.warning(
                "stub callback post raised (%s); counted as a failed attempt",
                type(exc).__name__,
                extra={"callbackUrl": url, "attempt": attempt},
            )
        if 200 <= status < 300:
            return True
        _logger.error(
            "stub callback post failed (attempt %d/%d, status %s)",
            attempt,
            CALLBACK_POST_ATTEMPTS,
            status,
            extra={"callbackUrl": url, "attempt": attempt},
        )
    return False


@dataclass
class StubState:
    """The per-warm-environment stub state (activations + idempotency dedupe
    + the flaky scenario's attempt counter)."""

    activations: dict[str, dict[str, Any]] = field(default_factory=dict)
    idempotency: dict[str, dict[str, Any]] = field(default_factory=dict)
    flaky_attempts: dict[str, int] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


def _seed() -> str:
    """The deterministic seed (design D15) — the name the deployed stack
    sets (``GALAXY_STUB_SEED``). Empty when unset (the local suites)."""
    return os.environ.get("GALAXY_STUB_SEED", "")


def _activation_id(idempotency_key: str) -> str:
    """The activation id (m-1255/m-1273).

    **Derived from the forwarded ``Idempotency-Key``** — the logical
    activation's identity (the orchestration key is ``<planItemId>-a<attempt>``
    plus a reentry suffix) — so the id is:

    - **unique per logical activation**: distinct activations carry distinct
      keys, so two cold starts can never regenerate an id the hub's
      correlation store (keyed ``<systemId>#<externalRef>``, 7-day TTL) still
      holds. That collision — the seeded ``sha256(GALAXY_STUB_SEED:counter)``
      whose counter reset on every cold start — was the deploy blocker: the
      hub rejected the regenerated ids non-retryably
      (``duplicate-external-ref``) and the item fell to fallout instead of
      completing;
    - **stable across retries of the same activation**: a retry carries the
      same key, so it resolves to the same id even when it lands on a
      different (cold) stub instance — the dedupe intent survives the cold
      start that wiped the in-memory map.

    The seed (``GALAXY_STUB_SEED``, design D15) is mixed into the digest for
    traceability. Without a key (direct local calls) the id falls back to a
    per-invocation uuid4 nonce."""
    if idempotency_key:
        seed = _seed()
        material = f"{seed}:{idempotency_key}" if seed else idempotency_key
        digest = hashlib.sha256(material.encode()).hexdigest()
        return f"act-{digest[:12]}"
    return f"act-{uuid.uuid4().hex[:12]}"


def _sign(secret: str, timestamp: str, body: bytes) -> str:
    canonical = f"{timestamp}.{body.decode('utf-8')}".encode()
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _callback_secret() -> str:
    """The registry callback secret: fetched from Secrets Manager when an ARN
    is configured (the deployed stub — ``GALAXY_STUB_CALLBACK_SECRET_ARN``,
    the name the stack sets), else the inline env value (tests only —
    ``GALAXY_STUB_CALLBACK_SECRET``; the stack never sets an inline value)."""
    arn = os.environ.get("GALAXY_STUB_CALLBACK_SECRET_ARN")
    if arn:
        import boto3

        response = boto3.client("secretsmanager").get_secret_value(SecretId=arn)
        return str(response.get("SecretString", ""))
    return os.environ.get("GALAXY_STUB_CALLBACK_SECRET", "")


def _headers(event: dict[str, Any]) -> dict[str, str]:
    raw = event.get("headers") or {}
    return {str(k).lower(): str(v) for k, v in raw.items()}


def _scenario(headers: dict[str, str]) -> str:
    return headers.get("x-stub-scenario", "happy")


def _latency_ms(headers: dict[str, str]) -> int:
    try:
        return max(0, int(headers.get("x-stub-latency-ms", "0")))
    except ValueError:
        return 0


def _tmf_error(status: int, reason: str, message: str) -> dict[str, Any]:
    return {
        "statusCode": status,
        "body": json.dumps(
            {
                "code": str(status),
                "reason": reason,
                "message": message,
                "status": str(status),
            }
        ),
        "headers": {"content-type": "application/json"},
    }


def _json(status: int, body: Any) -> dict[str, Any]:
    return {
        "statusCode": status,
        "body": json.dumps(body),
        "headers": {"content-type": "application/json"},
    }


def make_handler(
    *,
    state: StubState | None = None,
    poster: CallbackPoster | None = None,
    sleep: Any = time.sleep,
) -> Any:
    """Build the stub handler with injectable state/poster/sleep (tests).

    The signed callback is delivered **synchronously, before the 202
    returns** (IH-8.4-1): Lambda freezes the execution environment after the
    response, so the previous daemon-thread delivery was suspended and never
    completed on the deployed stub. The configured callback delay is
    simulated with a bounded inline sleep (:data:`MAX_CALLBACK_DELAY_S`).
    """
    shared = state if state is not None else StubState()
    post: CallbackPoster = poster if poster is not None else _default_poster

    def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
        request_context = event.get("requestContext") or {}
        http = request_context.get("http") or {}
        method = str(http.get("method", "")).upper()
        path = str(http.get("path", ""))
        headers = _headers(event)
        scenario = _scenario(headers)
        if scenario not in SCENARIOS:
            return _tmf_error(400, "InvalidInput", f"unknown scenario '{scenario}'")

        segments = [segment for segment in path.split("/") if segment]

        # GET /health
        if segments[-1:] == ["health"] and method == "GET":
            return _json(200, {"status": "UP"})

        # GET /services/activations/{id}
        if (
            len(segments) == 3
            and segments[0] == "services"
            and segments[1] == "activations"
            and method == "GET"
        ):
            activation_id = segments[2]
            with shared.lock:
                activation = shared.activations.get(activation_id)
            if activation is None:
                return _tmf_error(404, "NotFound", f"no activation '{activation_id}'")
            return _json(
                200,
                {
                    "activationId": activation_id,
                    "state": activation["state"],
                },
            )

        # POST /services/activations
        if (
            len(segments) == 2
            and segments[0] == "services"
            and segments[1] == "activations"
            and method == "POST"
        ):
            return _accept(event, headers, scenario, shared, post, sleep)

        return _tmf_error(404, "NotFound", "no such route")

    return handler


def _accept(
    event: dict[str, Any],
    headers: dict[str, str],
    scenario: str,
    state: StubState,
    post: CallbackPoster,
    sleep: Any,
) -> dict[str, Any]:
    latency_ms = _latency_ms(headers)
    if scenario == "slow" and latency_ms > 0:
        sleep(latency_ms / 1000.0)

    # The reject scenario: a TMF 409, no activation.
    if scenario == "reject":
        return _tmf_error(
            409, "StateConflict", "the stub target rejected the activation"
        )

    # Idempotency dedupe on the forwarded key (the spec scenario's stub
    # target): a resubmission returns the original result, no second work.
    idempotency_key = headers.get("idempotency-key", "")
    if idempotency_key:
        with state.lock:
            original = state.idempotency.get(idempotency_key)
        if original is not None:
            return _json(202, original)

    # The flaky scenario: the first attempt fails (503), a retry succeeds —
    # deterministic per idempotency key (the caller's retry owns it).
    if scenario == "flaky" and idempotency_key:
        with state.lock:
            attempts = state.flaky_attempts.get(idempotency_key, 0)
            state.flaky_attempts[idempotency_key] = attempts + 1
        if attempts == 0:
            return _tmf_error(503, "ServiceUnavailable", "the stub target is flaky")

    activation_id = _activation_id(idempotency_key)
    body: dict[str, Any] = {"activationId": activation_id, "state": "pending"}
    with state.lock:
        state.activations[activation_id] = {"state": "pending"}
        if idempotency_key:
            state.idempotency[idempotency_key] = {"activationId": activation_id}

    # The signed callback (unless never-callback): the completion resolves the
    # hub's wait; the status flips to completed once it is delivered.
    if scenario != "never-callback":
        delay_ms = 0
        try:
            delay_ms = max(0, int(headers.get("x-stub-callback-delay-ms", "0")))
        except ValueError:
            delay_ms = 0
        payload = {"activationId": activation_id, "state": "completed"}

        # IH-8.4-1: deliver **inline, before the 202 returns** — Lambda
        # freezes the environment after the response, so anything deferred
        # to a thread would be suspended and never complete. The configured
        # delay is a bounded inline sleep (clamped to MAX_CALLBACK_DELAY_S).
        if delay_ms > 0:
            sleep(min(delay_ms / 1000.0, MAX_CALLBACK_DELAY_S))
        secret = _callback_secret()
        raw = json.dumps(payload).encode("utf-8")
        timestamp = str(int(time.time()))
        signed_headers = {
            "Content-Type": "application/json",
            "X-Galaxy-Timestamp": timestamp,
            "X-Galaxy-Signature": _sign(secret, timestamp, raw),
        }
        url = os.environ.get("GALAXY_HUB_CALLBACK_URL", "")
        # The bounded delivery (m-1292): a failed POST is retried and, when
        # exhausted, is logged — the activation flips to completed ONLY on a
        # 2xx, so a lost delivery stays visible instead of lying completed.
        delivered = True
        if url:
            delivered = _deliver_callback(post, url, raw, signed_headers, sleep)
        with state.lock:
            activation = state.activations.get(activation_id)
            if activation is not None and delivered:
                activation["state"] = "completed"

    return _json(202, body)


handler = make_handler()
