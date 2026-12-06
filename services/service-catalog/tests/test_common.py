"""Unit tests for the shared body-validation helpers in ``service_catalog.common``."""

from __future__ import annotations

import pytest
from galaxy_common.tmf import TmfApiError

from service_catalog.common import parse_sites


def test_parse_sites_accepts_contract_shape() -> None:
    assert parse_sites(None) == []
    assert parse_sites([{"id": "A"}, {"id": "site.b-1_C", "name": "Site B"}]) == [
        "A",
        "site.b-1_C",
    ]


@pytest.mark.parametrize(
    "raw",
    [
        [{"id": []}],  # non-string site id must 400, never raise TypeError (m-0140)
        [{"id": 5}],
        [{"id": None}],
        [{"id": {"nested": True}}],
        [{"id": "bad id"}],  # violates the contract pattern
        [{"id": "x" * 65}],
        [{"id": "ok"}, {"id": []}],
    ],
)
def test_parse_sites_rejects_non_string_or_invalid_ids(raw: object) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        parse_sites(raw)
    assert excinfo.value.reason == "InvalidInput"
    message = excinfo.value.message or ""
    assert "site" in message  # the error names the offending site
