"""Unit tests for the secret-scan build gate (tests/security/secret_scan_gate.py).

Pins the accepted-risk allowlist semantics decided on board m-0984 (decision
2026-12-11, design › Test design hooks › "Accepted-risk allowlist"):

* a hit is downgraded to an accepted-risk record ONLY on an exact match of BOTH
  the label AND the field path ``metadata.scope.attributes.public_key``;
* the publicKey value is still scanned everywhere — any other occurrence fails;
* a mask-pattern (``pk-lf-…``) match at the allowlisted path is accepted only
  when the matched text EQUALS the known publicKey;
* the secret key and the fixture AWS keys have no accepted path;
* anything unrecognised fails (fail-closed);
* accepted-risk records do not fail the gate (exit 0) and carry the
  justification for the go-live checklist.

Run: ``uv run --package galaxy-agent-tracing pytest tests/security/test_secret_scan_gate.py -q``
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Self

import pytest
import secret_scan_gate as gate

# Fake (non-real) key shapes for the scan tests — never real credentials.
PK = "pk-lf-aaaaaaaaaaaaaaaa"
SK = "sk-lf-bbbbbbbbbbbbbbbb"
OTHER_PK = "pk-lf-cccccccccccccccc"

SECRETS: list[tuple[str, str]] = [
    ("langfuse-public-key", PK),
    ("langfuse-secret-key", SK),
    *[(f"fixture-aws-key[{i}]", v) for i, v in enumerate(gate.FIXTURE_AWS_KEYS)],
]

ALLOWLISTED_PATH = "metadata.scope.attributes.public_key"


def _obs(metadata: dict) -> dict:
    return {"id": "obs-1", "metadata": metadata}


def _scope_obs(value: str) -> dict:
    return _obs({"scope": {"attributes": {"public_key": value}}})


# ---------------------------------------------------------------------------
# Accepted-risk allowlist: the one accepted path
# ---------------------------------------------------------------------------


def test_gate__public_key_at_allowlisted_path__accepted_not_a_failure() -> None:
    # The m-0984 shape: the SDK-v5 instrumentation-scope attribute. Both the
    # known-secret hit and the pattern-1 match are accepted records, not hits.
    result = gate.scan_observations([_scope_obs(PK)], SECRETS)
    assert result.clean
    assert result.hits == []
    labels = {(a.check, a.label) for a in result.accepted_risks}
    assert labels == {
        ("known-secret", "langfuse-public-key"),
        ("mask-pattern", "mask-pattern:langfuse-public-key"),
    }
    for a in result.accepted_risks:
        assert a.field_path == ALLOWLISTED_PATH
        assert "m-0984" in a.justification
        assert PK not in a.snippet  # snippets never echo the value


def test_gate__secret_key_at_allowlisted_path__fails_no_accepted_path() -> None:
    # The secret key has NO accepted path — even at the allowlisted path.
    result = gate.scan_observations([_scope_obs(SK)], SECRETS)
    assert not result.clean
    assert ("known-secret", "langfuse-secret-key") in {
        (h.check, h.label) for h in result.hits
    }
    assert result.accepted_risks == []


def test_gate__fixture_aws_key_anywhere__fails() -> None:
    aws_key = gate.FIXTURE_AWS_KEYS[0]
    result = gate.scan_observations([_obs({"note": f"using {aws_key} here"})], SECRETS)
    assert not result.clean
    assert result.hits[0].label.startswith("fixture-aws-key")
    assert result.accepted_risks == []


# ---------------------------------------------------------------------------
# Defence in depth: the public key is accepted ONLY at the allowlisted path
# ---------------------------------------------------------------------------


def test_gate__public_key_in_user_data__fails() -> None:
    # A pasted key pair in a prompt / tool input is maskable and stays covered.
    result = gate.scan_observations(
        [_obs({"input": f"please call with {PK} and {SK}"})], SECRETS
    )
    assert not result.clean
    assert {
        ("known-secret", "langfuse-public-key"),
        ("known-secret", "langfuse-secret-key"),
    } <= {(h.check, h.label) for h in result.hits}
    assert result.accepted_risks == []


def test_gate__public_key_at_a_different_metadata_path__fails() -> None:
    # The allowlist is location-scoped: an exact field path, not a subtree.
    result = gate.scan_observations(
        [_obs({"scope": {"attributes": {"other": PK}}})], SECRETS
    )
    assert not result.clean
    assert result.hits[0].label == "langfuse-public-key"
    assert result.accepted_risks == []


def test_gate__public_key_at_descendant_of_allowlisted_path__fails() -> None:
    # RC-LF-GA-1 (board m-1021): pins the field-path comparison to EXACT match.
    # This path shares the allowlisted prefix but is not equal to it, so it is
    # rejected by exact matching yet ACCEPTED by a prefix (startswith)
    # regression — the discriminating case that kills that mutation. The sibling
    # case above cannot distinguish the two.
    result = gate.scan_observations(
        [_obs({"scope": {"attributes": {"public_key": {"nested": PK}}}})], SECRETS
    )
    assert not result.clean
    assert {
        ("known-secret", "langfuse-public-key"),
        ("mask-pattern", "mask-pattern:langfuse-public-key"),
    } <= {(h.check, h.label) for h in result.hits}
    assert all(
        h.field_path == "metadata.scope.attributes.public_key.nested"
        for h in result.hits
    )
    assert result.accepted_risks == []


def test_gate__different_pk_value_at_allowlisted_path__fails() -> None:
    # Pattern-1 acceptance requires the matched text to EQUAL the known
    # publicKey; a different pk-lf- value at that path is not accepted.
    result = gate.scan_observations([_scope_obs(OTHER_PK)], SECRETS)
    assert not result.clean
    assert [h.label for h in result.hits] == ["mask-pattern:langfuse-public-key"]
    assert result.accepted_risks == []


def test_gate__other_mask_rule_at_allowlisted_path__fails_fail_closed() -> None:
    # Fail-closed: only the two allowlisted labels are accepted at the path;
    # a different rule's match there is unrecognised and stays a failure.
    result = gate.scan_observations(
        [_obs({"scope": {"attributes": {"public_key": "Bearer abcdefghijklmnop"}}})],
        SECRETS,
    )
    assert not result.clean
    assert [h.label for h in result.hits] == ["mask-pattern:bearer-token"]
    assert result.accepted_risks == []


def test_match_allowlist__unrecognised_label__none() -> None:
    # Direct fail-closed check on the matcher.
    assert (
        gate._match_allowlist("langfuse-secret-key", ALLOWLISTED_PATH, SECRETS) is None
    )
    assert (
        gate._match_allowlist("mask-pattern:bearer-token", ALLOWLISTED_PATH, SECRETS)
        is None
    )
    assert (
        gate._match_allowlist("langfuse-public-key", "metadata.input", SECRETS) is None
    )


# ---------------------------------------------------------------------------
# Unchanged behaviour: placeholders and clean payloads
# ---------------------------------------------------------------------------


def test_gate__placeholder_not_reported_as_gap() -> None:
    result = gate.scan_observations(
        [_obs({"output": "used [secret:LANGFUSE_SECRET_KEY] to call"})], SECRETS
    )
    assert result.clean
    assert result.hits == []
    assert result.accepted_risks == []


def test_gate__clean_payload__no_hits_no_records() -> None:
    result = gate.scan_observations(
        [_obs({"scope": {"attributes": {"public_key": "not-a-key"}}})], SECRETS
    )
    assert result.clean
    assert result.hits == []
    assert result.accepted_risks == []


# ---------------------------------------------------------------------------
# CLI end-to-end: exit codes and the acceptedRisk record shape
# ---------------------------------------------------------------------------


def test_cli__accepted_risk_only__exit_0_with_record(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_file = tmp_path / "secret.json"
    secret_file.write_text(
        json.dumps(
            {"publicKey": PK, "secretKey": SK, "baseUrl": "https://example.invalid"}
        )
    )
    trace_file = tmp_path / "obs.json"
    trace_file.write_text(json.dumps({"data": [_scope_obs(PK)]}))
    code = gate.main(
        [
            "--secret-file",
            str(secret_file),
            "--trace-file",
            str(trace_file),
            "--json",
        ]
    )
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert code == 0
    assert payload["clean"] is True
    assert payload["hits"] == []
    assert len(payload["acceptedRisk"]) == 2
    for record in payload["acceptedRisk"]:
        assert record["field"] == ALLOWLISTED_PATH
        assert "m-0984" in record["justification"]
        assert PK not in record["snippet"]


def test_cli__unaccepted_hit__exit_1(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_file = tmp_path / "secret.json"
    secret_file.write_text(
        json.dumps(
            {"publicKey": PK, "secretKey": SK, "baseUrl": "https://example.invalid"}
        )
    )
    trace_file = tmp_path / "obs.json"
    trace_file.write_text(json.dumps({"data": [_obs({"input": f"key {SK}"})]}))
    code = gate.main(
        [
            "--secret-file",
            str(secret_file),
            "--trace-file",
            str(trace_file),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["clean"] is False
    assert ("known-secret", "langfuse-secret-key") in {
        (h["check"], h["label"]) for h in payload["hits"]
    }


# ---------------------------------------------------------------------------
# Text that masking already redacted, and the platform's request limit
# ---------------------------------------------------------------------------


def test_gate__redacted_value__not_reported_again() -> None:
    result = gate.scan_observations(
        [_obs({"output": 'api_token = [REDACTED] "password": "[REDACTED]"'})], SECRETS
    )
    assert result.hits == []


@pytest.mark.parametrize(
    "text",
    [
        "token=[REDACTED] client_secret=hunter2hunter2",
        "token=[REDACTED]hunter2",
        "token=hunter2hunter2 password=[REDACTED]",
    ],
)
def test_gate__unredacted_value_beside_a_redacted_one__fails(text: str) -> None:
    result = gate.scan_observations([_obs({"output": text})], SECRETS)
    assert [h.label for h in result.hits] == ["mask-pattern:keyword-secret-value"]


class _Response:
    def __init__(self, body: dict) -> None:
        self._body = json.dumps(body).encode()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _limited(refusals: int, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Refuse the first requests with 429; returns the recorded waits."""
    waits: list[float] = []
    calls = iter(range(100))

    def urlopen(req: urllib.request.Request, timeout: int) -> _Response:
        if next(calls) < refusals:
            headers = Message()
            headers["Retry-After"] = "7"
            raise urllib.error.HTTPError(req.full_url, 429, "limit", headers, None)
        return _Response({"data": [{"id": "obs-1"}], "meta": {}})

    monkeypatch.setattr(gate.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(gate.time, "sleep", waits.append)
    return waits


_LIVE_SECRET = {"publicKey": PK, "secretKey": SK, "baseUrl": "https://example.invalid"}


def test_fetch__request_limit__waits_as_told_and_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _limited(2, monkeypatch)
    assert gate.fetch_observations(_LIVE_SECRET, []) == [{"id": "obs-1"}]
    assert waits == [7, 7]


def test_fetch__request_limit_persists__still_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _limited(99, monkeypatch)
    with pytest.raises(urllib.error.HTTPError):
        gate.fetch_observations(_LIVE_SECRET, [])
