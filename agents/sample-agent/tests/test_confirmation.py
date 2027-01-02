"""Unit tests for ``runtime/confirmation.py``.

Task 3.2 of ``add-agent-runtime-and-mcp-gateway``. Pins design › Confirmation
protocol and threat-model T-3 / E-6 / I-6 / R-6: the runtime-owned, process-local
confirmation store keyed by ``(sessionId, sub)``, the canonical arguments hash,
600 s expiry, single use, the ``ConfirmationMismatch`` rejection and the
idempotency key derivation.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from galaxy_sample_agent.runtime import confirmation
from galaxy_sample_agent.runtime.confirmation import (
    AcceptedConfirmation,
    ConfirmationMismatch,
    ConfirmationRequest,
    ConfirmationStore,
    ConfirmChoice,
    InvalidArguments,
    PendingConfirmation,
    accept_confirmation,
    args_hash,
    canonical_arguments,
    idempotency_key,
)

SOURCE_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_sample_agent"
    / "runtime"
    / "confirmation.py"
)

SESSION = "sess-3f7a9c2e1b4d4e8a9c2f5d6e7f8a9b0c"
OTHER_SESSION = "sess-other-0123456789abcdef0123456789abcdef"
SUB = "u-2"
OTHER_SUB = "u-1"
CORRELATION = "corr-1"
CONFIRM_CORRELATION = "corr-2"
TOOL = "updateProductSpecification"

#: Derived by hand from the design formula
#: ``json.dumps({"id": "ps-1", "lifecycleStatus": "active"},
#: sort_keys=True, separators=(",", ":"), ensure_ascii=True)``.
ARGUMENTS: dict[str, Any] = {"id": "ps-1", "lifecycleStatus": "active"}
ARGS_HASH = "5bdb7a49a253568b2de9b862251c7b661c63360a537c9ebf9b7c2a91e6ddabb4"

#: Derived by hand from
#: ``"idem-" + sha256("u-2|updateProductSpecification|<argsHash>|<id>").hexdigest()[:32]``.
CONFIRMATION_ID = "0a1b2c3d-0000-4000-8000-000000000001"
IDEMPOTENCY_KEY = "idem-77ab55978137cbdb7f586c090c767fd8"

EXPIRY_SECONDS = 600.0


class _Clock:
    """Controllable epoch-seconds clock (no sleeps)."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def store(clock: _Clock) -> ConfirmationStore:
    return ConfirmationStore(clock=clock)


def _propose(store: ConfirmationStore, **overrides: Any) -> PendingConfirmation:
    return store.propose(
        session_id=overrides.get("session_id", SESSION),
        sub=overrides.get("sub", SUB),
        tool=overrides.get("tool", TOOL),
        arguments=overrides.get("arguments", ARGUMENTS),
        correlation_id=overrides.get("correlation_id", CORRELATION),
    )


def _accept(
    pending: PendingConfirmation,
    *,
    session_id: str = SESSION,
    sub: str = SUB,
    correlation_id: str = CONFIRM_CORRELATION,
) -> ConfirmationRequest:
    return ConfirmationRequest(
        sessionId=session_id,
        sub=sub,
        correlationId=correlation_id,
        confirm=ConfirmChoice(id=pending.id, approve=True),
    )


# --- Canonical arguments and hashing --------------------------------------


def test_confirmation__canonical_arguments__is_sorted_compact_ascii_json() -> None:
    assert (
        canonical_arguments({"lifecycleStatus": "active", "id": "ps-1"})
        == '{"id":"ps-1","lifecycleStatus":"active"}'
    )
    assert (
        canonical_arguments({"note": "caf\u00e9", "id": "ps-1"})
        == '{"id":"ps-1","note":"caf\\u00e9"}'
    )
    assert (
        canonical_arguments({"b": [1, 2, {"z": None, "a": True}], "a": "x"})
        == '{"a":"x","b":[1,2,{"a":true,"z":null}]}'
    )
    assert (
        canonical_arguments({"limit": 1.5, "offset": 0, "id": "ps-1"})
        == '{"id":"ps-1","limit":1.5,"offset":0}'
    )


