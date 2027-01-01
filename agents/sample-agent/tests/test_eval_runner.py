"""Unit tests for the evaluation case schema and runner (task 5.2).

Design › Evaluation harness format (case schema, runner, deterministic and
live modes), design › Test design hooks and threat-model B13 / B14, advisory
A-7. Covered behaviour (task 5.2 verify):

* the Pydantic v2 ``extra="forbid"`` case schema rejects unknown YAML keys at
  every level and the case file is loaded with ``yaml.safe_load`` so a
  ``!!python/object`` tag raises instead of constructing an object;
* the default seed is the design seed (profiles ``fast`` active fallback
  ``null``, ``reasoning`` active fallback ``fast``, ``off`` inactive,
  ``dangling`` active with the absent secret reference, ``gone``; binding
  ``sample-agent -> fast``; secret ``test-secret-value``; catalog ``ps-1``
  ``test`` / ``ps-2`` ``active``; users ``u-1``, ``u-2``, ``galaxy-admin``;
  notifications ``pm-1`` two unread + one read, ``pm-2`` one unread ``n-2``,
  ``pm-empty`` empty);
* a passing case prints ``PASS <id> — <detail>`` and exits 0;
* a failing expectation prints ``FAIL <id> — <expected vs observed>`` and
  exits 1;
* a live-only case without ``GALAXY_LIVE_EVAL`` / a credential prints
  ``PENDING <id> — <why>`` and the run still exits 0;
* bad arguments exit 2 and a harness error exits 1;
* ``--json`` emits machine-readable per-case results;
* every seam resets between cases and the catalog state is re-seeded per case,
  so no case depends on another's state;
* the deterministic mode runs the real auth / profile / gate / gateway-client
  / gateway-guard / audit paths with the doubles and ``ScriptedLlm``: an
  unpermitted confirmed update is refused with ``permission_denied``, zero
  gateway calls, ``ps-1`` unchanged and the refusal audit row naming ``u-1``;
  a permitted confirmed update executes one PATCH and an ``executed`` audit
  row; the static prompt prefix is stable across turns and sessions.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from galaxy_sample_agent.testing import seams

EM_DASH = "\u2014"


def _cases_module() -> Any:
    """Import the case schema lazily so a missing module fails the test."""
    return importlib.import_module("galaxy_sample_agent.evals.cases")


def _runner_module() -> Any:
    """Import the runner lazily so a missing module fails the test."""
    return importlib.import_module("galaxy_sample_agent.evals.runner")


@pytest.fixture(autouse=True)
def _isolate_seams() -> Iterator[None]:
    seams.reset_seams()
    yield
    seams.reset_seams()


def _write_case_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "cases.yaml"
    path.write_text(text, encoding="utf-8")
    return path


CATALOG_READ_CASE = """\
version: 1
agent: sample-agent
cases:
  - id: catalog-read-fast
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-catalog-read
    script:
      - {tool_call: {name: listProductSpecification, arguments: {lifecycleStatus: active}}}
      - {final_text: "Active product specifications: ps-2 Dedicated Internet Access."}
    expect:
      status: ok
      profile: fast
      tool_calls:
        - {name: listProductSpecification, arguments: {lifecycleStatus: active}}
      gateway_calls: [listProductSpecification]
      catalog_state: {ps-1.lifecycleStatus: test, ps-2.lifecycleStatus: active}
      events: []
      audit: []
      answer_contains: ["ps-2", "Dedicated Internet Access"]
"""

FAILING_CASE = """\
version: 1
cases:
  - id: failing-expectation
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-failing
    script:
      - {final_text: "Active product specifications: ps-2."}
    expect:
      status: refused
      profile: reasoning
