"""The best-effort AppSync Events live publish (design › Integration ›
AppSync Events; D7; threat-model I-6 note).

Channel naming follows the galaxy-ui convention: **``/users/{userId}/notifications``**
(one channel per recipient — the per-user scoping is structural). Config
keys ``GALAXY_APPSYNC_EVENTS_ENDPOINT`` + ``GALAXY_APPSYNC_EVENTS_API_KEY_SECRET``
are **both optional** — when either is absent the publish wrapper is a
**no-op** (D7: a missing AppSync deployment can never fail notification
creation).

**Fail-open wrapper:** every publish is wrapped — an error is logged +
``AppSyncPublishFailed`` metric'd and **never raised** (a missing AppSync
deployment can never fail notification creation). The API key is read from
Secrets Manager and never logged.

The hub announcement (via the outbox) remains the durable contract; this is
the low-latency overlay. The **subscription-side** per-user auth requirement
(TM-6) stays with the owning UI change (factory-tracked m-1628/m-1630) —
the shared events API key is publish-side/Lambda only.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

from aws_lambda_powertools import Metrics

from notifications import config, deps

__all__ = [
    "AppSyncEventsPublisher",
    "announce_live",
    "build_publisher",
    "channel_for",
]

_metrics = Metrics()

#: In-memory cache TTL for the AppSync Events API key (per warm publisher):
#: avoids a Secrets Manager round-trip on every live publish while still
#: picking up a rotated key promptly.
_APPSYNC_API_KEY_TTL_S = 5 * 60


def channel_for(user_id: str) -> str:
    """The per-user channel (the structural scoping — one channel per
    recipient)."""
    return f"/users/{user_id}/notifications"


class AppSyncEventsPublisher:
    """The AppSync Events HTTP publisher (API-key auth; the key is read from
    Secrets Manager at run time and never logged)."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key_secret_name: str,
        transport: Any | None = None,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._secret_name = api_key_secret_name
        self._transport = transport
        self._api_key_cache: tuple[str, float] | None = None

    def _api_key(self) -> str:
        cached = self._api_key_cache
        now = time.monotonic()
        if cached is not None and cached[1] > now:
            return cached[0]
        response = deps.get_secrets().get_secret_value(SecretId=self._secret_name)
        value = str(response["SecretString"])
        self._api_key_cache = (value, now + _APPSYNC_API_KEY_TTL_S)
        return value

    def publish(self, channel: str, payload: dict[str, Any]) -> None:
        """POST the lightweight live message to the channel."""
        url = f"{self._endpoint}/channel{channel}"
        body = json.dumps({"data": payload}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self._api_key(),
        }
        if self._transport is not None:
            self._transport.post(url=url, body=body, headers=headers)
            return
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        # Transport errors propagate — the fail-open wrapper (announce_live)
        # absorbs them (D7: never raised past it).
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read()


def build_publisher() -> AppSyncEventsPublisher | None:
    """Build the publisher when **both** config keys are present; ``None``
    otherwise (D7 — the no-op path)."""
    endpoint = config.appsync_events_endpoint()
    secret = config.appsync_events_api_key_secret()
    if not endpoint or not secret:
        return None
    return AppSyncEventsPublisher(endpoint=endpoint, api_key_secret_name=secret)


def announce_live(user_id: str, notification: dict[str, Any]) -> None:
    """The fail-open live announcement for one created/changed notification
    (D7). **Never raises** — a failure is logged + metric'd only."""
    publisher = deps.get_appsync()
    if publisher is None:
        return  # D7 no-op: the config pair is absent
    try:
        publisher.publish(
            channel_for(user_id),
            {
                "type": "notification",
                "notificationId": notification.get("id"),
                "state": notification.get("state"),
            },
        )
    except Exception:  # noqa: BLE001 — fail-open by contract (D7)
        _metrics.add_metric("AppSyncPublishFailed", "Count", 1)