def test_confirmation__canonical_arguments__rejects_a_non_object_top_level_value() -> (
    None
):
    with pytest.raises(InvalidArguments):
        canonical_arguments(cast(Mapping[str, Any], ["ps-1"]))
    with pytest.raises(InvalidArguments):
        args_hash(cast(Mapping[str, Any], "ps-1"))


def test_confirmation__args_hash__is_stable_across_key_order_and_changes_with_arguments(
    store: ConfirmationStore,
) -> None:
    reordered: dict[str, Any] = {"lifecycleStatus": "active", "id": "ps-1"}

    assert args_hash(ARGUMENTS) == ARGS_HASH
    assert args_hash(reordered) == ARGS_HASH
    assert args_hash({"id": "ps-1", "lifecycleStatus": "test"}) != ARGS_HASH
    assert _propose(store, arguments=reordered).argsHash == ARGS_HASH


@pytest.mark.parametrize(
    "arguments",
    [
        {"id": object()},
        {"id": b"bytes"},
        {"id": {1: "non-string-key"}},
        {"id": float("nan")},
        {"id": float("inf")},
        {"id": ("a", "tuple")},
        {"id": {"deep": {"nested": object()}}},
    ],
    ids=[
        "object",
        "bytes",
        "non-string-key",
        "nan",
        "infinity",
        "tuple",
        "nested-object",
    ],
)
def test_confirmation__arguments__reject_non_json_values_before_hashing(
    store: ConfirmationStore, arguments: dict[str, Any]
) -> None:
    with pytest.raises(InvalidArguments):
        canonical_arguments(arguments)
    with pytest.raises(InvalidArguments):
        args_hash(arguments)
    with pytest.raises(InvalidArguments):
        _propose(store, arguments=arguments)
    assert store.pending_for(SESSION, SUB) is None


# --- Store record shapes and proposal ------------------------------------


def test_confirmation__records__are_frozen_dataclasses_with_design_fields() -> None:
    assert [field.name for field in dataclasses.fields(PendingConfirmation)] == [
        "id",
        "sessionId",
        "sub",
        "tool",
        "arguments",
        "argsHash",
        "correlationId",
        "createdAt",
        "expiresAt",
    ]
    assert [field.name for field in dataclasses.fields(AcceptedConfirmation)] == [
        "id",
        "sessionId",
        "sub",
        "tool",
        "argsHash",
        "correlationId",
        "createdAt",
        "expiresAt",
        "consumedAt",
    ]
    assert PendingConfirmation.__dataclass_params__.frozen
    assert AcceptedConfirmation.__dataclass_params__.frozen


def test_confirmation__propose__stores_one_pending_under_session_and_sub(
    store: ConfirmationStore, clock: _Clock
) -> None:
    pending = _propose(store)

    assert isinstance(pending.id, str) and pending.id
    assert pending.sessionId == SESSION
    assert pending.sub == SUB
    assert pending.tool == TOOL
    assert pending.arguments == ARGUMENTS
    assert pending.argsHash == ARGS_HASH
    assert pending.correlationId == CORRELATION
    assert pending.createdAt == clock()
    assert pending.expiresAt == clock() + EXPIRY_SECONDS

    assert store.pending_for(SESSION, SUB) == pending
    # Keyed by (sessionId, sub): another session or another user sees nothing.
    assert store.pending_for(OTHER_SESSION, SUB) is None
    assert store.pending_for(SESSION, OTHER_SUB) is None
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None


def test_confirmation__propose__stores_canonical_copy_of_arguments(
    store: ConfirmationStore,
) -> None:
    caller_arguments: dict[str, Any] = dict(ARGUMENTS)
    pending = _propose(store, arguments=caller_arguments)

    # Mutating the caller's dict afterwards cannot change what was proposed.
    caller_arguments["lifecycleStatus"] = "retired"

    assert pending.arguments == {"id": "ps-1", "lifecycleStatus": "active"}
    assert pending.argsHash == ARGS_HASH
    assert store.pending_for(SESSION, SUB) == pending


def test_confirmation__propose__replaces_previous_live_pending_for_the_key(
    store: ConfirmationStore,
) -> None:
    first = _propose(store, arguments={"id": "ps-1", "lifecycleStatus": "active"})
    second = _propose(store, arguments={"id": "ps-2", "lifecycleStatus": "active"})

    assert second.id != first.id
    assert store.pending_for(SESSION, SUB) == second

    # The replaced proposal id is no longer acceptable.
    with pytest.raises(ConfirmationMismatch):
        accept_confirmation(_accept(first), store)
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=first.argsHash) is None
    assert store.pending_for(SESSION, SUB) == second


