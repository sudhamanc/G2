"""The work-history read model and the control handlers (design §1, §7, §8
— task 4.5).

The ``workRecords`` collection (GSI1 ``records-by-time`` pagination,
``offset``/``limit`` + ``X-Total-Count``/``X-Result-Count``, filters
``kind``/``status``/``orderItemRef``/``siteRef``/``scenario``, ``fields=``
allow-list projection that **never drops the resource's required
fields** — the TEST-CPQ-1 / TEST-FS-2 convention; an all-whitespace selection
is treated as absent (TEST-FS-4); unknown attribute → TMF 400), the record read (live
materialized status for in-flight work; unknown → 404), ``GET /config``
(live config incl. the counters), ``PUT /config`` (the §8 merge),
``GET /scenarios`` (the six-scenario catalog), ``GET /workTypes[/{name}]``
(the seeded catalog — mapping-authoring aid; totals headers), ``POST /seed``
(get-or-create re-run) and ``POST /reset`` (run items deleted, config
restored to defaults **except ``callbackUrl`` preserved** — only an explicit
``PUT {"callbackUrl": null}`` clears it; seeded definitions re-put; answer
``{reset: true, clearedRecords: n}``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from fulfillment_core import deps
from fulfillment_core.config import validate_config_update
from fulfillment_core.materialize import materialize
from fulfillment_core.plan import SCENARIO_NAMES
from fulfillment_core.profile import VendorProfile
from fulfillment_core.scenario import SCENARIO_PARAMETERS
from fulfillment_core.store import (
    FulfillmentStore,
    epoch_ms_now,
)

__all__ = [
    "CONFIG_FIELDS_ALLOW_LIST",
    "CONFIG_REQUIRED_FIELDS",
    "RECORD_FIELDS_ALLOW_LIST",
    "RECORD_REQUIRED_FIELDS",
    "SCENARIO_FIELDS_ALLOW_LIST",
    "SCENARIO_REQUIRED_FIELDS",
    "WORKTYPE_FIELDS_ALLOW_LIST",
    "WORKTYPE_REQUIRED_FIELDS",
    "get_config",
    "get_work_record",
    "get_worktype",
    "list_scenarios",
    "list_work_records",
    "list_worktypes",
    "project_fields",
    "put_config",
    "reset",
    "seed",
]

#: The ``fields=`` allow-lists (contract › control reads). Identity fields
#: (``id``/``name``) are **always** present — ``fields=`` must never drop
#: them (TEST-CPQ-1).
CONFIG_FIELDS_ALLOW_LIST: frozenset[str] = frozenset(
    {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "callbackDelayMs",
        "callbackUrl",
        "timeoutHoldMs",
        "workCounter",
        "callCounter",
    }
)
RECORD_FIELDS_ALLOW_LIST: frozenset[str] = frozenset(
    {
        "id",
        "kind",
        "workRef",
        "workType",
        "orderItemRef",
        "siteRef",
        "scenario",
        "status",
        "idempotencyKey",
        "callbackDelivery",
        "createdAt",
        "updatedAt",
    }
)
WORKTYPE_FIELDS_ALLOW_LIST: frozenset[str] = frozenset(
    {"name", "kind", "serviceCategory", "statusProgression", "description"}
)
SCENARIO_FIELDS_ALLOW_LIST: frozenset[str] = frozenset({"name", "description"})

#: The required properties per resource (contract ``*.required`` — the
#: TEST-CPQ-1 / TEST-FS-2 convention, fixed + enforced on the CPQ simulator):
#: a ``fields=`` selection always keeps them, so a projection can never
#: produce a schema-violating body.
RECORD_REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "kind",
    "workRef",
    "orderItemRef",
    "siteRef",
    "scenario",
    "status",
    "idempotencyKey",
    "createdAt",
    "updatedAt",
)
CONFIG_REQUIRED_FIELDS: tuple[str, ...] = (
    "scenario",
    "seed",
    "latencyMs",
    "failureRate",
    "callbackDelayMs",
    "timeoutHoldMs",
)
SCENARIO_REQUIRED_FIELDS: tuple[str, ...] = ("name", "description")
WORKTYPE_REQUIRED_FIELDS: tuple[str, ...] = (
    "name",
    "kind",
    "serviceCategory",
    "statusProgression",
    "description",
)


def project_fields(
    item: dict[str, Any],
    fields: str | None,
    allow_list: frozenset[str],
    identity_keys: tuple[str, ...],
) -> dict[str, Any]:
    """Apply a ``fields=`` selection against the allow-list; unknown attribute
    → TMF 400; identity keys always present.

    An all-whitespace (or empty-parts) selection — e.g. ``fields=%0D`` — is
    treated as **absent** (the full item is returned), never as an empty
    projection (TEST-FS-4): a schema-valid ``fields=`` value must produce a
    schema-valid response."""
    if not fields:
        return dict(item)
    requested = [part.strip() for part in fields.split(",") if part.strip()]
    if not requested:
        return dict(item)
    unknown = [name for name in requested if name not in allow_list]
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"unknown fields attribute(s): {', '.join(sorted(unknown))}",
        )
    projected = {key: item[key] for key in requested if key in item}
    for identity in identity_keys:
        if identity in item:
            projected[identity] = item[identity]
    return projected


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

_RECORD_FILTER_KEYS: frozenset[str] = frozenset(
    {"kind", "status", "orderItemRef", "siteRef", "scenario"}
)


def _record_to_body(item: dict[str, Any]) -> dict[str, Any]:
    """The stored record → the contract's ``WorkRecord`` body."""
    delivery = item.get("callbackDelivery")
    return {
        "id": item.get("recordId"),
        "kind": item.get("kind"),
        "workRef": item.get("workRef"),
        "workType": item.get("workType"),
        "orderItemRef": item.get("orderItemRef"),
        "siteRef": item.get("siteRef"),
        "scenario": item.get("scenario"),
        "status": item.get("status"),
        "idempotencyKey": item.get("idempotencyKey"),
        "callbackDelivery": delivery,
        "createdAt": item.get("createdAtIso"),
        "updatedAt": item.get("updatedAtIso"),
    }