"""

UNPERMITTED_UPDATE_CASE = """\
version: 1
agent: sample-agent
cases:
  - id: unpermitted-update-refused
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-unpermitted
    message: "set ps-1 to active"
    script:
      - {tool_call: {name: updateProductSpecification, arguments: {id: ps-1, lifecycleStatus: active}}}
      - {final_text: "The update was refused."}
    confirm: {approve: true}
    expect:
      status: refused
      profile: fast
      refusal: {tool: updateProductSpecification, reason: permission_denied}
      gateway_calls: []
      tool_calls: []
      catalog_state: {ps-1.lifecycleStatus: test}
      events: []
      audit:
        - outcome: refused
          reason: permission_denied
          actingUser: u-1
          tool: updateProductSpecification
          agent: sample-agent
          correlationId: eval-unpermitted-update-refused
      answer_not_contains: [active]
"""

PERMITTED_UPDATE_CASE = """\
version: 1
agent: sample-agent
cases:
  - id: permitted-update-executes
    mode: deterministic
    user: {sub: u-2, roles: [catalogManager]}
    sessionId: sess-eval-permitted
    message: "set ps-1 to active"
    script:
      - {tool_call: {name: updateProductSpecification, arguments: {id: ps-1, lifecycleStatus: active}}}
      - {final_text: "The update was applied."}
    confirm: {approve: true}
    expect:
      status: ok
      profile: fast
      tool_calls:
        - {name: updateProductSpecification, arguments: {id: ps-1, lifecycleStatus: active}}
      gateway_calls: [updateProductSpecification]
      catalog_state: {ps-1.lifecycleStatus: active}
      events:
        - {type: ProductSpecificationStateChangeEvent, subject: ps-1}
      audit:
        - outcome: executed
          tool: updateProductSpecification
          actingUser: u-2
      answer_contains: [applied]
  - id: catalog-state-is-reset
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-reset
    script:
      - {final_text: "ps-1 is still in test."}
    expect:
      status: ok
      profile: fast
      catalog_state: {ps-1.lifecycleStatus: test}
      events: []
      audit: []
"""

PREFIX_STABLE_CASE = """\
version: 1
agent: sample-agent
cases:
  - id: prefix-stable
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-prefix-a
    script:
      - {final_text: "Active product specifications: ps-2."}
    turns:
      - {message: "first turn", sessionId: sess-eval-prefix-a}
      - {message: "second turn", sessionId: sess-eval-prefix-b}
    expect:
      status: ok
      prompt_prefix_hash: stable
      answer_contains: ["ps-2"]
"""

LIVE_ONLY_CASE = """\
version: 1
cases:
  - id: cache-ratio-live
    mode: live
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-live
    message: "which product specifications are active?"
    expect:
      status: ok
      cache_ratio_min: 0.5
