"""Unit tests for the Cognito client seam (test-cld-1).

``username_for_sub`` is the sub → username resolution every admin call
depends on: Cognito's admin APIs (AdminDisableUser, AdminAddUserToGroup,
AdminRemoveUserFromGroup) take the **username**, while the ``user``/
``userRole`` resources are addressed by the Cognito ``sub``. The boto3
implementation is exercised against a stub client (no AWS): the ListUsers
request shape (server-side ``sub`` filter, ``AttributesToGet``) and the
match/no-match outcomes.
"""

from __future__ import annotations

from typing import Any

from identity_access.cognito import Boto3CognitoClient


class _StubCognitoBoto:
    """Records the ListUsers call and returns a scripted response."""

    def __init__(self, users: list[dict[str, Any]]) -> None:
        self._users = users
        self.calls: list[dict[str, Any]] = []

    def list_users(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"Users": self._users}


def _client(users: list[dict[str, Any]]) -> tuple[Boto3CognitoClient, _StubCognitoBoto]:
    client = Boto3CognitoClient(pool_id="us-east-2_TEST")
    stub = _StubCognitoBoto(users)
    client._client = stub  # test seam: replace the lazy boto3 client
    return client, stub


def _user(username: str, sub: str) -> dict[str, Any]:
    return {
        "Username": username,
        "Attributes": [{"Name": "sub", "Value": sub}],
    }


def test_username_for_sub_resolves_via_list_users_sub_filter() -> None:
    client, stub = _client([_user("galaxy-pm", "pm-sub")])
    assert client.username_for_sub("pm-sub") == "galaxy-pm"
    call = stub.calls[0]
    assert call["UserPoolId"] == "us-east-2_TEST"
    # Server-side filter on the standard `sub` attribute (verified against
    # the ListUsers API docs); only the sub is fetched.
    assert call["Filter"] == 'sub = "pm-sub"'
    assert call["AttributesToGet"] == ["sub"]


def test_username_for_sub_escapes_quotes_in_the_filter_value() -> None:
    client, stub = _client([])
    client.username_for_sub('we"ird\\sub')
    assert stub.calls[0]["Filter"] == 'sub = "we\\"ird\\\\sub"'


def test_username_for_sub_returns_none_when_no_user_matches() -> None:
    # Another user exists, but not with this sub.
    client, _ = _client([_user("galaxy-admin", "admin-sub")])
    assert client.username_for_sub("pm-sub") is None


def test_username_for_sub_ignores_a_sub_mismatch_in_the_response() -> None:
    # Defensive: the returned user's sub attribute must match the query.
    client, _ = _client([_user("galaxy-pm", "different-sub")])
    assert client.username_for_sub("pm-sub") is None


def test_username_for_sub_handles_a_user_without_a_username() -> None:
    client, _ = _client([{"Attributes": [{"Name": "sub", "Value": "pm-sub"}]}])
    assert client.username_for_sub("pm-sub") is None
