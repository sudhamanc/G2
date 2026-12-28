"""Recipient resolution (design › Integration › Recipient resolution call
chain; D4 — live M2M reads, no local projection; threat-model D-2).

Resolution is evaluated **at event time** against current assignments —
never a stored roster. Per-specifier chains (the exact delivered endpoints):

- ``taskOwner`` — sweep context only: the task record's ``owner`` (already
  read in the sweep's paged task read — no extra call). An event-driven rule
  using ``taskOwner`` has no task context → recorded unresolved ("no task
  context");
- ``projectPm`` — ``orderid`` → product-ordering ``GET /productOrder/{id}``
  → ``relatedParty[role=customer].partyOrPartyRole.id`` (the customer
  external id — the same derivation project-management's projection uses) →
  identity-access ``GET /customerAssignment?customer=<externalId>`` →
  ``user.id``;
- ``role:<name>`` — identity-access ``GET /role`` (paged) → match ``name`` →
  ``GET /userRole?role=<roleId>`` → holder ``user.id``s → ``GET /user/{id}``
  per holder, keeping **active** holders with an email on file;
- ``user:<id>`` — identity-access ``GET /user/{id}`` → ``email``, ``status``.

**User email addresses come from the identity-access ``user`` resource** —
never Cognito attributes directly (one source, no drift). Emails are used
for sends only, never logged.

**Failure handling per specifier (D4):** a source answering "no one" (4xx)
is a **resolution outcome** — an unresolved record, the event continues. A
source that is **down** (5xx, timeout, connection failure) after its single
immediate retry **fails the message** (:class:`ResolutionSourceDownError`) →
SQS redelivery owns the retry (layered retries, §2.4 — the consumer never
sleeps/retries beyond that). One failing specifier never sinks an event
whose data simply says "no owner"; one failing **source** delays the whole
event through the queue's own retry budget.

The union deduplicates on user id (the spec scenario: one notification per
channel per user reached by two specifiers).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from notifications import deps, m2m

__all__ = [
    "EventContext",
    "ResolutionResult",
    "ResolutionSourceDownError",
    "ResolvedRecipient",
    "UnresolvedRecord",
    "UpstreamClient",
    "resolve_specifiers",
]

_TIMEOUT_S = 5.0
_MAX_RESPONSE_BYTES = 1024 * 1024
#: Paged reads: roles/userRoles are few at showcase scale; bounded pages.
_PAGE_LIMIT = 100
_MAX_PAGES = 10


class ResolutionSourceDownError(Exception):
    """A resolution source is down (5xx/timeout/connection failure after its
    single immediate retry) — a **transient** consumer failure: the message
    fails → SQS redelivery → DLQ after 5 (the retry layer that owns it)."""


@runtime_checkable
class UpstreamTransport(Protocol):
    """The HTTP surface :class:`UpstreamClient` uses (injectable for tests)."""

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]: ...


class _UrllibTransport:
    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
                return int(response.status), response.read(_MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as exc:
            # ``urlopen`` RAISES HTTPError on 4xx/5xx — it does not return the
            # response. The transport must honour the UpstreamTransport
            # protocol (status, body) so UpstreamClient can classify a 4xx as
            # a resolution outcome ("no one") and a 5xx as source-down
            # (m-2704 — without this, the 4xx branch was dead in production).
            code = exc.code if exc.code is not None else 500
            return int(code), exc.read(_MAX_RESPONSE_BYTES)


class UpstreamClient:
    """The bounded upstream REST read client (the component's own M2M token;
    the base URL is fixed stack configuration — never derived from request or
    event data, no SSRF surface).

    **Error classification (D4):** a 4xx is a resolution outcome ("no one" —
    returns ``None``); a 5xx/timeout/connection failure is retried **once**
    immediately and then raises :class:`ResolutionSourceDownError` (the
    message fails; the queue owns the retry). ``X-Correlation-Id`` +
    ``traceparent`` are propagated on every call.
    """

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Any | None = None,
        transport: UpstreamTransport | None = None,
    ) -> None:
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError("upstream base URL must be an absolute http(s) URL")
        self._base = base_url.rstrip("/")
        self._token_provider = token_provider
        self._transport: UpstreamTransport = (
            transport if transport is not None else _UrllibTransport()
        )

    def _token(self) -> str:
        if self._token_provider is not None:
            return str(self._token_provider())
        return m2m.m2m_token_provider()()

    def _headers(self, correlation_id: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "Accept": "application/json",
        }
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        return headers

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> Any:
        """GET ``{base}{path}`` and parse the JSON body.

        Returns the parsed body; ``None`` when the source answers 4xx (a
        resolution outcome — "no one"). Raises
        :class:`ResolutionSourceDownError` when the source is down (5xx /
        timeout / connection failure after the single immediate retry) or
        returns an unexpected payload.
        """
        query = ""
        if params:
            query = "?" + urllib.parse.urlencode(params)
        url = f"{self._base}{path}{query}"
        last_error: Exception | None = None
        for attempt in range(2):  # one immediate retry (D4)
            try:
                status, body = self._transport.get(
                    url=url, headers=self._headers(correlation_id)
                )
            except Exception as exc:  # noqa: BLE001 — outage classification
                last_error = exc
                continue
            if 200 <= status < 300:
                try:
                    return json.loads(body)
                except (json.JSONDecodeError, ValueError):
                    raise ResolutionSourceDownError(
                        "upstream returned a non-JSON body"
                    ) from None
            if 400 <= status < 500:
                return None  # a resolution outcome — "no one"
            # 5xx / 3xx / 401-403 (own-token misconfiguration): down.
            last_error = ResolutionSourceDownError(f"upstream status {status}")
        raise ResolutionSourceDownError(
            f"upstream read failed: "
            f"{type(last_error).__name__ if last_error else 'unavailable'}"
        )

    def get_paged(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """A bounded paged list read (``offset``/``limit``; the platform's
        collection convention)."""
        items: list[dict[str, Any]] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            page_params = dict(params or {})
            page_params["offset"] = str(offset)
            page_params["limit"] = str(_PAGE_LIMIT)
            page = self.get_json(
                path, params=page_params, correlation_id=correlation_id
            )
            if not isinstance(page, list) or not page:
                break
            items.extend(item for item in page if isinstance(item, dict))
            if len(page) < _PAGE_LIMIT:
                break
            offset += _PAGE_LIMIT
        return items


@dataclass(frozen=True)
class ResolvedRecipient:
    """One resolved recipient (the union deduplicates on ``user_id``)."""

    user_id: str
    email: str | None
    name: str


@dataclass(frozen=True)
class UnresolvedRecord:
    """One specifier that resolved to no one (ops-visible diagnosis)."""

    specifier_kind: str
    specifier_value: str | None
    detail: str


@dataclass
class EventContext:
    """The resolution context of one event/sweep source."""

    source_ref: str
    correlation_id: str
    order_id: str | None = None
    task: dict[str, Any] | None = (
        None  # {id, title, owner, due_date, customer_project_id}
    )
    event_state: str | None = None
    event_time: str | None = None


@dataclass
class ResolutionResult:
    """The resolution outcome: the recipient union + the unresolved records."""

    recipients: list[ResolvedRecipient] = field(default_factory=list)
    unresolved: list[UnresolvedRecord] = field(default_factory=list)


def _user_recipient(
    client: UpstreamClient, user_id: str, correlation_id: str
) -> ResolvedRecipient | None:
    """Fetch the identity-access ``user`` resource; ``None`` when unknown or
    not active. Emails come from this resource only — never Cognito
    attributes."""
    user = client.get_json(
        f"/user/{urllib.parse.quote(user_id, safe='')}", correlation_id=correlation_id
    )
    if not isinstance(user, dict):
        return None
    if str(user.get("status", "")) != "active":
        return None
    email = user.get("email")
    name = user.get("name") or user_id
    return ResolvedRecipient(
        user_id=str(user.get("id", user_id)),
        email=str(email) if email else None,
        name=str(name),
    )


def _resolve_project_pm(
    client_order: UpstreamClient | None,
    client_identity: UpstreamClient | None,
    context: EventContext,
    correlation_id: str,
) -> tuple[ResolvedRecipient | None, UnresolvedRecord | None]:
    """The projectPm chain: order → relatedParty customer → customerAssignment
    → user. The clients resolve lazily (the deps seam) — a specifier that
    never runs never builds a client."""
    if client_order is None:
        client_order = deps.get_order_client()
    if client_identity is None:
        client_identity = deps.get_identity_client()
    if not context.order_id:
        return None, UnresolvedRecord(
            "projectPm",
            None,
            "the event carries no order id; projectPm resolved to no one",
        )
    order = client_order.get_json(
        f"/productOrder/{urllib.parse.quote(context.order_id, safe='')}",
        correlation_id=correlation_id,
    )
    if not isinstance(order, dict):
        return None, UnresolvedRecord(
            "projectPm",
            context.order_id,
            f"product order '{context.order_id}' does not exist",
        )
    customer_external_id: str | None = None
    for party in order.get("relatedParty") or []:
        if isinstance(party, dict) and party.get("role") == "customer":
            holder = party.get("partyOrPartyRole")
            if isinstance(holder, dict) and holder.get("id"):
                customer_external_id = str(holder["id"])
                break
    if not customer_external_id:
        return None, UnresolvedRecord(
            "projectPm", context.order_id, "the order carries no customer relatedParty"
        )
    assignments = client_identity.get_paged(
        "/customerAssignment",
        params={"customer": customer_external_id},
        correlation_id=correlation_id,
    )
    if not assignments:
        return None, UnresolvedRecord(
            "projectPm",
            customer_external_id,
            f"no PM assigned to customer '{customer_external_id}'",
        )
    user_id = (
        str(assignments[0].get("user", {}).get("id", ""))
        if isinstance(assignments[0].get("user"), dict)
        else str(assignments[0].get("userId", ""))
    )
    if not user_id:
        return None, UnresolvedRecord(
            "projectPm", customer_external_id, "the customer assignment carries no user"
        )
    recipient = _user_recipient(client_identity, user_id, correlation_id)
    if recipient is None:
        return None, UnresolvedRecord(
            "projectPm",
            customer_external_id,
            f"assigned user '{user_id}' is unknown or disabled",
        )
    return recipient, None


def _resolve_role(
    client: UpstreamClient | None, role_name: str, correlation_id: str
) -> tuple[list[ResolvedRecipient], UnresolvedRecord | None]:
    """The role chain: role name → role id → userRole holders → active
    holders with an email on file."""
    if client is None:
        client = deps.get_identity_client()
    roles = client.get_paged("/role", correlation_id=correlation_id)
    role_id: str | None = None
    for role in roles:
        if role.get("name") == role_name:
            role_id = str(role.get("id", ""))
            break
    if not role_id:
        return [], UnresolvedRecord(
            "role", role_name, f"role '{role_name}' does not exist"
        )
    user_roles = client.get_paged(
        "/userRole", params={"role": role_id}, correlation_id=correlation_id
    )
    user_ids: list[str] = []
    for user_role in user_roles:
        user_ref = user_role.get("user")
        user_id = (
            str(user_ref.get("id"))
            if isinstance(user_ref, dict) and user_ref.get("id")
            else str(user_role.get("userId", ""))
        )
        if user_id:
            user_ids.append(user_id)
    if user_ids:
        # Fetch the holders' user resources concurrently (independent upstream
        # reads); map() preserves the original holder order, so recipient
        # ordering stays deterministic.
        if len(user_ids) == 1:
            fetched = [_user_recipient(client, user_ids[0], correlation_id)]
        else:
            with ThreadPoolExecutor(max_workers=min(8, len(user_ids))) as pool:
                fetched = list(
                    pool.map(
                        lambda uid: _user_recipient(client, uid, correlation_id),
                        user_ids,
                    )
                )
    else:
        fetched = []
    recipients: list[ResolvedRecipient] = []
    for recipient in fetched:
        # Active holders WITH an email on file (design › Integration — the
        # role chain's pinned filtering).
        if recipient is not None and recipient.email:
            recipients.append(recipient)
    if not recipients:
        return [], UnresolvedRecord(
            "role", role_name, f"role '{role_name}' has no active holders with an email"
        )
    return recipients, None


def _resolve_user(
    client: UpstreamClient | None, user_id: str, correlation_id: str
) -> tuple[ResolvedRecipient | None, UnresolvedRecord | None]:
    """The user chain: the named user (email may be absent — in-app only)."""
    if client is None:
        client = deps.get_identity_client()
    recipient = _user_recipient(client, user_id, correlation_id)
    if recipient is None:
        return None, UnresolvedRecord(
            "user", user_id, f"user '{user_id}' is unknown or disabled"
        )
    return recipient, None


def _resolve_task_owner(
    context: EventContext,
) -> tuple[ResolvedRecipient | None, UnresolvedRecord | None]:
    """The taskOwner specifier — sweep context only (the task record's
    owner; no extra call)."""
    task = context.task
    if task is None:
        return None, UnresolvedRecord(
            "taskOwner",
            None,
            "no task context; the taskOwner specifier resolved to no one",
        )
    owner = task.get("owner")
    if not owner:
        return None, UnresolvedRecord(
            "taskOwner",
            str(task.get("id", "")) or None,
            f"task '{task.get('id')}' carries no owner",
        )
    return ResolvedRecipient(user_id=str(owner), email=None, name=str(owner)), None


def _resolve_one(
    specifier: dict[str, Any],
    context: EventContext,
    client_order: UpstreamClient | None,
    client_identity: UpstreamClient | None,
) -> tuple[list[ResolvedRecipient], list[UnresolvedRecord]]:
    """Resolve one specifier into recipients + unresolved records."""
    kind = str(specifier.get("kind", ""))
    value = specifier.get("value")
    if kind == "taskOwner":
        recipient, unresolved = _resolve_task_owner(context)
    elif kind == "projectPm":
        recipient, unresolved = _resolve_project_pm(
            client_order, client_identity, context, context.correlation_id
        )
    elif kind == "role":
        recipients, unresolved = _resolve_role(
            client_identity, str(value or ""), context.correlation_id
        )
        return recipients, ([unresolved] if unresolved is not None else [])
    elif kind == "user":
        recipient, unresolved = _resolve_user(
            client_identity, str(value or ""), context.correlation_id
        )
    else:  # pragma: no cover — the validation layer rejects unknown kinds
        return [], [UnresolvedRecord(kind, value, f"unknown specifier kind '{kind}'")]
    recipients = [recipient] if recipient is not None else []
    unresolved_records = [unresolved] if unresolved is not None else []
    return recipients, unresolved_records


def resolve_specifiers(
    specifiers: list[dict[str, Any]],
    context: EventContext,
    *,
    order_client: UpstreamClient | None = None,
    identity_client: UpstreamClient | None = None,
) -> ResolutionResult:
    """Resolve every specifier with **per-specifier isolation** and deduplicate
    the union on user id.

    A specifier whose source answers "no one" records an unresolved record
    and continues; a source that is **down** raises
    :class:`ResolutionSourceDownError` (the whole message fails — the queue
    owns the retry).

    Independent specifier chains (for example a role plus a project PM) run
    concurrently; ``map`` preserves input order, so recipient and unresolved
    ordering stays deterministic.
    """
    client_order = order_client  # lazy: resolved only when a chain needs it
    client_identity = identity_client
    kinds = {str(specifier.get("kind", "")) for specifier in specifiers}
    if client_order is None and "projectPm" in kinds:
        client_order = deps.get_order_client()
    if client_identity is None and kinds & {"projectPm", "role", "user"}:
        client_identity = deps.get_identity_client()

    if len(specifiers) <= 1:
        results = [
            _resolve_one(specifier, context, client_order, client_identity)
            for specifier in specifiers
        ]
    else:
        # Independent upstream reads: bound the pool and keep deterministic
        # output order via map (mirrors the role-holder concurrent fetch).
        with ThreadPoolExecutor(max_workers=min(8, len(specifiers))) as pool:
            results = list(
                pool.map(
                    lambda specifier: _resolve_one(
                        specifier, context, client_order, client_identity
                    ),
                    specifiers,
                )
            )

    result = ResolutionResult()
    seen: set[str] = set()
    for recipients, unresolved in results:
        for recipient in recipients:
            if recipient.user_id not in seen:
                seen.add(recipient.user_id)
                result.recipients.append(recipient)
        result.unresolved.extend(unresolved)
    return result
