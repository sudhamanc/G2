"""The web ACL custom resource, against a small in-memory WAF."""

from __future__ import annotations

from typing import Any

import pytest

from galaxy_web_firewall import handler


class _Associated(Exception):
    pass


class _Locked(Exception):
    pass


class FakeWaf:
    class exceptions:
        WAFAssociatedItemException = _Associated
        WAFOptimisticLockException = _Locked

    def __init__(self) -> None:
        self.acls: dict[str, dict[str, Any]] = {}
        self.busy = 0

    def list_web_acls(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["Scope"] == "CLOUDFRONT"
        # One ACL per page, to exercise paging.
        names = sorted(self.acls)
        at = int(kwargs.get("NextMarker", 0))
        page: dict[str, Any] = {"WebACLs": [self.acls[n] for n in names[at : at + 1]]}
        if at + 1 < len(names):
            page["NextMarker"] = str(at + 1)
        return page

    def create_web_acl(self, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["Name"]
        arn = f"arn:aws:wafv2:us-east-1:1:global/webacl/{name}/id-{name}"
        self.acls[name] = {
            "Name": name,
            "Id": f"id-{name}",
            "ARN": arn,
            "LockToken": "t1",
            "sent": kwargs,
        }
        return {"Summary": self.acls[name]}

    def update_web_acl(self, **kwargs: Any) -> None:
        acl = self.acls[kwargs["Name"]]
        assert kwargs["LockToken"] == acl["LockToken"]
        assert "Tags" not in kwargs
        acl.update(sent=kwargs, LockToken="t2")

    def delete_web_acl(self, **kwargs: Any) -> None:
        if self.busy:
            self.busy -= 1
            raise _Associated
        del self.acls[kwargs["Name"]]


@pytest.fixture
def waf(monkeypatch: pytest.MonkeyPatch) -> FakeWaf:
    fake = FakeWaf()
    fake.create_web_acl(Name="another")
    monkeypatch.setattr(handler, "_get_client", lambda: fake)
    monkeypatch.setattr(handler.time, "sleep", lambda _: None)
    return fake


def _event(kind: str, arn: str | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "RequestType": kind,
        "ResourceProperties": {"Name": "galaxy", "Tags": {"project": "galaxy"}},
    }
    if arn:
        event["PhysicalResourceId"] = arn
    return event


def test_create_then_update_keeps_one_acl(waf: FakeWaf) -> None:
    created = handler.lambda_handler(_event("Create"), None)
    assert created["Data"]["Arn"] == created["PhysicalResourceId"]
    assert waf.acls["galaxy"]["sent"]["Tags"] == [{"Key": "project", "Value": "galaxy"}]
    again = handler.lambda_handler(_event("Create"), None)
    updated = handler.lambda_handler(
        _event("Update", created["PhysicalResourceId"]), None
    )
    assert created["PhysicalResourceId"] == again["PhysicalResourceId"]
    assert created["PhysicalResourceId"] == updated["PhysicalResourceId"]
    assert sorted(waf.acls) == ["another", "galaxy"]


def test_delete_waits_for_cloudfront_and_leaves_other_acls(waf: FakeWaf) -> None:
    arn = handler.lambda_handler(_event("Create"), None)["PhysicalResourceId"]
    waf.busy = 2
    handler.lambda_handler(_event("Delete", arn), None)
    assert sorted(waf.acls) == ["another"]
    handler.lambda_handler(_event("Delete", arn), None)


def test_delete_reports_an_acl_that_stays_in_use(waf: FakeWaf) -> None:
    arn = handler.lambda_handler(_event("Create"), None)["PhysicalResourceId"]
    waf.busy = 99
    with pytest.raises(_Associated):
        handler.lambda_handler(_event("Delete", arn), None)


def test_large_api_bodies_are_counted_not_blocked() -> None:
    common = next(r for r in handler.RULES if r["Name"].endswith("CommonRuleSet"))
    group = common["Statement"]["ManagedRuleGroupStatement"]
    assert group["RuleActionOverrides"] == [
        {"Name": "SizeRestrictions_BODY", "ActionToUse": {"Count": {}}}
    ]
