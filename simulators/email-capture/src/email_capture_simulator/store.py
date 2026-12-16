"""The email-capture simulator's in-memory store (test/demo run state).

The inbox is an exact record of what the capture transport sent — one entry
per transport send (a bounded-retry attempt that reaches the simulator is a
separate recorded entry). The config holds the scenario + latency (mid-run
switchable). ``reset`` restores the deterministic seed (empty inbox,
``happy``, no latency).

In-memory by design: the simulator is non-production run state (nobody else
reads it; a cold start begins empty — the tests/demos reset first). No
DynamoDB table, no extra IAM grants (the design's stack layout provisions
only the API-key secret).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

__all__ = ["DEFAULT_CONFIG", "EmailCaptureStore"]

#: The seeded default config (reset restores it — deterministic seed).
DEFAULT_CONFIG: dict[str, Any] = {
    "scenario": "happy",
    "latencyMs": 0,
}

#: The scenario enum (contract › SimConfig.scenario).
SCENARIOS = ("happy", "reject-all", "slow")


class EmailCaptureStore:
    """The captured-inbox + config store (one instance per warm
    environment)."""

    def __init__(self) -> None:
        self._emails: list[dict[str, Any]] = []
        self._config: dict[str, Any] = dict(DEFAULT_CONFIG)

    # -- inbox -------------------------------------------------------------

    def record(self, email: dict[str, Any]) -> dict[str, Any]:
        """Record one captured message (verbatim); return the receipt."""
        entry = {
            "id": str(uuid.uuid4()),
            "to": email["to"],
            "from": email.get("from"),
            "subject": email["subject"],
            "body": email["body"],
            "correlationId": email.get("correlationId"),
            "receivedAt": datetime.now(UTC).isoformat(),
        }
        self._emails.append(entry)
        return entry

    def list_emails(
        self,
        *,
        to: str | None = None,
        subject_contains: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """The inbox page, newest first + the total (the filters are bound
        to the store's own data — no SQL, no injection surface)."""
        emails = list(self._emails)
        if to is not None:
            emails = [email for email in emails if email["to"] == to]
        if subject_contains is not None:
            needle = subject_contains.lower()
            emails = [
                email for email in emails if needle in str(email["subject"]).lower()
            ]
        total = len(emails)
        # Newest first (the record order is oldest first).
        emails = list(reversed(emails))
        return emails[offset : offset + limit], total

    def get_email(self, email_id: str) -> dict[str, Any] | None:
        for email in self._emails:
            if email["id"] == email_id:
                return email
        return None

    def reset(self) -> None:
        """The deterministic seed: empty inbox + default config."""
        self._emails = []
        self._config = dict(DEFAULT_CONFIG)

    # -- config --------------------------------------------------------------

    def get_config(self) -> dict[str, Any]:
        return dict(self._config)

    def set_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Apply a partial config update (the caller validates first — an
        invalid update never reaches here, so the previous config remains
        in effect)."""
        self._config.update(updates)
        return dict(self._config)


#: The module-level store (one per warm environment; tests reset it).
_store = EmailCaptureStore()


def get_store() -> EmailCaptureStore:
    return _store


def reset_store() -> None:
    """Test teardown: restore the deterministic seed."""
    _store.reset()
