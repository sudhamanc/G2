"""Unit tests for the submission-history handlers (task 4.5, design §1, §2a).

Spec scenarios: "Submission is retrievable by id", "Collection retrieval
reports totals", "Reset clears the history", plus 401/403 on reset/seed and
the ``fields=`` allow-list and filters.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from cpq_testkit import ADMIN_TOKEN, PM_TOKEN

from cpq_simulator.seed import SEED_AGREEMENTS, SEED_TEMPLATES

PUBLIC_TARGET = "https://abc123.execute-api.us-east-2.amazonaws.com"


@pytest.fixture
def with_submissions(api: Any) -> Any:
    """The api fixture with the target pointed and three submissions recorded."""
    client = api[0]
    client.call("PUT", "/config", {"targetUrl": PUBLIC_TARGET})
    for i in range(3):
        status, _record, _headers = client.call(
            "POST", "/submissions", {}, headers={"Idempotency-Key": f"hist-{i}"}
        )
        assert status == 201
        time.sleep(0.01)  # stagger created_at so newest-first ordering is stable
    return api


def test_submission_is_retrievable_by_id(with_submissions: Any) -> None:
    """Spec: the record returns with all its fields."""
    client, _target, _sqs, _events, _db = with_submissions
    _status, page, _headers = client.call("GET", "/submissions")
    submission_id = page[0]["id"]  # newest first
    status, record, _headers = client.call("GET", f"/submissions/{submission_id}")
    assert status == 200
    assert record["@type"] == "Submission"
    assert record["href"] == f"/_sim/cpq/submissions/{submission_id}"
    # every documented field is present
    for field in (
        "externalId",
        "idempotencyKey",
        "templateId",
        "scenario",
        "channel",
        "status",
        "request",
        "responseStatus",
        "responseBody",
        "orderId",
        "attempts",
        "attemptLog",
        "createdAt",
        "updatedAt",
    ):
        assert field in record, field
    assert record["status"] == "completed"
    assert record["orderId"] == "po-1"


def test_unknown_submission_is_404(with_submissions: Any) -> None:
    client, _target, _sqs, _events, _db = with_submissions
    status, payload, _headers = client.call("GET", "/submissions/nope")
    assert status == 404
    assert payload["reason"] == "NotFound"


def test_collection_retrieval_reports_totals(with_submissions: Any) -> None:
    """Spec: at most `limit` records with consistent X-Total-Count / X-Result-Count."""
    client, _target, _sqs, _events, _db = with_submissions
    status, page, headers = client.call("GET", "/submissions", query="offset=0&limit=2")
    assert status == 200
    assert len(page) == 2
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "2"
    # the second page
    _status, page2, headers2 = client.call(
        "GET", "/submissions", query="offset=2&limit=2"
    )
    assert len(page2) == 1
    assert headers2["x-total-count"] == "3"
    assert headers2["x-result-count"] == "1"
    # newest first
    assert page[0]["id"] != page2[0]["id"]


def test_collection_filters(with_submissions: Any) -> None:
    client, _target, _sqs, _events, _db = with_submissions
    # by scenario
    _status, page, headers = client.call("GET", "/submissions", query="scenario=happy")
    assert headers["x-total-count"] == "3"
    # by status
    _status, page, headers = client.call(
        "GET", "/submissions", query="status=completed"
    )
    assert headers["x-total-count"] == "3"
    _status, page, headers = client.call("GET", "/submissions", query="status=rejected")
    assert headers["x-total-count"] == "0"
    # by externalId (exact)
    _status, page, headers = client.call("GET", "/submissions", query="scenario=happy")
    external_id = page[0]["externalId"]
    _status, page, headers = client.call(
        "GET", "/submissions", query=f"externalId={external_id}"
    )
    assert headers["x-total-count"] == "1"
    # an invalid filter value is a 400
    status, _payload, _headers = client.call(
        "GET", "/submissions", query="status=bogus"
    )
    assert status == 400


def test_filtered_collection_is_newest_first(with_submissions: Any) -> None:
    """RC-1: the filtered path pages from the NEWEST end, like the contract.

    ``SubmissionCollection`` is "a page of submission records, newest first"
    for every mode. A filtered query (``?status=``) must return the same
    order as the unfiltered list restricted to the matches — the inverted
    ``ScanIndexForward`` polarity in ``store._query_entity`` (RC-1) made the
    filtered path oldest-first and this test fails on it.
    """
    client, _target, _sqs, _events, _db = with_submissions
    _status, unfiltered, _headers = client.call("GET", "/submissions")
    assert len(unfiltered) == 3
    _status, filtered, headers = client.call(
        "GET", "/submissions", query="status=completed"
    )
    assert headers["x-total-count"] == "3"
    expected = [
        record["id"] for record in unfiltered if record["status"] == "completed"
    ]
    assert [record["id"] for record in filtered] == expected
    # paging starts at the newest end: the first page of the filtered
    # collection opens with the newest matching record
    _status, first_page, _headers = client.call(
        "GET", "/submissions", query="status=completed&limit=1"
    )
    assert first_page[0]["id"] == unfiltered[0]["id"]
    # the last page ends with the oldest matching record
    _status, last_page, _headers = client.call(
        "GET", "/submissions", query="status=completed&offset=2&limit=1"
    )
    assert last_page[0]["id"] == unfiltered[-1]["id"]


def test_submission_fields_selection(with_submissions: Any) -> None:
    client, _target, _sqs, _events, _db = with_submissions
    status, page, _headers = client.call(
        "GET", "/submissions", query="fields=id,status,orderId"
    )
    assert status == 200
    # The contract's required identity fields (id, href, @type) always ride
    # along under fields= selection (TEST-CPQ-1).
    assert all(
        set(record) == {"id", "href", "@type", "status", "orderId"} for record in page
    )
    # nested attemptLog selection
    _status, page, _headers = client.call(
        "GET", "/submissions", query="fields=id,attemptLog.outcome"
    )
    assert "attemptLog" in page[0]
    assert "outcome" in page[0]["attemptLog"][0]
    # unknown attribute → 400
    status, _payload, _headers = client.call(
        "GET", "/submissions", query="fields=bogus"
    )
    assert status == 400


def test_submission_fields_selection_keeps_required_identity_fields(
    with_submissions: Any,
) -> None:
    """TEST-CPQ-1: ``Submission.required = [id, href, @type]`` always survives.

    Even a selection naming a single non-identity attribute keeps every
    required field, so a generated API client can always parse the body
    (contract scenario 26; product-catalog ``specifications.py`` precedent).
    """
    client, _target, _sqs, _events, _db = with_submissions
    status, page, _headers = client.call("GET", "/submissions", query="fields=status")
    assert status == 200
    assert page
    for record in page:
        assert {"id", "href", "@type"} <= set(record)
    submission_id = page[0]["id"]
    status, record, _headers = client.call(
        "GET", f"/submissions/{submission_id}", query="fields=channel"
    )
    assert status == 200
    assert {"id", "href", "@type"} <= set(record)


def test_reset_clears_the_history(with_submissions: Any) -> None:
    """Spec: the history is cleared; a subsequent read returns an empty collection."""
    client, _target, _sqs, _events, _db = with_submissions
    status, result, _headers = client.call(
        "POST", "/reset", headers={"Idempotency-Key": "reset-1"}
    )
    assert status == 200
    assert result["submissionsCleared"] == 3
    assert result["configRestored"] is True
    # templates and agreements are get-or-create seeded data: they already
    # exist, so the reset re-run creates none (design §2a — reset deletes
    # SUBMISSION items and restores CONFIG; it never overwrites the seeded
    # templates or agreements).
    assert result["templatesSeeded"] == 0
    assert result["agreementsSeeded"] == 0
    # the collection is now empty
    _status, page, headers = client.call("GET", "/submissions")
    assert page == []
    assert headers["x-total-count"] == "0"
    # the config is restored to the seeded defaults (target unset — fail-safe)
    _status, config, _headers = client.call("GET", "/config")
    assert config["scenario"] == "happy"
    assert config["submissionCounter"] == 0
    assert "targetUrl" not in config
    # the seeded templates, scenarios and agreements survive the reset
    _status, templates, _headers = client.call("GET", "/templates")
    assert len(templates) == len(SEED_TEMPLATES)
    _status, scenarios, _headers = client.call("GET", "/scenarios")
    assert len(scenarios) == 12
    _status, agreement_page, _headers = client.agreement_call("GET", "/agreement")
    assert len(agreement_page) == len(SEED_AGREEMENTS)


def test_seed_is_get_or_create_and_cannot_wipe_config(with_submissions: Any) -> None:
    """T-17: seed re-creates seeded data if absent; it never clears history or config."""
    client, _target, _sqs, _events, _db = with_submissions
    # point the target, then seed — the operator config must survive
    client.call("PUT", "/config", {"targetUrl": PUBLIC_TARGET, "scenario": "slow"})
    status, result, _headers = client.call(
        "POST", "/seed", headers={"Idempotency-Key": "seed-1"}
    )
    assert status == 200
    assert result["configCreated"] is False  # the config already existed
    _status, config, _headers = client.call("GET", "/config")
    assert config["scenario"] == "slow"  # the operator's scenario survived
    assert config["targetUrl"] == PUBLIC_TARGET
    # history survives a seed
    _status, _page, headers = client.call("GET", "/submissions")
    assert headers["x-total-count"] == "3"


def test_reset_and_seed_require_admin(with_submissions: Any) -> None:
    """401/403 on reset/seed (admin-only like every route)."""
    client, _target, _sqs, _events, _db = with_submissions
    # no token → 401
    status, payload, _headers = client.call("POST", "/reset", token=None)
    assert status == 401
    assert payload["code"] == "401"
    status, payload, _headers = client.call("POST", "/seed", token=None)
    assert status == 401
    # non-admin → 403, no state change
    status, payload, _headers = client.call("POST", "/reset", token=PM_TOKEN)
    assert status == 403
    assert payload["reason"] == "Forbidden"
    status, payload, _headers = client.call("POST", "/seed", token=PM_TOKEN)
    assert status == 403
    # the history is untouched
    _status, _page, headers = client.call("GET", "/submissions", token=ADMIN_TOKEN)
    assert headers["x-total-count"] == "3"


def test_paging_bounds_on_submissions(with_submissions: Any) -> None:
    client, _target, _sqs, _events, _db = with_submissions
    status, _payload, _headers = client.call("GET", "/submissions", query="limit=0")
    assert status == 400
    status, _payload, _headers = client.call("GET", "/submissions", query="limit=1001")
    assert status == 400
    status, _payload, _headers = client.call("GET", "/submissions", query="offset=-5")
    assert status == 400
