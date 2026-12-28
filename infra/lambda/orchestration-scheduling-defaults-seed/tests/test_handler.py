"""Unit tests for the platform scheduling-defaults seed-once custom resource
(add-four-date-model task 5.2; ADR-0034, design › Configuration).

Proves, with a fake SSM client (no AWS):
- Create seeds the parameter with the shipped defaults
  ``{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}`` ONLY when absent, as a
  plain String parameter, WITHOUT overwrite (the seed-once guarantee: an
  operator's in-place edit survives every future stack redeploy);
- Create NEVER overwrites an existing value;
- Update is a no-op (no SSM call at all — the template never re-asserts the
  value, so CFN drift correction cannot reset it either);
- Delete removes the parameter (stack lifecycle) and tolerates an already-
  absent parameter;
- ResourceProperties win over the env fallbacks, and the built-in fallback
  parameter name / default value match design › Configuration.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

import galaxy_orchestration_scheduling_defaults_seed.handler as handler_mod
from galaxy_orchestration_scheduling_defaults_seed.handler import lambda_handler

PARAM = "/galaxy/dev/platform/scheduling-defaults"
DEFAULT_DEFAULTS = {"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}


class ParameterNotFound(Exception):
    """The SSM ClientError shape the handler branches on."""


class FakeSSM:
    """Minimal ssm surface: one parameter, existence toggled by the tests."""

    def __init__(self, exists: bool) -> None:
        self.exists = exists
        self.value: str | None = None
        self.calls: list[tuple[str, Any]] = []
        self.exceptions = SimpleNamespace(ParameterNotFound=ParameterNotFound)

    def get_parameter(self, Name: str) -> dict[str, Any]:
        self.calls.append(("get", Name))
        if not self.exists:
            raise ParameterNotFound()
        return {"Parameter": {"Name": Name, "Value": self.value or ""}}

    def put_parameter(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put", kwargs))
        self.exists = True
        self.value = kwargs.get("Value")
        return {"Version": 1}

    def delete_parameter(self, Name: str) -> dict[str, Any]:
        self.calls.append(("delete", Name))
        if not self.exists:
            raise ParameterNotFound()
        self.exists = False
        self.value = None
        return {}


@pytest.fixture
def fake_ssm(monkeypatch: pytest.MonkeyPatch) -> FakeSSM:
    """A fresh FakeSSM (absent by default) injected in place of boto3."""
    client = FakeSSM(exists=False)
    monkeypatch.setattr(handler_mod, "_get_ssm", lambda: client)
    return client


def create_event() -> dict[str, Any]:
    return {
        "RequestType": "Create",
        "ResourceProperties": {
            "ParameterName": PARAM,
            "DefaultValue": json.dumps(DEFAULT_DEFAULTS),
        },
    }


def test_create_seeds_the_shipped_defaults_when_absent(fake_ssm: FakeSSM) -> None:
    result = lambda_handler(create_event(), None)
    puts = [c for c in fake_ssm.calls if c[0] == "put"]
    assert len(puts) == 1
    kwargs = puts[0][1]
    assert kwargs["Name"] == PARAM
    assert kwargs["Type"] == "String"
    assert kwargs["Tier"] == "Standard"
    assert json.loads(kwargs["Value"]) == DEFAULT_DEFAULTS
    assert "scheduling-defaults" in kwargs["Description"]
    # The seed-once guarantee: put_parameter is NEVER called with overwrite.
    assert "Overwrite" not in kwargs
    assert result["Data"]["outcome"] == "seeded"


def test_create_never_overwrites_an_existing_value(fake_ssm: FakeSSM) -> None:
    # An operator's in-place edit (the parameter exists with a DIFFERENT value:
    # lead time 21 days, at-risk window 10 days — the runbook example).
    fake_ssm.exists = True
    fake_ssm.value = '{"defaultLeadTimeDays": 21, "atRiskWindowDays": 10}'
    result = lambda_handler(create_event(), None)
    assert not [c for c in fake_ssm.calls if c[0] == "put"]
    assert fake_ssm.value == '{"defaultLeadTimeDays": 21, "atRiskWindowDays": 10}'
    assert result["Data"]["outcome"] == "skipped-exists"


def test_update_is_a_no_op(fake_ssm: FakeSSM) -> None:
    result = lambda_handler({"RequestType": "Update", "ResourceProperties": {}}, None)
    assert fake_ssm.calls == []
    assert "Data" not in result


def test_delete_removes_the_parameter(fake_ssm: FakeSSM) -> None:
    fake_ssm.exists = True
    lambda_handler({"RequestType": "Delete", "PhysicalResourceId": "x"}, None)
    assert ("delete", PARAM) in fake_ssm.calls


def test_delete_tolerates_an_already_absent_parameter(fake_ssm: FakeSSM) -> None:
    # No exception escapes (the stack destroy must not fail on a gone param).
    lambda_handler({"RequestType": "Delete", "ResourceProperties": {}}, None)
    assert ("delete", PARAM) in fake_ssm.calls


def test_resource_properties_win_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeSSM(exists=False)
    monkeypatch.setattr(handler_mod, "_get_ssm", lambda: client)
    monkeypatch.setenv("SCHEDULING_DEFAULTS_PARAMETER", "/wrong/name")
    monkeypatch.setenv("SCHEDULING_DEFAULTS_DEFAULT", '{"defaultLeadTimeDays": 99}')
    lambda_handler(create_event(), None)
    kwargs = next(c[1] for c in client.calls if c[0] == "put")
    assert kwargs["Name"] == PARAM
    assert json.loads(kwargs["Value"]) == DEFAULT_DEFAULTS


def test_env_fallbacks_are_used_when_properties_omitted(
    fake_ssm: FakeSSM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEDULING_DEFAULTS_PARAMETER", PARAM)
    monkeypatch.setenv("SCHEDULING_DEFAULTS_DEFAULT", json.dumps(DEFAULT_DEFAULTS))
    lambda_handler({"RequestType": "Create", "ResourceProperties": {}}, None)
    assert fake_ssm.exists


def test_builtin_fallback_matches_the_design_parameter_and_defaults(
    fake_ssm: FakeSSM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SCHEDULING_DEFAULTS_PARAMETER", raising=False)
    monkeypatch.delenv("SCHEDULING_DEFAULTS_DEFAULT", raising=False)
    lambda_handler({"RequestType": "Create", "ResourceProperties": {}}, None)
    kwargs = next(c[1] for c in fake_ssm.calls if c[0] == "put")
    assert kwargs["Name"] == PARAM
    assert json.loads(kwargs["Value"]) == DEFAULT_DEFAULTS
