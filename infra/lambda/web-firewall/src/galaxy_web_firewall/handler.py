"""CloudFormation custom resource: the web ACL in front of the hosted apps.

A CloudFront web ACL can only exist in us-east-1, and this project's service
control policy denies CloudFormation there. So this function runs in us-east-2
and manages the one ACL through the WAF API (ADR-0048).

Create and Update converge on the rules below. An ACL that already has the name
is adopted, so a retried create never leaves a second one behind.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger()

__all__ = ["RULES", "lambda_handler"]

SCOPE = "CLOUDFRONT"
REGION = "us-east-1"

#: Requests one address may send in five minutes.
RATE_LIMIT = 2000


def _visibility(metric: str) -> dict[str, Any]:
    return {
        "SampledRequestsEnabled": True,
        "CloudWatchMetricsEnabled": True,
        "MetricName": metric,
    }


def _managed(priority: int, name: str, count: tuple[str, ...] = ()) -> dict[str, Any]:
    group: dict[str, Any] = {"VendorName": "AWS", "Name": name}
    if count:
        group["RuleActionOverrides"] = [
            {"Name": rule, "ActionToUse": {"Count": {}}} for rule in count
        ]
    return {
        "Name": name,
        "Priority": priority,
        "Statement": {"ManagedRuleGroupStatement": group},
        "OverrideAction": {"None": {}},
        "VisibilityConfig": _visibility(name),
    }


#: Each rule costs 1 USD a month, on top of 5 USD for the ACL.
RULES: list[dict[str, Any]] = [
    {
        "Name": "RateLimitPerAddress",
        "Priority": 0,
        "Statement": {
            "RateBasedStatement": {"Limit": RATE_LIMIT, "AggregateKeyType": "IP"}
        },
        "Action": {"Block": {}},
        "VisibilityConfig": _visibility("RateLimitPerAddress"),
    },
    _managed(1, "AWSManagedRulesKnownBadInputsRuleSet"),
    # API calls pass through the same distribution. Order and catalog bodies
    # exceed this rule's 8 KB limit, so it only counts.
    _managed(2, "AWSManagedRulesCommonRuleSet", ("SizeRestrictions_BODY",)),
]


def _get_client() -> Any:
    """The WAF client (lazy import; tests never need the runtime)."""
    import boto3

    return boto3.client("wafv2", region_name=REGION)


def _find(client: Any, name: str) -> dict[str, Any] | None:
    marker: dict[str, str] = {}
    while True:
        page = client.list_web_acls(Scope=SCOPE, Limit=100, **marker)
        for acl in page["WebACLs"]:
            if acl["Name"] == name:
                return dict(acl)
        if not page.get("NextMarker"):
            return None
        marker = {"NextMarker": page["NextMarker"]}


def _apply(client: Any, name: str, tags: dict[str, str]) -> str:
    settings: dict[str, Any] = {
        "Name": name,
        "Scope": SCOPE,
        "DefaultAction": {"Allow": {}},
        "Description": "Galaxy Studio and Project Portal",
        "Rules": RULES,
        "VisibilityConfig": _visibility(name),
    }
    found = _find(client, name)
    if found is None:
        created = client.create_web_acl(
            **settings, Tags=[{"Key": k, "Value": v} for k, v in sorted(tags.items())]
        )
        return str(created["Summary"]["ARN"])
    client.update_web_acl(**settings, Id=found["Id"], LockToken=found["LockToken"])
    return str(found["ARN"])


def _delete(client: Any, name: str, arn: str, *, attempts: int, wait: float) -> None:
    for attempt in range(1, attempts + 1):
        found = _find(client, name)
        if found is None or found["ARN"] != arn:
            return
        try:
            client.delete_web_acl(
                Name=name, Scope=SCOPE, Id=found["Id"], LockToken=found["LockToken"]
            )
            return
        except (
            client.exceptions.WAFAssociatedItemException,
            client.exceptions.WAFOptimisticLockException,
        ):
            # CloudFront releases the ACL some time after a distribution goes.
            if attempt == attempts:
                raise
            logger.info("web ACL still in use, attempt %s of %s", attempt, attempts)
            time.sleep(wait)


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. The physical id is the ACL's ARN."""
    properties = event["ResourceProperties"]
    name = str(properties["Name"])
    client = _get_client()
    if event["RequestType"] == "Delete":
        arn = str(event["PhysicalResourceId"])
        _delete(client, name, arn, attempts=8, wait=30)
        return {"PhysicalResourceId": arn}
    arn = _apply(client, name, dict(properties.get("Tags") or {}))
    return {"PhysicalResourceId": arn, "Data": {"Arn": arn}}
