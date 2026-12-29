"""Aurora DSQL rejects a constraint or default inside ``ADD COLUMN``.

The fakes the unit tests use accept it, so the fault only shows as a failed
release ("ALTER TABLE ADD COLUMN with constraint not supported").
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_ADD_COLUMN = re.compile(r"ADD\s+COLUMN\b(?:[^,;(]|\([^)]*\))*", re.IGNORECASE)
_NOT_ALLOWED = re.compile(
    r"\b(CHECK|NOT\s+NULL|DEFAULT|REFERENCES|UNIQUE|PRIMARY\s+KEY)\b", re.IGNORECASE
)


def test_add_column_carries_no_constraint() -> None:
    files = sorted(ROOT.glob("services/*/migrations/*.sql"))
    assert files
    offenders = []
    for path in files:
        sql = re.sub(r"--.*", "", path.read_text(encoding="utf-8"))
        offenders += [
            f"{path.relative_to(ROOT)}: {' '.join(column.split())}"
            for column in _ADD_COLUMN.findall(sql)
            if _NOT_ALLOWED.search(column)
        ]
    assert offenders == []
