"""Defects found by running the API over REAL SQL (PostgreSQL) with boundary inputs.

Strict xfail: each test pins the behaviour the contract/spec requires (a 4xx TMF error,
never a 5xx). When the owner fixes the defect the test XPASSes and, being strict, FAILS
loudly - remove the marker then.
"""

from __future__ import annotations

import pytest
from sc_harness import Api


@pytest.mark.xfail(
    strict=True,
    reason="DEF-SC-1: serviceSpecification create with version >= 2**31 -> 500 NumericValueOutOfRange "
    "(contract: integer minimum 1, no maximum; handler must 400 or contract declare int32 maximum)",
)
def test_service_catalog__spec_create__version_beyond_int32_is_a_400_not_a_500(api: Api) -> None:
    status, body, _ = api.call(
        "POST", "serviceSpecification", {"name": "Big Version", "serviceRole": "CFS", "version": 2**31}
    )
    assert status == 400, (status, body)
    assert body["reason"] == "InvalidInput"


@pytest.mark.xfail(
    strict=True,
    reason="DEF-SC-2: collection offset >= 2**63 -> 500 NumericValueOutOfRange from the OFFSET bind "
    "(parse_paging bounds limit but not offset)",
)
def test_service_catalog__collection__huge_offset_is_a_400_not_a_500(api: Api) -> None:
    status, body, _ = api.call("GET", "serviceSpecification", query=f"offset={2**63}")
    assert status in (200, 400), (status, body)


def test_service_catalog__collection__large_but_valid_offset_returns_empty_page(api: Api) -> None:
    api.make_spec()
    status, body, headers = api.call("GET", "serviceSpecification", query=f"offset={2**40}")
    assert status == 200 and body == [] and headers["x-total-count"] == "1"
