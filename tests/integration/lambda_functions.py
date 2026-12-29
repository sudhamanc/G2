"""Find deployed Lambda functions. Dev has more of them than one page holds."""

from __future__ import annotations

from typing import Any


def list_functions(client: Any) -> dict[str, Any]:
    """Every function, in the shape of one ``ListFunctions`` response."""
    functions: list[dict[str, Any]] = []
    marker: str | None = None
    while True:
        page = client.list_functions(**({"Marker": marker} if marker else {}))
        functions.extend(page["Functions"])
        marker = page.get("NextMarker")
        if not marker:
            return {"Functions": functions}