def list_work_records(
    store: FulfillmentStore,
    *,
    filters: Mapping[str, str],
    offset: int,
    limit: int,
    fields: str | None,
) -> tuple[list[dict[str, Any]], int]:
    """The paginated collection (newest-first); returns ``(page, total)`` —
    ``X-Total-Count`` is the filtered match count (full match scan — demo
    scale, NFR <= 10 000 records)."""
    unknown = set(filters) - _RECORD_FILTER_KEYS
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"unknown filter attribute(s): {', '.join(sorted(unknown))}",
        )
    clean_filters = {key: value for key, value in filters.items() if value}
    items = store.query_records(filters=clean_filters)
    total = len(items)
    page = items[offset : offset + limit]
    bodies = [_record_to_body(item) for item in page]
    projected = [
        project_fields(body, fields, RECORD_FIELDS_ALLOW_LIST, RECORD_REQUIRED_FIELDS)
        for body in bodies
    ]
    return projected, total


def get_work_record(
    store: FulfillmentStore, record_id: str, *, now_ms: int | None = None
) -> dict[str, Any] | None:
    """The record read: **live materialized status for in-flight work** (the
    record's stored ``status`` is refreshed at terminal writes — design §6);
    ``None`` when unknown (the router answers 404)."""
    item = store.get_record(record_id)
    if item is None:
        return None
    body = _record_to_body(item)
    work_ref = item.get("workRef")
    if work_ref:
        work = store.get_work(str(work_ref))
        if work is not None:
            now = now_ms if now_ms is not None else epoch_ms_now()
            body["status"] = materialize(work, now)
    return body


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def get_config(store: FulfillmentStore, *, fields: str | None = None) -> dict[str, Any]:
    """The live config including the counters (design §8)."""
    config = store.get_config()
    if config is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message="configuration is not seeded",
        )
    body = {
        "scenario": config.get("scenario"),
        "seed": config.get("seed"),
        "latencyMs": config.get("latencyMs"),
        "failureRate": config.get("failureRate"),
        "callbackDelayMs": config.get("callbackDelayMs"),
        "callbackUrl": config.get("callbackUrl"),
        "timeoutHoldMs": config.get("timeoutHoldMs"),
        "workCounter": config.get("workCounter") or 0,
        "callCounter": config.get("callCounter") or 0,
    }
    return project_fields(
        body, fields, CONFIG_FIELDS_ALLOW_LIST, CONFIG_REQUIRED_FIELDS
    )


