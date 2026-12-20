"""Handler tests for the note handlers (task 4.4 — design › Handlers / D6):
``POST /note``, ``GET /note``, ``GET /note/{id}`` and ``DELETE /note/{id}``.
The task's verify pins: duplicate note submission returns the original with
exactly one note, non-author delete → 403 with the note still existing, and
unauthenticated requests → 401 with no data disclosed.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ADMIN, ORDER_OPERATIONS, PM
from galaxy_common.testing import make_api_event

from project_management import notes
from project_management.config import BASE_PATH


def note_body(
    proj: str,
    *,
    text: str = "permit inspection moved to Tuesday",
    site: str | None = None,
    order: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"text": text, "customerProjectId": proj}
    if site is not None:
        body["siteId"] = site
    if order is not None:
        body["orderId"] = order
    return body


def call_create(body: dict[str, Any], *, key: str = "k-note") -> dict[str, Any]:
    return notes.create_note_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/note",
            headers={"Idempotency-Key": key},
            body=body,
        ),
        None,
    )


def call_list(query: str = "") -> dict[str, Any]:
    return notes.list_note_handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/note", query_string=query), None
    )


def call_get(note_id: str) -> dict[str, Any]:
    return notes.get_note_handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/note/{note_id}"), None
    )


def call_delete(note_id: str) -> dict[str, Any]:
    return notes.delete_note_handler(
        make_api_event(method="DELETE", path=f"{BASE_PATH}/note/{note_id}"), None
    )


# --------------------------------------------------------------------------
# POST /note
# --------------------------------------------------------------------------


def test_create_note_success(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    resp = call_create(note_body(seeded["proj1"], site=seeded["site_a"]))
    assert resp["statusCode"] == 201, resp
    body = json.loads(resp["body"])
    # The author is the verified JWT sub — never caller-supplied.
    assert body["author"] == PM.subject
    assert body["text"] == "permit inspection moved to Tuesday"
    assert body["customerProjectId"] == seeded["proj1"]
    assert body["siteId"] == seeded["site_a"]
    assert body["createdAt"]
    # Exactly one NoteCreateEvent.
    types = [env["type"] for env in publisher.published]
    assert types == ["galaxy.project-management.NoteCreateEvent"]
    assert "location" in {k.lower() for k in resp["headers"]}


def test_create_note_duplicate_key_returns_original_with_one_note(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    first = call_create(note_body(seeded["proj1"]), key="k-dup")
    assert first["statusCode"] == 201
    second = call_create(note_body(seeded["proj1"]), key="k-dup")
    assert second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])
    # Exactly one note + one event.
    assert len(publisher.published) == 1
    listed = call_list(f"customerProjectId={seeded['proj1']}")
    assert len(json.loads(listed["body"])) == 1


def test_create_note_empty_text_is_400(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    resp = call_create(note_body(seeded["proj1"], text="   "))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "InvalidInput"
    assert publisher.published == []


def test_create_note_secret_pattern_text_is_400(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    """Board m-2245 (decision (b)): note text matching the platform outbox
    secret guard is a clean 400 ``SecretPatternContent`` — the transaction
    rolls back (nothing stored, no event published), the message names the
    offending field only and never echoes the value (design › Error model /
    No error leaks)."""
    as_caller(PM)
    resp = call_create(
        note_body(seeded["proj1"], text="password: hunter21234"), key="k-secret"
    )
    assert resp["statusCode"] == 400, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "SecretPatternContent"
    assert body["code"] == "400"
    assert "text" in body["message"]
    # The offending value never rides the error body.
    assert "hunter21234" not in resp["body"]
    # Nothing published, nothing stored.
    assert publisher.published == []
    listed = call_list(f"customerProjectId={seeded['proj1']}")
    assert json.loads(listed["body"]) == []


def test_create_note_site_of_another_project_is_400(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    resp = call_create(note_body(seeded["proj1"], site=seeded["site_x"]))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "ScopeTargetNotInProject"
    assert publisher.published == []


def test_create_note_unassigned_customer_is_403(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    resp = call_create(note_body(seeded["proj2"]))
    assert resp["statusCode"] == 403
    assert publisher.published == []


def test_create_note_unauthenticated_is_401(
    monkeypatch: pytest.MonkeyPatch, vp, dsql, seeded, publisher
) -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_unauthenticated(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION)

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_unauthenticated)
    resp = call_create(note_body(seeded["proj1"]))
    assert resp["statusCode"] == 401
    assert publisher.published == []


# --------------------------------------------------------------------------
# GET /note — per target, newest first
# --------------------------------------------------------------------------


def test_list_note_newest_first(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    call_create(note_body(seeded["proj1"], text="first"), key="k-1")
    call_create(note_body(seeded["proj1"], text="second"), key="k-2")
    call_create(note_body(seeded["proj1"], text="third"), key="k-3")
    resp = call_list(f"customerProjectId={seeded['proj1']}")
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert len(body) == 3
    # Newest first: the creation timestamps descend.
    timestamps = [item["createdAt"] for item in body]
    assert timestamps == sorted(timestamps, reverse=True)
    assert body[0]["text"] == "third"


def test_list_note_filters_by_site(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    call_create(
        note_body(seeded["proj1"], site=seeded["site_a"], text="a-note"), key="k-a"
    )
    call_create(
        note_body(seeded["proj1"], site=seeded["site_b"], text="b-note"), key="k-b"
    )
    resp = call_list(f"customerProjectId={seeded['proj1']}&siteId={seeded['site_a']}")
    body = json.loads(resp["body"])
    assert len(body) == 1
    assert body[0]["text"] == "a-note"


def test_list_note_paging_headers(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    for index in range(3):
        call_create(note_body(seeded["proj1"], text=f"n{index}"), key=f"k-{index}")
    resp = call_list(f"customerProjectId={seeded['proj1']}&limit=2&offset=0")
    headers = {k.lower(): v for k, v in resp["headers"].items()}
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "2"


def test_list_note_unassigned_customer_is_403_no_data(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    resp = call_list(f"customerProjectId={seeded['proj2']}")
    assert resp["statusCode"] == 403


# --------------------------------------------------------------------------
# GET /note/{id}
# --------------------------------------------------------------------------


def test_get_note_success(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    created = json.loads(call_create(note_body(seeded["proj1"]))["body"])
    resp = call_get(created["id"])
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["id"] == created["id"]


def test_get_note_unknown_is_404(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    resp = call_get(str(uuid.uuid4()))
    assert resp["statusCode"] == 404


def test_get_note_unassigned_customer_is_403(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    # A note on proj-2 (c-2); the PM (c-1) is refused with no note data.
    as_caller(ADMIN)
    created = json.loads(call_create(note_body(seeded["proj2"]))["body"])
    as_caller(PM)
    resp = call_get(created["id"])
    assert resp["statusCode"] == 403


# --------------------------------------------------------------------------
# DELETE /note/{id} — author-or-unrestricted-admin
# --------------------------------------------------------------------------


def test_delete_note_by_author_succeeds(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    created = json.loads(call_create(note_body(seeded["proj1"]))["body"])
    publisher.published.clear()
    resp = call_delete(created["id"])
    assert resp["statusCode"] == 204
    # Exactly one NoteDeleteEvent.
    types = [env["type"] for env in publisher.published]
    assert types == ["galaxy.project-management.NoteDeleteEvent"]
    # The note is gone.
    assert call_get(created["id"])["statusCode"] == 404


def test_delete_note_by_unrestricted_admin_succeeds(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    created = json.loads(call_create(note_body(seeded["proj1"]))["body"])
    as_caller(ADMIN)
    resp = call_delete(created["id"])
    assert resp["statusCode"] == 204


def test_delete_note_non_author_is_403_note_still_exists(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    # The note is authored by PM (user-pm); ORDER_OPERATIONS (user-ops) is
    # authorized for the same customer (c-1) but is neither the author nor an
    # unrestricted admin → 403, and the note still exists.
    as_caller(PM)
    created = json.loads(call_create(note_body(seeded["proj1"]))["body"])
    as_caller(ORDER_OPERATIONS)
    resp = call_delete(created["id"])
    assert resp["statusCode"] == 403
    body = json.loads(resp["body"])
    assert body["reason"] == "Forbidden"
    # The note still exists (verified as its author).
    as_caller(PM)
    assert call_get(created["id"])["statusCode"] == 200


def test_delete_note_unassigned_customer_is_403(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(ADMIN)
    created = json.loads(call_create(note_body(seeded["proj2"]))["body"])
    as_caller(PM)
    resp = call_delete(created["id"])
    assert resp["statusCode"] == 403


def test_delete_note_unknown_is_404(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    resp = call_delete(str(uuid.uuid4()))
    assert resp["statusCode"] == 404


def test_delete_note_repeated_is_404(as_caller, vp, dsql, seeded, publisher) -> None:
    as_caller(PM)
    created = json.loads(call_create(note_body(seeded["proj1"]))["body"])
    assert call_delete(created["id"])["statusCode"] == 204
    # A repeated delete of a gone note is honest 404 state.
    assert call_delete(created["id"])["statusCode"] == 404