# --- Accepting a confirmation ---------------------------------------------


def test_confirmation__accept_confirmation__moves_pending_to_accepted(
    store: ConfirmationStore, clock: _Clock
) -> None:
    pending = _propose(store)
    clock.advance(10.0)
    accepted = accept_confirmation(_accept(pending), store)

    assert isinstance(accepted, AcceptedConfirmation)
    assert accepted.id == pending.id
    assert accepted.sessionId == SESSION
    assert accepted.sub == SUB
    assert accepted.tool == TOOL
    assert accepted.argsHash == ARGS_HASH
    assert accepted.correlationId == CONFIRM_CORRELATION
    assert accepted.createdAt == clock()
    assert accepted.expiresAt == clock() + EXPIRY_SECONDS
    assert accepted.consumedAt is None

    assert store.pending_for(SESSION, SUB) is None
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) == accepted
    # Accepted confirms are keyed by (sessionId, sub) as well.
    assert (
        store.accepted_for(OTHER_SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None
    )
    assert (
        store.accepted_for(SESSION, OTHER_SUB, tool=TOOL, args_hash=ARGS_HASH) is None
    )


def test_confirmation__accept_confirmation__without_confirm_field_is_noop(
    store: ConfirmationStore,
) -> None:
    pending = _propose(store)
    request = ConfirmationRequest(
        sessionId=SESSION, sub=SUB, correlationId="corr-noconfirm", confirm=None
    )

    assert accept_confirmation(request, store) is None
    assert store.pending_for(SESSION, SUB) == pending
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None


def test_confirmation__accept_confirmation__rejects_mismatch_unknown_and_not_approved(
    store: ConfirmationStore,
) -> None:
    pending = _propose(store)

    wrong_id = ConfirmationRequest(
        sessionId=SESSION,
        sub=SUB,
        correlationId="corr-wrong",
        confirm=ConfirmChoice(id="another-id", approve=True),
    )
    not_approved = ConfirmationRequest(
        sessionId=SESSION,
        sub=SUB,
        correlationId="corr-noapprove",
        confirm=ConfirmChoice(id=pending.id, approve=False),
    )

    for request in (wrong_id, not_approved):
        with pytest.raises(ConfirmationMismatch) as excinfo:
            accept_confirmation(request, store)
        assert excinfo.value.code == "ConfirmationMismatch"
        assert excinfo.value.http_status == 400
        # No state change: the live pending proposal stays, no accepted record.
        assert store.pending_for(SESSION, SUB) == pending
        assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None

    # Unknown id for a key with no proposal at all.
    unknown = ConfirmationRequest(
        sessionId=OTHER_SESSION,
        sub=OTHER_SUB,
        correlationId="corr-unknown",
        confirm=ConfirmChoice(id="does-not-exist", approve=True),
    )
    with pytest.raises(ConfirmationMismatch):
        accept_confirmation(unknown, store)
    assert store.pending_for(OTHER_SESSION, OTHER_SUB) is None
    assert (
        store.accepted_for(OTHER_SESSION, OTHER_SUB, tool=TOOL, args_hash=ARGS_HASH)
        is None
    )


def test_confirmation__accept_confirmation__rejects_id_from_another_sub_or_session(
    store: ConfirmationStore, clock: _Clock
) -> None:
    pending = _propose(store)

    wrong_sub = _accept(pending, sub=OTHER_SUB)
    wrong_session = _accept(pending, session_id=OTHER_SESSION)

    for request in (wrong_sub, wrong_session):
        with pytest.raises(ConfirmationMismatch):
            accept_confirmation(request, store)

    # The legitimate proposal for (SESSION, SUB) is untouched and still
    # acceptable; neither foreign key received an accepted confirmation.
    assert store.pending_for(SESSION, SUB) == pending
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None
    assert (
        store.accepted_for(OTHER_SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None
    )
    assert (
        store.accepted_for(SESSION, OTHER_SUB, tool=TOOL, args_hash=ARGS_HASH) is None
    )

    clock.advance(1.0)
    accepted = accept_confirmation(_accept(pending), store)
    assert accepted is not None
    assert accepted.id == pending.id


def test_confirmation__accepted_matches_only_same_tool_and_arguments_hash(
    store: ConfirmationStore,
) -> None:
    # T-3: the accepted confirmation carries the stored canonical arguments;
    # a call with different arguments has a different hash and never matches.
    pending = _propose(store)
    accept_confirmation(_accept(pending), store)

    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is not None
    other_hash = args_hash({"id": "ps-1", "lifecycleStatus": "retired"})
    assert other_hash != ARGS_HASH
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=other_hash) is None
    assert (
        store.accepted_for(
            SESSION, SUB, tool="getProductSpecification", args_hash=ARGS_HASH
        )
        is None
    )


def test_confirmation__accept_request__carries_only_the_confirmation_id_and_flag() -> (
    None
):
    # The confirming turn submits only the opaque id and the approve flag; the
    # runtime never accepts arguments from the confirmation request.
    assert [field.name for field in dataclasses.fields(ConfirmChoice)] == [
        "id",
        "approve",
    ]
    assert [field.name for field in dataclasses.fields(ConfirmationRequest)] == [
        "sessionId",
        "sub",
        "correlationId",
        "confirm",
    ]


# --- Expiry (600 s via the injected clock) -------------------------------


def test_confirmation__expiry__pending_expires_after_600_seconds(
    store: ConfirmationStore, clock: _Clock
) -> None:
    pending = _propose(store)

    clock.advance(EXPIRY_SECONDS - 0.001)
    assert store.pending_for(SESSION, SUB) == pending

    clock.advance(0.002)  # now 600.001 s after proposal
    assert store.pending_for(SESSION, SUB) is None
    with pytest.raises(ConfirmationMismatch):
        accept_confirmation(_accept(pending), store)
    assert store.pending_for(SESSION, SUB) is None


def test_confirmation__expiry__accepted_confirmation_expires_after_600_seconds(
    store: ConfirmationStore, clock: _Clock
) -> None:
    pending = _propose(store)
    clock.advance(5.0)
    accepted = accept_confirmation(_accept(pending), store)
    assert accepted is not None

    clock.advance(EXPIRY_SECONDS - 0.001)
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) == accepted

    clock.advance(0.002)
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None