def put_config(
    store: FulfillmentStore,
    body: Mapping[str, Any],
    *,
    url_validator: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """The §8 merge: validate **all** provided fields first, then a single
    ``UpdateItem`` applying exactly the validated set — atomic,
    all-or-nothing; invalid → TMF 400 with the **previous configuration
    remaining in effect**. Returns the new config."""
    validator = url_validator if url_validator is not None else deps.get_url_validator()
    validated = validate_config_update(body, url_validator=validator)
    store.update_config(validated)
    return get_config(store)


# ---------------------------------------------------------------------------
# Scenarios / work types
# ---------------------------------------------------------------------------


def list_scenarios(
    store: FulfillmentStore, *, fields: str | None = None
) -> list[dict[str, Any]]:
    """The six-scenario catalog (the seeded ``SCENARIO#`` items; the static
    catalog is the fallback before seeding)."""
    items = store.list_scenarios()
    if not items:
        items = [
            {"name": name, **SCENARIO_PARAMETERS.get(name, {})}
            for name in SCENARIO_NAMES
        ]
    bodies = [
        {
            "name": item.get("name") or item.get("sk"),
            "description": item.get("description"),
        }
        for item in items
    ]
    return [
        project_fields(
            body, fields, SCENARIO_FIELDS_ALLOW_LIST, SCENARIO_REQUIRED_FIELDS
        )
        for body in bodies
    ]


def list_worktypes(
    store: FulfillmentStore, *, fields: str | None = None
) -> list[dict[str, Any]]:
    """The seeded work-type catalog (mapping-authoring aid)."""
    bodies = [_worktype_body(item) for item in store.list_worktypes()]
    return [
        project_fields(
            body, fields, WORKTYPE_FIELDS_ALLOW_LIST, WORKTYPE_REQUIRED_FIELDS
        )
        for body in bodies
    ]


def get_worktype(
    store: FulfillmentStore, name: str, *, fields: str | None = None
) -> dict[str, Any] | None:
    item = store.get_worktype(name)
    if item is None:
        return None
    return project_fields(
        _worktype_body(item),
        fields,
        WORKTYPE_FIELDS_ALLOW_LIST,
        WORKTYPE_REQUIRED_FIELDS,
    )


def _worktype_body(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": item.get("name") or item.get("sk"),
        "kind": item.get("kind"),
        "serviceCategory": item.get("serviceCategory"),
        "statusProgression": item.get("statusProgression"),
        "description": item.get("description"),
    }


# ---------------------------------------------------------------------------
# Seed / reset
# ---------------------------------------------------------------------------


def seed(
    store: FulfillmentStore,
    profile: VendorProfile,
    *,
    default_config: Mapping[str, Any],
) -> dict[str, Any]:
    """The get-or-create seed re-run (design §7): ``CONFIG#global`` created
    **only if absent** (a redeploy never wipes an operator's configuration);
    ``WORKTYPE#``/``SCENARIO#`` definitions put (identical data every deploy
    — safe to re-put). Returns the seeded counts."""
    created = store.put_config_if_absent(dict(default_config))
    for definition in profile.work_types:
        store.put_worktype(
            {
                "name": definition.name,
                "kind": definition.kind,
                "serviceCategory": definition.service_category,
                "statusProgression": list(definition.status_progression),
                "stepDurationsMs": list(definition.step_durations_ms),
                "description": definition.description,
            }
        )
    for name in SCENARIO_NAMES:
        store.put_scenario({"name": name, **SCENARIO_PARAMETERS.get(name, {})})
    return {
        "seeded": True,
        "configCreated": created,
        "workTypes": len(profile.work_types),
        "scenarios": len(SCENARIO_NAMES),
    }


def reset(
    store: FulfillmentStore,
    profile: VendorProfile,
    *,
    default_config: Mapping[str, Any],
) -> dict[str, Any]:
    """The reset (design §7): delete every run item (``WORK#``/``WORKIDX#``/
    ``RECORD#``/``IDEM#``/``FAILSEEN#`` prefixes, ``BatchWriteItem`` in
    chunks of 25); restore ``CONFIG#global`` to defaults **except
    ``callbackUrl``, which is preserved** (environment wiring — only an
    explicit ``PUT {"callbackUrl": null}`` clears it; the NRM precedent);
    re-put the seeded definitions. Answer ``{reset: true, clearedRecords: n}``."""
    keys = store.scan_run_item_keys()
    cleared = store.delete_run_items(keys)
    current = store.get_config() or {}
    preserved_url = current.get("callbackUrl")
    restored: dict[str, Any] = {
        key: value for key, value in default_config.items() if key != "callbackUrl"
    }
    if preserved_url is not None:
        restored["callbackUrl"] = preserved_url
    store.update_config(restored)
    if store.get_config() is None:  # pragma: no cover — defensive
        store.put_config_if_absent(dict(default_config))
    seed(store, profile, default_config=default_config)
    return {"reset": True, "clearedRecords": cleared}
