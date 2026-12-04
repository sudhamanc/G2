"""Cognito admin client seam (group + user management).

The handlers talk to Cognito through the :class:`CognitoClient` protocol so
unit tests inject a fake (no AWS). :class:`Boto3CognitoClient` is the
production implementation; it is built lazily (importing this module needs no
AWS environment). Group creation is get-or-create so re-runs never fail on an
existing group.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from identity_access.config import user_pool_id

__all__ = ["Boto3CognitoClient", "CognitoClient"]

_GROUP_EXISTS = "GroupExistsException"


@runtime_checkable
class CognitoClient(Protocol):
    """The Cognito admin surface the handlers use."""

    def create_group(self, name: str) -> None:
        """Create a user-pool group (get-or-create)."""

    def delete_group(self, name: str) -> None:
        """Delete a user-pool group."""

    def add_user_to_group(self, group_name: str, username: str) -> None:
        """Add a user to a group (group membership grant)."""

    def remove_user_from_group(self, group_name: str, username: str) -> None:
        """Remove a user from a group (group membership revoke)."""

    def admin_disable_user(self, username: str) -> dict[str, Any]:
        """Disable a user (blocks sign-in); returns the directory user record."""


class Boto3CognitoClient:
    """Lazy boto3 ``cognito-idp`` implementation of :class:`CognitoClient`."""

    def __init__(self, pool_id: str | None = None) -> None:
        self._pool_id = pool_id if pool_id is not None else user_pool_id()
        self._client: Any = None

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("cognito-idp")
        return self._client

    def create_group(self, name: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self.client.create_group(UserPoolId=self._pool_id, GroupName=name)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == _GROUP_EXISTS:
                return  # get-or-create: the group already exists
            raise

    def delete_group(self, name: str) -> None:
        self.client.delete_group(UserPoolId=self._pool_id, GroupName=name)

    def add_user_to_group(self, group_name: str, username: str) -> None:
        self.client.admin_add_user_to_group(
            UserPoolId=self._pool_id, GroupName=group_name, Username=username
        )

    def remove_user_from_group(self, group_name: str, username: str) -> None:
        self.client.admin_remove_user_from_group(
            UserPoolId=self._pool_id, GroupName=group_name, Username=username
        )

    def admin_disable_user(self, username: str) -> dict[str, Any]:
        response = self.client.admin_disable_user(
            UserPoolId=self._pool_id, Username=username
        )
        user = response.get("User") or {}
        return user if isinstance(user, dict) else {}