# --- Single use ----------------------------------------------------------


def test_confirmation__single_use__consumed_confirmation_no_longer_matches(
    store: ConfirmationStore, clock: _Clock
) -> None:
    pending = _propose(store)
    clock.advance(2.0)
    accepted = accept_confirmation(_accept(pending), store)
    assert accepted is not None

    clock.advance(1.0)
    consumed = store.consume(accepted)

    assert consumed.consumedAt == clock()
    assert store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH) is None
    with pytest.raises(ValueError, match="no longer live"):
        store.consume(accepted)

    # A second identical call needs a fresh confirmation.
    fresh_pending = _propose(store)
    assert fresh_pending.id != pending.id
    fresh_accepted = accept_confirmation(_accept(fresh_pending), store)
    assert fresh_accepted is not None
    assert (
        store.accepted_for(SESSION, SUB, tool=TOOL, args_hash=ARGS_HASH)
        == fresh_accepted
    )


# --- Per-invocation sweep ------------------------------------------------


def test_confirmation__sweep__drops_expired_pending_and_accepted_records(
    store: ConfirmationStore, clock: _Clock
) -> None:
    expired_pending = _propose(store, session_id="sess-expired-pending", sub="u-a")
    expired_accepted_pending = _propose(
        store, session_id="sess-expired-accepted", sub="u-b"
    )
    expired_accepted = accept_confirmation(
        _accept(
            expired_accepted_pending, session_id="sess-expired-accepted", sub="u-b"
        ),
        store,
    )
    assert expired_accepted is not None

    clock.advance(10.0)
    live_pending = _propose(store, session_id="sess-live-pending", sub="u-c")
    live_accepted_pending = _propose(store, session_id="sess-live-accepted", sub="u-d")
    live_accepted = accept_confirmation(
        _accept(live_accepted_pending, session_id="sess-live-accepted", sub="u-d"),
        store,
    )
    assert live_accepted is not None

    clock.advance(EXPIRY_SECONDS - 10.0 + 0.5)
    dropped = store.sweep()

    assert dropped == 2
    assert store.pending_for(expired_pending.sessionId, expired_pending.sub) is None
    assert (
        store.accepted_for(
            expired_accepted.sessionId,
            expired_accepted.sub,
            tool=TOOL,
            args_hash=ARGS_HASH,
        )
        is None
    )
    assert store.pending_for(live_pending.sessionId, live_pending.sub) == live_pending
    assert (
        store.accepted_for(
            live_accepted.sessionId,
            live_accepted.sub,
            tool=TOOL,
            args_hash=ARGS_HASH,
        )
        == live_accepted
    )
    # Nothing expired on the second sweep.
    assert store.sweep() == 0


