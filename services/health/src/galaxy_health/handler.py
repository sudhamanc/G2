"""Lambda handler for the platform liveness probe.

Contract: ``contracts/openapi/health.yaml`` (``GET /health``).

- Success: ``200`` with ``{"status": "ok", "version": <BUILD_VERSION>}``.
- Failure: ``500`` with a TMF ``Error`` subset body (``code`` and ``reason``
  always present and non-empty, plus ``message`` and ``status``).

The self-test is deliberately minimal: the test-only ``HEALTH_FORCE_FAIL=true``
toggle and a ``BUILD_VERSION`` presence check. Neither is set in a healthy
deployment (the stack never sets ``HEALTH_FORCE_FAIL``; ``BUILD_VERSION`` is
injected at synth time). No secrets or PII ever appear in the response body.
"""

import json
import os
from typing import Any

_JSON_HEADERS = {"content-type": "application/json"}


class HealthCheckError(Exception):
    """Raised when the health self-test fails."""


def _self_test() -> None:
    """Run the internal self-test.

    Raises:
        HealthCheckError: when the test-only forced-failure toggle is set.
    """
    if os.environ.get("HEALTH_FORCE_FAIL", "").lower() == "true":
        raise HealthCheckError("forced self-test failure (HEALTH_FORCE_FAIL=true)")


def _error_response(exc: Exception) -> dict[str, Any]:
    """Build the 500 response with a TMF ``Error`` subset body."""
    return {
        "statusCode": 500,
        "headers": _JSON_HEADERS,
        "body": json.dumps(
            {
                "code": "500",
                "reason": "InternalServerError",
                "message": str(exc),
                "status": "500",
            }
        ),
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint: report platform liveness.

    Args:
        event: Lambda event (unused; the endpoint reads no request data).
        context: Lambda context (unused).

    Returns:
        API Gateway proxy result: 200 with the liveness payload, or 500 with a
        TMF ``Error`` subset when the self-test fails.
    """
    try:
        _self_test()
        version = os.environ.get("BUILD_VERSION", "")
        if not version:
            raise HealthCheckError("BUILD_VERSION environment variable is missing")
        return {
            "statusCode": 200,
            "headers": _JSON_HEADERS,
            "body": json.dumps({"status": "ok", "version": version}),
        }
    except HealthCheckError as exc:
        return _error_response(exc)
