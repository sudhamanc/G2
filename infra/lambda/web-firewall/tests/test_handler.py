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


def test_rules_are_the_designed_rate_limit_and_managed_sets() -> None:
    """Design: 2,000 requests per address in five minutes, AWS known bad
    inputs, and the AWS common set; every rule is sampled and metered."""
    assert [r["Priority"] for r in handler.RULES] == [0, 1, 2]

    rate = handler.RULES[0]
    assert rate["Name"] == "RateLimitPerAddress"
    assert rate["Action"] == {"Block": {}}
    assert rate["Statement"] == {
        "RateBasedStatement": {"Limit": 2000, "AggregateKeyType": "IP"}
    }
    assert rate["VisibilityConfig"] == {
        "SampledRequestsEnabled": True,
        "CloudWatchMetricsEnabled": True,
        "MetricName": "RateLimitPerAddress",
    }

    known = handler.RULES[1]
    assert known["Statement"]["ManagedRuleGroupStatement"] == {
        "VendorName": "AWS",
        "Name": "AWSManagedRulesKnownBadInputsRuleSet",
    }
    assert known["OverrideAction"] == {"None": {}}

    common = handler.RULES[2]
    assert (
        common["Statement"]["ManagedRuleGroupStatement"]["Name"]
        == "AWSManagedRulesCommonRuleSet"
    )
    assert common["OverrideAction"] == {"None": {}}
    # Only the body-size rule is overridden; everything else in the set blocks.
    assert common["Statement"]["ManagedRuleGroupStatement"]["RuleActionOverrides"] == [
        {"Name": "SizeRestrictions_BODY", "ActionToUse": {"Count": {}}}
    ]

    for rule in handler.RULES:
        assert rule["VisibilityConfig"]["SampledRequestsEnabled"] is True
        assert rule["VisibilityConfig"]["CloudWatchMetricsEnabled"] is True


def test_web_acl_lives_in_us_east_1_and_has_cloudfront_scope() -> None:
    assert handler.REGION == "us-east-1"
    assert handler.SCOPE == "CLOUDFRONT"


def test_waf_client_is_created_in_us_east_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CloudFront web ACL only exists in us-east-1, so the client must be a
    us-east-1 wafv2 client (the function itself runs in us-east-2)."""
    import boto3

    captured: dict[str, Any] = {}

    def fake_client(service: str, **kwargs: Any) -> Any:
        captured["service"] = service
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(boto3, "client", fake_client)
    handler._get_client()
    assert captured == {"service": "wafv2", "region_name": "us-east-1"}


def test_create_applies_the_allow_default_and_designed_rules(
    waf: FakeWaf,
) -> None:
    handler.lambda_handler(_event("Create"), None)
    sent = waf.acls["galaxy"]["sent"]
    assert sent["Scope"] == "CLOUDFRONT"
    assert sent["DefaultAction"] == {"Allow": {}}
    assert sent["Description"] == "Galaxy Studio and Project Portal"
    assert sent["Rules"] == handler.RULES
    assert sent["VisibilityConfig"] == {
        "SampledRequestsEnabled": True,
        "CloudWatchMetricsEnabled": True,
        "MetricName": "galaxy",
    }
    assert sent["Tags"] == [{"Key": "project", "Value": "galaxy"}]


def test_create_sorts_tags(waf: FakeWaf) -> None:
    event = _event("Create")
    event["ResourceProperties"]["Tags"] = {"z": "last", "a": "first"}
    handler.lambda_handler(event, None)
    assert waf.acls["galaxy"]["sent"]["Tags"] == [
        {"Key": "a", "Value": "first"},
        {"Key": "z", "Value": "last"},
    ]


def test_create_adopts_an_existing_acl_with_the_same_name(waf: FakeWaf) -> None:
    """A retried create must converge on the ACL that already has the name,
    not leave a second one behind."""
    existing_arn = "arn:aws:wafv2:us-east-1:1:global/webacl/galaxy/id-pre-existing"
    waf.acls["galaxy"] = {
        "Name": "galaxy",
        "Id": "id-pre-existing",
        "ARN": existing_arn,
        "LockToken": "t0",
        "sent": {"stale": True},
    }
    result = handler.lambda_handler(_event("Create"), None)
    assert result["PhysicalResourceId"] == existing_arn
    assert result["Data"]["Arn"] == existing_arn
    assert sorted(waf.acls) == ["another", "galaxy"]
    assert waf.acls["galaxy"]["Id"] == "id-pre-existing"
    assert waf.acls["galaxy"]["sent"]["Rules"] == handler.RULES
    assert waf.acls["galaxy"]["sent"]["DefaultAction"] == {"Allow": {}}


def test_delete_leaves_an_acl_with_a_different_arn(waf: FakeWaf) -> None:
    handler.lambda_handler(_event("Create"), None)
    handler.lambda_handler(
        _event("Delete", "arn:aws:wafv2:us-east-1:1:global/webacl/galaxy/decoy"), None
    )
    assert "galaxy" in waf.acls


def test_delete_of_an_absent_acl_is_a_no_op(waf: FakeWaf) -> None:
    handler.lambda_handler(
        _event("Delete", "arn:aws:wafv2:us-east-1:1:global/webacl/galaxy/gone"), None
    )
    assert sorted(waf.acls) == ["another"]
