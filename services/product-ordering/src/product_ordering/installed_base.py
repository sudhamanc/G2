"""The installed-base read client (add-installed-base-read-and-adopt —
design D4/D5, task 5.1; mirrors ``agreement.py``).

The lifecycle-intake validation reads each referenced installed-base entry
**by id** from inventory-sync's read API:
``GET {GALAXY_INVENTORY_SYNC_API_URL}/tmf-api/inventorySyncManagement/v5/
installedBase/{type}Inventory/{entry_id}`` with the product-ordering M2M
bearer (the client id joins inventory-sync's audience — D12),
``X-Correlation-Id``, **no redirects** and the timeout
``GALAXY_INVENTORY_READ_TIMEOUT_S`` (default 10 s — the budget: the PO API
function is 30 s; one read per lifecycle item; a hanging read fails intake
cleanly, it never stalls).

The response is validated with Pydantic v2 at the boundary: a malformed entry
is **fail closed** — ``503 InstalledBaseUnavailable`` (the ``Agreement`` T-15
precedent). The read is **by id only** — the entry's ``href`` is never
fetched (T-4 precedent); no caller-supplied URL is ever fetched.

**Failure mapping (the design's downstream→TMF table, adapted):**

- **200 + state ``active``** (product ``status`` / service ``state`` /
  resource ``usageState``) → validated;
- **200 + another state** → **400 ``InstalledBaseValidationFailed``** naming
  the item, the entry and its state (e.g. ``terminated`` — the spec scenario);
- **404** → **400** naming the item + the unknown entry (the source gave a
  definitive verdict);
- **400 from inventory-sync** (``NoSourceOfTruthAssigned``) → **503
  ``InstalledBaseUnavailable``** (a platform configuration fault — fail
  closed, never the sender's fault; the message names the type);
- **503 from inventory-sync / transport failure / any other non-2xx /
  malformed entry** → **503 ``InstalledBaseUnavailable``** (transient).

**Error hygiene (TM-20):** the 400/503 bodies name the item, the entry and
the reason class only — never the target's response body or internal detail.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "REQUIRED_ENTRY_STATE",
    "InstalledBaseClient",
    "InstalledBaseEntry",
    "Transport",
    "entry_state",
]

#: The inventory-sync read API's base path (the contract › servers).
INVENTORY_SYNC_BASE_PATH = "/tmf-api/inventorySyncManagement/v5"

#: The read client's timeout (seconds) and its environment override — bounded
#: below the 30 s API function budget (REV-IS-4 posture).
TIMEOUT_ENV = "GALAXY_INVENTORY_READ_TIMEOUT_S"
DEFAULT_TIMEOUT_S = 10.0

#: The entry state the lifecycle validation requires (design D4).
REQUIRED_ENTRY_STATE = "active"

#: The lifecycle item actions that trigger the installed-base validation.
LIFECYCLE_ACTIONS = frozenset({"modify", "delete"})

#: The state field each inventory type's entries carry.
_STATE_FIELD: dict[str, str] = {
    "product": "status",
    "service": "state",
    "resource": "usageState",
}


# --------------------------------------------------------------------------
# The boundary model (Pydantic v2; a malformed entry fails closed — T-15)
# --------------------------------------------------------------------------


class InstalledBaseEntry(BaseModel):
    """One installed-base entry as inventory-sync's read API returns it (the
    TMF637/638/639 shape subset + the Galaxy stamps). The ``id`` and the
    type's state field are **required** (a payload missing any of them is
    malformed → 503, fail closed); the rest is carried as delivered."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1)
    href: str | None = None
    type: str | None = Field(default=None, alias="@type")
    sourceSystem: str | None = None
    readAt: str | None = None


def entry_state(entry: dict[str, Any], inventory_type: str) -> str | None:
    """The entry's state (product ``status`` / service ``state`` / resource
    ``usageState``), or ``None`` when absent."""
    field = _STATE_FIELD[inventory_type]
    value = entry.get(field)
    return str(value) if isinstance(value, str) and value else None


# --------------------------------------------------------------------------
# The transport seam (injectable for tests — no network, no AWS)
# --------------------------------------------------------------------------


@runtime_checkable
class Transport(Protocol):
    """The HTTP surface the client uses (injectable for tests)."""

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]: ...


class _UrllibTransport:
    """The default transport: ``urllib.request`` (no new dependency).
    Redirects are **not** followed (the installed-base URL is fixed stack
    config — T-4)."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self,
            req: urllib.request.Request,
            fp: Any,
            code: int,
            msg: str,
            headers: Any,
            newurl: str,
        ) -> None:
            return None

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]:
        request = urllib.request.Request(
            url,
            data=body.encode("utf-8") if body is not None else None,
            headers=headers,
            method=method,
        )
        opener = urllib.request.build_opener(self._NoRedirect)
        try:
            with opener.open(request, timeout=timeout_s) as response:
                return int(response.status), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return int(exc.code), raw


def _timeout_s() -> float:
    raw = os.environ.get(TIMEOUT_ENV, "")
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_S


# --------------------------------------------------------------------------
# The TMF error constructors (error hygiene — TM-20)
# --------------------------------------------------------------------------


def _unavailable(detail: str) -> TmfApiError:
    """The 503 for every installed-base read fault. The message names the
    fault class only — never the target's response body or internal detail
    (TM-20)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="InstalledBaseUnavailable",
        message=f"Installed base unavailable: {detail}; the order was not accepted",
    )


