"""``userGroupAuthority`` handler (add-user-groups task 3.1) — the Studio
authority probe (design › Decision 7, Handlers step 1; ADR-0051).

`GET /userGroupAuthority` is a read-only singleton returning only the two
booleans a caller's screen gate needs:

- ``platformAdmin`` — the caller holds the ``admin`` role;
- ``groupAdmin`` — the caller administers at least one user group
  (``identity_user_group_admin`` read at decision time, no cache).

The response carries no group or user data. Any authenticated ``User`` is
permitted by the ``readUserGroupAuthority`` Cedar permit; a Client (M2M)
token is refused 403 (every new permit is guarded ``principal is User``).
Cedar decides before the directory read: a deny is 403 and a policy outage is
503 ``PolicyServiceUnavailable`` (fail closed). A failing administered-groups
read also fails closed — 503 with one ``request.unavailable`` audit row.
"""

from __future__ import annotations

from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.directory import administered_group_ids
from galaxy_common.policy import authorize

from identity_access import deps
from identity_access.config import API_BASE_PATH, auth_config
from identity_access.group_auth import _fail_closed
from identity_access.tmf_helpers import apply_fields_one

__all__ = ["handler", "user_group_authority"]

_READ_GROUP_AUTHORITY = "readUserGroupAuthority"
_AUTHORITY_RESOURCE = "UserGroupAuthority"
_AUTHORITY_ID = "authority"
_AUTHORITY_HREF = f"{API_BASE_PATH}/userGroupAuthority"
_ADMIN_ROLE = "admin"


def user_group_authority(request: TmfRequest) -> TmfResponse:
    """``GET /userGroupAuthority`` — decide, then report the two booleans."""
    authorize(
        action=_READ_GROUP_AUTHORITY,
        resource=_AUTHORITY_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    caller = current_caller()
    if caller is None:
        # Defensive: only reachable behind tmf_handler(auth=...).
        raise RuntimeError(
            "identity_access.group_authority requires an authenticated caller"
        )
    try:
        administered = administered_group_ids(
            caller.subject, provider=deps.get_provider()
        )
    except Exception as exc:
        raise _fail_closed(
            caller,
            action=_READ_GROUP_AUTHORITY,
            resource=_AUTHORITY_RESOURCE,
            exc=exc,
        ) from exc
    body: dict[str, Any] = {
        "id": _AUTHORITY_ID,
        "href": _AUTHORITY_HREF,
        "@type": _AUTHORITY_RESOURCE,
        "platformAdmin": _ADMIN_ROLE in caller.roles,
        "groupAdmin": len(administered) > 0,
    }
    return TmfResponse(200, apply_fields_one(body, request))


def user_group_authority_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/userGroupAuthority`` request (a singleton read only)."""
    if request.method.upper() == "GET":
        return user_group_authority(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# A read-only route: the delivered gateway never wraps GET/HEAD/OPTIONS
# (ICA-13), so `userGroupAuthority` is never persisted or replayed.
handler = tmf_handler(
    user_group_authority_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="userGroupAuthority",
    auth=auth_config(),
)