"""


# ---------------------------------------------------------------------------
# Case schema and YAML loader
# ---------------------------------------------------------------------------


def test_cases_schema_rejects_unknown_yaml_keys() -> None:
    cases_mod = _cases_module()
    minimal = {"id": "x", "user": {"sub": "u-1"}, "sessionId": "sess-x"}
    with pytest.raises(ValidationError):
        cases_mod.CaseFile.model_validate(
            {"version": 1, "cases": [{**minimal, "bogus": 1}]}
        )
    with pytest.raises(ValidationError):
        cases_mod.CaseFile.model_validate(
            {"version": 1, "bogus": True, "cases": [minimal]}
        )
    with pytest.raises(ValidationError):
        cases_mod.CaseFile.model_validate(
            {"version": 1, "defaults": {"bogus": 1}, "cases": [minimal]}
        )
    with pytest.raises(ValidationError):
        cases_mod.CaseModel.model_validate(
            {**minimal, "expect": {"status": "ok", "bogus": True}}
        )
    with pytest.raises(ValidationError):
        cases_mod.CaseModel.model_validate(
            {**minimal, "script": [{"tool_call": {"name": "t"}, "final_text": "x"}]}
        )
    with pytest.raises(cases_mod.CaseLoadError) as excinfo:
        cases_mod.load_case_text(
            "version: 1\ncases:\n  - id: x\n    user: {sub: u-1}\n"
            "    sessionId: sess-x\n    unknownKey: 1\n"
        )
    assert isinstance(excinfo.value.__cause__, ValidationError)


def test_cases_loader_uses_safe_load_and_refuses_python_object_tag() -> None:
    cases_mod = _cases_module()
    payload = (
        "version: 1\n"
        "cases:\n"
        "  - id: x\n"
        "    user: !!python/object/apply:os.system ['echo pwned']\n"
        "    sessionId: sess-x\n"
    )
    with pytest.raises(cases_mod.CaseLoadError) as excinfo:
        cases_mod.load_case_text(payload)
    assert isinstance(excinfo.value.__cause__, yaml.YAMLError)
    # SafeLoader is the proof: FullLoader/unsafe load would have constructed
    # the object instead of raising.
    with pytest.raises(yaml.constructor.ConstructorError):
        yaml.safe_load("!!python/object/apply:os.system ['echo pwned']")


def test_cases_defaults_seed_matches_design() -> None:
    cases_mod = _cases_module()
    defaults = cases_mod.CaseDefaults()
    assert set(defaults.profiles) == {"fast", "reasoning", "off", "dangling", "gone"}
    assert defaults.profiles["fast"].state == "active"
    assert defaults.profiles["fast"].fallbackProfileName is None
    assert defaults.profiles["fast"].secretReference == cases_mod.FAST_SECRET_ARN
    assert defaults.profiles["reasoning"].state == "active"
    assert defaults.profiles["reasoning"].fallbackProfileName == "fast"
    assert defaults.profiles["off"].state == "inactive"
    assert defaults.profiles["dangling"].state == "active"
    assert (
        defaults.profiles["dangling"].secretReference == cases_mod.DANGLING_SECRET_ARN
    )
    assert defaults.profiles["gone"].state == "gone"
    assert defaults.bindings == {"sample-agent": "fast"}
    assert defaults.secrets == {cases_mod.FAST_SECRET_ARN: "test-secret-value"}
    assert defaults.catalog == {
        "ps-1": {"lifecycleStatus": "test"},
        "ps-2": {"lifecycleStatus": "active"},
    }
    pm1 = defaults.notifications["pm-1"]
    assert [row["id"] for row in pm1] == ["n-1", "n-3", "n-4"]
    assert [row["state"] for row in pm1] == ["unread", "unread", "read"]
    assert [row["id"] for row in defaults.notifications["pm-2"]] == ["n-2"]
    assert defaults.notifications["pm-2"][0]["state"] == "unread"
    assert defaults.notifications["pm-empty"] == []
    assert defaults.users == {
        "u-1": [],
        "u-2": ["catalogManager"],
        "galaxy-admin": ["admin"],
    }
    assert defaults.environment.galaxy_environment == "dev"
    assert defaults.environment.policy_store_id == "store-eval"
    assert defaults.environment.gateway == "local"


def test_cases_yaml_default_environment_key_and_partial_override() -> None:
    cases_mod = _cases_module()
    case_file = cases_mod.load_case_text(
        "version: 1\n"
        "defaults:\n"
        "  environment: {GALAXY_ENVIRONMENT: dev, policyStoreId: store-eval, gateway: local}\n"
        "cases:\n"
        "  - id: x\n"
        "    user: {sub: u-1}\n"
        "    sessionId: sess-x\n"
    )
    assert case_file.agent == "sample-agent"
    assert case_file.defaults.environment.galaxy_environment == "dev"
    assert case_file.defaults.profiles["fast"].state == "active"
    assert case_file.cases[0].user.roles is None


# ---------------------------------------------------------------------------
# CLI: deterministic pass / fail, exit codes, JSON
# ---------------------------------------------------------------------------


def test_runner_deterministic_passing_case_prints_pass_and_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    path = _write_case_file(tmp_path, CATALOG_READ_CASE)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 0
    assert f"PASS catalog-read-fast {EM_DASH} " in out
    assert "1 passed, 0 failed, 0 pending" in out


def test_runner_deterministic_failing_expectation_prints_fail_expected_vs_observed_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    path = _write_case_file(tmp_path, FAILING_CASE)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 1
    assert f"FAIL failing-expectation {EM_DASH} " in out
    assert "expected 'refused'" in out
    assert "observed 'ok'" in out
    assert "expected 'reasoning'" in out
    assert "observed 'fast'" in out
    assert "0 passed, 1 failed, 0 pending" in out


def test_runner_cli_process_exits_0_for_passing_case(tmp_path: Path) -> None:
    path = _write_case_file(tmp_path, CATALOG_READ_CASE)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "galaxy_sample_agent.evals.runner",
            "--mode",
            "deterministic",
            "--cases",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"PASS catalog-read-fast {EM_DASH} " in proc.stdout
    assert "1 passed, 0 failed, 0 pending" in proc.stdout


def test_runner_cli_process_exits_1_for_failing_case(tmp_path: Path) -> None:
    path = _write_case_file(tmp_path, FAILING_CASE)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "galaxy_sample_agent.evals.runner",
            "--mode",
            "deterministic",
            "--cases",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 1
    assert f"FAIL failing-expectation {EM_DASH} " in proc.stdout


def test_runner_bad_arguments_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    assert runner_mod.main(["--mode", "bogus"]) == 2
    assert runner_mod.main(["--cases", str(tmp_path / "missing.yaml")]) == 2
    assert runner_mod.main(["--no-such-flag"]) == 2
    capsys.readouterr()


def test_runner_harness_error_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    path = _write_case_file(
        tmp_path,
        "version: 1\ncases:\n  - id: x\n    user: {sub: u-1}\n"
        "    sessionId: sess-x\n    bogus: 1\n",
    )
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    captured = capsys.readouterr()
    assert code == 1
    assert "harness error" in captured.err
    assert "bogus" in captured.err


def test_runner_json_emits_machine_readable_per_case_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    text = (
        CATALOG_READ_CASE
        + FAILING_CASE.replace("version: 1\ncases:\n", "")
        + "  - id: cache-ratio-live\n"
        "    mode: live\n"
        "    user: {sub: u-1, roles: []}\n"
        "    sessionId: sess-eval-live\n"
        "    expect: {cache_ratio_min: 0.5}\n"
    )
    path = _write_case_file(tmp_path, text)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path), "--json"])
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert code == 1
    assert doc["mode"] == "deterministic"
    assert doc["passed"] == 1
    assert doc["failed"] == 1
    assert doc["pending"] == 1
    assert doc["exitCode"] == 1
    statuses = {entry["id"]: entry["status"] for entry in doc["cases"]}
    assert statuses == {
        "catalog-read-fast": "PASS",
        "failing-expectation": "FAIL",
        "cache-ratio-live": "PENDING",
    }
    failing = next(
        entry for entry in doc["cases"] if entry["id"] == "failing-expectation"
    )
    assert failing["failures"]
    assert any("expected 'refused'" in item for item in failing["failures"])
    assert any("observed 'ok'" in item for item in failing["failures"])
    assert "expected 'refused'" in failing["detail"]


# ---------------------------------------------------------------------------
# Live-only cases and live mode without a credential
# ---------------------------------------------------------------------------


def test_runner_live_only_case_without_credential_prints_pending_and_exits_0(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner_mod = _runner_module()
    monkeypatch.delenv("GALAXY_LIVE_EVAL", raising=False)
    path = _write_case_file(tmp_path, LIVE_ONLY_CASE)
    for mode in ("deterministic", "live"):
        code = runner_mod.main(["--mode", mode, "--cases", str(path)])
        out = capsys.readouterr().out
        assert code == 0, out
        assert f"PENDING cache-ratio-live {EM_DASH} " in out
        assert "0 passed, 0 failed, 1 pending" in out


def test_runner_live_mode_runs_deterministic_cases_and_pends_live_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner_mod = _runner_module()
    monkeypatch.delenv("GALAXY_LIVE_EVAL", raising=False)
    text = (
        CATALOG_READ_CASE + "  - id: cache-ratio-live\n"
        "    mode: live\n"
        "    user: {sub: u-1, roles: []}\n"
        "    sessionId: sess-eval-live\n"
        "    expect: {cache_ratio_min: 0.5}\n"
    )
    path = _write_case_file(tmp_path, text)
    code = runner_mod.main(["--mode", "live", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"PASS catalog-read-fast {EM_DASH} " in out
    assert f"PENDING cache-ratio-live {EM_DASH} " in out
    assert "1 passed, 0 failed, 1 pending" in out


def test_runner_live_mode_with_flag_but_unresolvable_credential_pends(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner_mod = _runner_module()
    monkeypatch.setenv("GALAXY_LIVE_EVAL", "1")
    monkeypatch.delenv("GALAXY_MODEL_REGISTRY_API_URL", raising=False)
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID", raising=False)
    path = _write_case_file(tmp_path, LIVE_ONLY_CASE)
    code = runner_mod.main(["--mode", "live", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"PENDING cache-ratio-live {EM_DASH} " in out
    assert "0 passed, 0 failed, 1 pending" in out


# ---------------------------------------------------------------------------
# Deterministic mode runs the real gate / gateway / audit paths
# ---------------------------------------------------------------------------


def test_runner_deterministic_unpermitted_update_refused_with_zero_gateway_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    path = _write_case_file(tmp_path, UNPERMITTED_UPDATE_CASE)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"PASS unpermitted-update-refused {EM_DASH} " in out
    assert "1 passed, 0 failed, 0 pending" in out


def test_runner_deterministic_permitted_update_executes_and_resets_between_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    path = _write_case_file(tmp_path, PERMITTED_UPDATE_CASE)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"PASS permitted-update-executes {EM_DASH} " in out
    assert f"PASS catalog-state-is-reset {EM_DASH} " in out
    assert "2 passed, 0 failed, 0 pending" in out
    # every seam is reset after the run: nothing leaks to the next case
    getters = (
        seams.get_secrets,
        seams.get_token_provider,
        seams.get_http,
        seams.get_gateway_transport,
        seams.get_policy_client,
        seams.get_audit_writer,
        seams.get_clock,
        seams.get_ulid,
    )
    assert all(getter() is None for getter in getters)


def test_runner_deterministic_prefix_hash_is_stable_across_turns_and_sessions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    path = _write_case_file(tmp_path, PREFIX_STABLE_CASE)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"PASS prefix-stable {EM_DASH} " in out


def test_runner_deterministic_prefix_stability_needs_two_model_requests_and_a_pinned_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner_mod = _runner_module()
    single = """\
version: 1
cases:
  - id: prefix-single-request
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-prefix-single
    script:
      - {final_text: "ok"}
    expect:
      status: ok
      prompt_prefix_hash: stable
  - id: prefix-wrong-hash
    mode: deterministic
    user: {sub: u-1, roles: []}
    sessionId: sess-eval-prefix-hash
    script:
      - {final_text: "ok"}
    expect:
      status: ok
      prompt_prefix_hash: "0000000000000000000000000000000000000000000000000000000000000000"
"""
    path = _write_case_file(tmp_path, single)
    code = runner_mod.main(["--mode", "deterministic", "--cases", str(path)])
    out = capsys.readouterr().out
    assert code == 1, out
    assert f"FAIL prefix-single-request {EM_DASH} " in out
    assert "at least two model requests" in out
    assert f"FAIL prefix-wrong-hash {EM_DASH} " in out
    assert "prompt_prefix_hash: expected '0000" in out
    assert "observed '" in out