def _validation_failed(item_label: str, entry_id: str, reason: str) -> TmfApiError:
    """The 400 for a definitive validation verdict. The message names the
    item, the entry and the reason class only — never the target's response
    body (TM-20)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InstalledBaseValidationFailed",
        message=(
            f"{item_label} references installed-base entry '{entry_id}' which {reason}"
        ),
    )


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class InstalledBaseClient:
    """The installed-base read by id through inventory-sync's read API (D4).

    ``GET {base_url}{INVENTORY_SYNC_BASE_PATH}/installedBase/{type}Inventory/
    {entry_id}`` with the product-ordering M2M bearer; the fixed base URL is
    stack config (``GALAXY_INVENTORY_SYNC_API_URL``) — no caller-supplied URL
    is ever fetched. The entry is resolved by **id only** (the ``href`` is
    never fetched — T-4). Every failure maps per the design's table and
    raises :class:`~galaxy_common.tmf.TmfApiError` (the caller's idempotency
    key is not consumed on a 503 — a retry re-reads).
    """

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        timeout_s: float | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._timeout_s = timeout_s if timeout_s is not None else _timeout_s()
        self._transport: Transport = (
            transport if transport is not None else _UrllibTransport()
        )

    def read_by_id(
        self,
        *,
        entry_id: str,
        inventory_type: Literal["product", "service", "resource"],
        item_label: str,
        correlation_id: str,
    ) -> tuple[InstalledBaseEntry, str | None]:
        """Read and validate-parse one installed-base entry by id; return
        ``(entry, state)`` — the state is the type's state field
        (``status``/``state``/``usageState``), ``None`` when absent. Raises
        ``TmfApiError`` per the design's mapping table."""
        if not self._base_url:
            # A configuration fault — intake fails cleanly (503).
            raise _unavailable(
                "GALAXY_INVENTORY_SYNC_API_URL is required for the installed-base read"
            )
        headers = {"Accept": "application/json"}
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        if self._token_provider is not None:
            headers["Authorization"] = f"Bearer {self._token_provider()}"
        # RC-IB-2 (TM-13 class): the entry id is caller-supplied (the TMF622
        # item's ``installedBaseReference.id``; the contract bounds it only by
        # minLength) — percent-encode it so a crafted id (``svc-1?x=2``,
        # ``../adoptionBatch``, ``a#b``) can never alter the effective request
        # (a query/fragment or a path traversal to another route). The
        # comparison in ``_parse_entry`` stays against the **original** id —
        # the server decodes the path and returns the raw id.
        encoded_entry_id = quote(entry_id, safe="")
        url = (
            f"{self._base_url}{INVENTORY_SYNC_BASE_PATH}/installedBase/"
            f"{inventory_type}Inventory/{encoded_entry_id}"
        )
        try:
            status, raw = self._transport.request(
                method="GET",
                url=url,
                headers=headers,
                body=None,
                timeout_s=self._timeout_s,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Never echo the exception detail (it may carry request context).
            raise _unavailable(
                f"the installed-base read is unreachable ({type(exc).__name__})"
            ) from None

        if status == 200:
            entry, state = self._parse_entry(
                raw, entry_id=entry_id, inventory_type=inventory_type
            )
            return entry, state
        if status == 404:
            # The source gave a definitive verdict: the entry does not exist.
            raise _validation_failed(
                item_label, entry_id, "does not exist in the installed base"
            )
        if status == 400:
            # A 400 from inventory-sync (NoSourceOfTruthAssigned) is a
            # platform configuration fault — fail closed, never the sender's
            # fault; the message names the type (TM-20: never the body).
            raise _unavailable(
                f"the installed base reports no source of truth assigned for "
                f"'{inventory_type}' inventory"
            )
        # 503 / any other non-2xx / transport-level fault — transient.
        raise _unavailable(f"the installed-base read answered HTTP {status}")

    def _parse_entry(
        self, raw: str, *, entry_id: str, inventory_type: str
    ) -> tuple[InstalledBaseEntry, str | None]:
        """Pydantic v2 validation of the entry at the boundary — a malformed
        payload is fail closed (503, T-15)."""
        import json

        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError:
            raise _unavailable("the installed base returned malformed JSON") from None
        if not isinstance(parsed, dict):
            raise _unavailable("the installed base returned an unexpected shape")
        try:
            entry = InstalledBaseEntry.model_validate(parsed)
        except ValidationError:
            # Never echo the validation detail (it may quote the payload).
            raise _unavailable(
                "the installed base returned a malformed entry"
            ) from None
        if entry.id != entry_id:
            # The read was by id; a different id is unusable data.
            raise _unavailable("the installed base returned a different entry")
        return entry, entry_state(parsed, inventory_type)
