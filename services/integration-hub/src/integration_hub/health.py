"""The health sweeper (design §6, D10; task 5.6).

One EventBridge Scheduler rule at a fixed 1-minute cadence invokes this
Lambda; per invocation:

1. list live entries due for a check (the repository's due-query; default
   interval 5 minutes, per-entry data);
2. per due entry ``GET baseUrl + health.path`` through the SSRF guard with
   the entry's timeouts — **exempt from the rate-limit bucket** (health
   traffic must not starve invokes; still SSRF-guarded);
3. 2xx → ``healthy``; anything else (incl. timeout/SSRF rejection) →
   ``unhealthy`` + the ``HubSystemUnhealthy`` metric + a structured warning
   log; ``health_checked_at=now()`` either way (single-row OCC updates);
4. an unhealthy system **never blocks calls** (the spec's scenario — invokes
   are still attempted; the status is a warning surfaced through the registry
   API). Interval changes take effect on the next scheduler tick with no
   deploy (the interval is registry data).
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common import db

from integration_hub import deps, repository
from integration_hub.ssrf import PinnedHttpClient, SsrfBlockedError

__all__ = ["check_entry", "handler", "health_sweeper_handler"]

_logger = logging.getLogger(__name__)
_metrics = Metrics()


def check_entry(entry: dict[str, Any]) -> bool:
    """One health check: True when healthy. Never raises — a target fault is
    ``unhealthy``, not an exception (the sweeper must keep going)."""
    base_url = str(entry.get("base_url", ""))
    health = entry.get("health") or {}
    health_path = str(health.get("path", "/health"))
    timeouts = entry.get("timeouts") or {}
    url = base_url.rstrip("/") + health_path
    try:
        client = PinnedHttpClient(resolver=deps.get_resolver())
        response = client.request(
            "GET",
            url,
            connect_timeout_s=float(timeouts.get("connectMs", 3000)) / 1000.0,
            read_timeout_s=float(timeouts.get("readMs", 15000)) / 1000.0,
        )
    except (SsrfBlockedError, OSError, ConnectionError, TimeoutError):
        return False
    except (json.JSONDecodeError, ValueError):
        return False
    return 200 <= response.status < 300


def health_sweeper_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The health sweeper entry point (Scheduler, 1-minute cadence)."""
    from galaxy_common.observability import new_correlation_id, use_correlation

    with use_correlation(new_correlation_id()):
        provider = deps.get_provider()

        def due(conn: Any) -> list[dict[str, Any]]:
            return repository.list_health_due(conn, now=datetime.now(UTC))

        entries = db.transaction(due, provider=provider)
        # Independent outbound health checks run concurrently (bounded); map
        # preserves entry order for the deterministic per-row updates below.
        if entries:
            with ThreadPoolExecutor(max_workers=min(8, len(entries))) as pool:
                health_results = list(pool.map(check_entry, entries))
        else:
            health_results = []
        checked = 0
        unhealthy = 0
        for entry, healthy in zip(entries, health_results, strict=True):
            status = "healthy" if healthy else "unhealthy"

            def update(
                conn: Any, entry: dict[str, Any] = entry, status: str = status
            ) -> bool:
                return repository.update_health_status(
                    conn,
                    system_id=str(entry["id"]),
                    health_status=status,
                    checked_at=datetime.now(UTC),
                )

            db.transaction(update, provider=provider)
            checked += 1
            if not healthy:
                unhealthy += 1
                _metrics.add_metric("HubSystemUnhealthy", "Count", 1)
                # Structured warning (the spec's "warns but calls attempted").
                _logger.warning(
                    "health check failed; calls are still attempted",
                    extra={"systemId": entry.get("id")},
                )
        return {"checked": checked, "unhealthy": unhealthy}


#: The stack wires ``integration_hub.health.handler`` (design §8.1) — this
#: alias matches the Lambda handler string (board m-0343).
handler = health_sweeper_handler
