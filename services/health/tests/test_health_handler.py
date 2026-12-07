"""Unit tests for the health handler (contract: contracts/openapi/health.yaml)."""

import json
from typing import Any

import pytest

from galaxy_health.handler import handler


def _invoke(monkeypatch: pytest.MonkeyPatch, **env: str) -> dict[str, Any]:
    """Invoke the handler with a controlled environment.

    Any env var not passed is removed from the environment for the test.
    """
    monkeypatch.delenv("BUILD_VERSION", raising=False)
    monkeypatch.delenv("HEALTH_FORCE_FAIL", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    result: dict[str, Any] = handler({}, None)
    return result


def test_success_returns_200_with_status_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _invoke(monkeypatch, BUILD_VERSION="a1b2c3d")

    assert result["statusCode"] == 200
    assert result["headers"] == {"content-type": "application/json"}
    body = json.loads(result["body"])
    assert body == {"status": "ok", "version": "a1b2c3d"}
    assert body["status"] == "ok"
    assert body["version"] != ""


def test_forced_failure_returns_500_tmf_error(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(monkeypatch, BUILD_VERSION="a1b2c3d", HEALTH_FORCE_FAIL="true")

    assert result["statusCode"] == 500
    assert result["headers"] == {"content-type": "application/json"}
    body = json.loads(result["body"])
    assert body["code"] != ""
    assert body["reason"] != ""
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["status"] == "500"
    assert "HEALTH_FORCE_FAIL" in body["message"]


def test_missing_build_version_returns_500(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(monkeypatch)  # no BUILD_VERSION set

    assert result["statusCode"] == 500
    body = json.loads(result["body"])
    assert body["code"] != ""
    assert body["reason"] != ""
    assert "BUILD_VERSION" in body["message"]


def test_empty_build_version_returns_500(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(monkeypatch, BUILD_VERSION="")

    assert result["statusCode"] == 500
    body = json.loads(result["body"])
    assert "BUILD_VERSION" in body["message"]


def test_force_fail_not_case_sensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(monkeypatch, BUILD_VERSION="a1b2c3d", HEALTH_FORCE_FAIL="TRUE")

    assert result["statusCode"] == 500


def test_force_fail_other_value_still_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _invoke(monkeypatch, BUILD_VERSION="a1b2c3d", HEALTH_FORCE_FAIL="false")

    assert result["statusCode"] == 200
    body = json.loads(result["body"])
    assert body["status"] == "ok"