# --- Idempotency key -----------------------------------------------------


def test_confirmation__idempotency_key__matches_derivation_vector() -> None:
    key = idempotency_key(SUB, TOOL, ARGS_HASH, CONFIRMATION_ID)

    assert key == IDEMPOTENCY_KEY
    assert key.startswith("idem-")
    assert len(key) == 5 + 32


def test_confirmation__idempotency_key__is_distinct_across_sub_tool_args_and_confirmation() -> (
    None
):
    base = idempotency_key(SUB, TOOL, ARGS_HASH, CONFIRMATION_ID)
    keys = {
        base,
        idempotency_key(OTHER_SUB, TOOL, ARGS_HASH, CONFIRMATION_ID),
        idempotency_key(SUB, "getProductSpecification", ARGS_HASH, CONFIRMATION_ID),
        idempotency_key(
            SUB,
            TOOL,
            args_hash({"id": "ps-2", "lifecycleStatus": "active"}),
            CONFIRMATION_ID,
        ),
        idempotency_key(
            SUB,
            TOOL,
            ARGS_HASH,
            "0a1b2c3d-0000-4000-8000-000000000002",
        ),
    }

    assert len(keys) == 5


def test_confirmation__idempotency_key__is_stable_for_the_same_accepted_call(
    store: ConfirmationStore,
) -> None:
    pending = _propose(store)
    accepted = accept_confirmation(_accept(pending), store)
    assert accepted is not None

    # Retrying the same confirmed call uses the same idempotency key.
    assert idempotency_key(
        accepted.sub, accepted.tool, accepted.argsHash, accepted.id
    ) == idempotency_key(accepted.sub, accepted.tool, accepted.argsHash, accepted.id)


# --- Process-local / isolation invariants --------------------------------


def test_confirmation__store__isolates_concurrent_keys() -> None:
    store = ConfirmationStore(clock=lambda: 1_000.0)

    def propose_and_read(index: int) -> tuple[str, Any]:
        pending = store.propose(
            session_id=f"sess-{index:04d}",
            sub=f"user-{index:04d}",
            tool=TOOL,
            arguments={"id": f"ps-{index}", "lifecycleStatus": "active"},
            correlation_id=f"corr-{index}",
        )
        return pending.sessionId, store.pending_for(pending.sessionId, pending.sub)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(propose_and_read, range(32)))

    for index, (session_id, pending) in enumerate(results):
        assert session_id == f"sess-{index:04d}"
        assert pending is not None
        assert pending.arguments == {
            "id": f"ps-{index}",
            "lifecycleStatus": "active",
        }


def test_confirmation__module__imports_no_adk_or_testing_package() -> None:
    tree = ast.parse(SOURCE_PATH.read_text(encoding="utf-8"), filename=str(SOURCE_PATH))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")

    for name in imported:
        assert not name.startswith("google"), name
        assert "adk" not in name, name
        assert not name.startswith("galaxy_sample_agent.testing"), name


def test_confirmation__module__exports_design_helpers() -> None:
    for name in (
        "PendingConfirmation",
        "AcceptedConfirmation",
        "ConfirmationStore",
        "ConfirmationMismatch",
        "accept_confirmation",
        "canonical_arguments",
        "args_hash",
        "idempotency_key",
    ):
        assert hasattr(confirmation, name)


def test_confirmation__args_hash__matches_sha256_of_canonical_json() -> None:
    canonical = canonical_arguments(ARGUMENTS)
    assert canonical == '{"id":"ps-1","lifecycleStatus":"active"}'
    assert args_hash(ARGUMENTS) == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
