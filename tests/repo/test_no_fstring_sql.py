"""Repository guard: no f-string or concatenation-built SQL outside the helper.

AGENTS.md §8.4 (ADR-0033): every statement that interpolates identifiers is
composed through the validated ``galaxy_common.db`` helpers; SQL is never
built with f-strings, ``.format``, ``%``-formatting, dynamic concatenation or
dynamic joins. This module is the regression guard for that rule: it scans
every production source file and fails the build (collected by the bare root
``uv run pytest`` and therefore by ``npm run check`` via
``tests/run_all_pytest.py``) when a forbidden construction is SQL-shaped.

Scope: every ``*.py`` under ``services/*/src``, ``packages/*/src`` and
``simulators/*/src`` (``__pycache__`` skipped; ``tests/`` everywhere excluded —
hostile SQL fixtures legitimately live there).

Flagged construction nodes — tested by the SQL-shape heuristic below:

- ``ast.JoinedStr`` (f-strings);
- ``ast.Call`` to ``.format`` on a string-like receiver;
- ``ast.BinOp`` ``%`` with a string-like left side;
- ``ast.BinOp`` ``+`` chains carrying at least one runtime-determined operand
  (a ``Name`` outside the module-constant map, a ``Call``, an attribute, a
  subscript or a non-``str`` constant). Statically-constant concatenation of
  SQL literals is fixed, reviewable text and is deliberately outside the
  guard's contract (design §E.1(f)); nested ``+`` chains are reported once,
  at the outermost node;
- dynamic-operand ``.join`` calls (SEC-TM-2 refinement, board m-1585): a
  ``Call`` to ``.join`` whose iterable has any operand that is not statically
  resolvable — when SQL-shaped. A join of fixed literals is statically
  constant and never flagged.

Text approximation: string literals + module-level string constants (from
``Assign``/``AnnAssign`` in the same file) resolve to their text; every
runtime piece becomes ``<dyn>``. The SQL-shape heuristic is case-sensitive —
production SQL is uppercase, and mixed-case error-message f-strings must not
flag: ``SELECT\\b`` · ``INSERT\\s+INTO`` · ``DELETE\\s+FROM`` ·
``UPDATE\\s+\\S+\\s+SET`` · ``ORDER\\s+BY`` · ``WHERE``. The tightened
``UPDATE … SET`` rule removes the simulator false positive
``f"UPDATE#{update_id}"``.

Allow-list policy (exactly two commented entries; widening it is a
review-visible diff, never a silent config):

- ``packages/py-common/src/galaxy_common/db.py`` — the validated composition
  helper itself, the only sanctioned interpolation point (ADR-0033);
- ``services/event-hub/src/event_hub/sweeper.py`` — its two ``{table}``
  interpolations are regex-validated (``TABLE_NAME_RE``, D9/T-7) and the
  sweeper is the recovery owner, out of scope per board m-1483 D1.

Accepted residual (SEC-TM-2, board m-1585): three construction shapes evade
the flagged-node kinds above and are deliberately outside the guard's stated
regression-prevention contract — (1) lowercase SQL in f-strings (the
heuristic is case-sensitive; a deliberately lowercase SQL fragment is not
flagged), (2) a bare dynamic ``.join`` whose operands are dynamic and whose
literal fragments individually look non-SQL, and (3) indirect
(``getattr``-style) construction. The helper's fail-closed runtime validation
(regex-validated identifiers, non-echoing ``ValueError``) is the runtime
backstop for all three; code review owns this residual. The guard exists to
prevent regressions in the common shapes, not to be a proof checker — and
shape (2) is now flagged whenever its text is SQL-shaped.

Remediation: compose the statement via the ``galaxy_common.db`` helpers
(``select_from``/``count_from``/``insert_into``/``insert_select_if_absent``/
``update_from``/``delete_from``/``column_list``/``order_by_clause``), or — only
with a rationale comment and review — add the file to ``ALLOWLIST``.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: Exactly two entries, commented with their rationale (design §F.2):
#: widening this dict is a review-visible diff.
ALLOWLIST: dict[str, str] = {
    # The validated composition helper itself — the ONLY sanctioned
    # interpolation point (ADR-0033). Every identifier it interpolates is
    # regex-validated and fail-closed.
    "packages/py-common/src/galaxy_common/db.py": "the SQL-composition helper",
    # event-hub's recovery sweeper: its two `{table}` interpolations are
    # regex-validated (TABLE_NAME_RE, D9/T-7) and the sweeper is the recovery
    # owner — out of scope per board m-1483 D1. Migrating it to the helper is
    # a noted follow-up (would shrink this list to the helper alone).
    "services/event-hub/src/event_hub/sweeper.py": (
        "regex-validated {table} interpolation; out of scope (m-1483 D1)"
    ),
}

#: The SQL-shape heuristic (design §F.1.5) — case-sensitive, production SQL
#: is uppercase. The `UPDATE … SET` rule removes the `f"UPDATE#{id}"` false
#: positive (design §E.0.2).
_SQL_SHAPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"SELECT\b"),
    re.compile(r"INSERT\s+INTO"),
    re.compile(r"DELETE\s+FROM"),
    re.compile(r"UPDATE\s+\S+\s+SET"),
    re.compile(r"ORDER\s+BY"),
    re.compile(r"WHERE"),
)

#: Placeholder for a runtime-determined operand in the text approximation.
_DYN = "<dyn>"

#: The scoped production trees (design §F.1.1).
_SCOPE_GLOBS: tuple[str, ...] = ("services/*/src", "packages/*/src", "simulators/*/src")

#: Failure-output remediation pointer (design §F.1.6).
REMEDIATION: str = (
    "Compose the statement via the galaxy_common.db helpers (select_from/"
    "count_from/insert_into/insert_select_if_absent/update_from/delete_from/"
    "column_list/order_by_clause), or — only with a rationale comment and "
    "review — add the file to ALLOWLIST in tests/repo/test_no_fstring_sql.py."
)


@dataclass(frozen=True)
class Violation:
    """One flagged SQL construction: kind, source line and a source snippet."""

    kind: str
    line: int
    snippet: str


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """Per-file module-level ``Name -> str`` map (design §F.1.2).

    Only module-level ``Assign``/``AnnAssign`` whose value is a string
    constant qualify, so an f-string interpolating a column-list constant
    resolves its literal text. Unknown names become ``<dyn>``.
    """
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            value = node.value
            targets: list[ast.AST] = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            value = node.value
            targets = [node.target]
        else:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = value.value
    return constants


def _is_static_str(node: ast.AST, constants: dict[str, str]) -> bool:
    """True when ``node`` is statically resolvable to a string literal."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Name):
        return node.id in constants
    return False


def _flatten_add(node: ast.AST) -> list[ast.AST]:
    """Flatten a nested ``+`` chain into its operands (outermost once)."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _flatten_add(node.left) + _flatten_add(node.right)
    return [node]


def _is_string_like(node: ast.AST, constants: dict[str, str]) -> bool:
    """True for a string-like expression (for the ``%``-format left side)."""
    if _is_static_str(node, constants):
        return True
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr in ("format", "join")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return any(_is_string_like(op, constants) for op in _flatten_add(node))
    return False


def _join_is_dynamic(node: ast.Call, constants: dict[str, str]) -> bool:
    """True when a ``.join`` call carries any non-static operand (SEC-TM-2)."""
    if not node.args:
        return True
    iterable = node.args[0]
    if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
        return any(not _is_static_str(el, constants) for el in iterable.elts)
    return True


def _approx_text(node: ast.AST, constants: dict[str, str]) -> str:
    """Text approximation: literals + resolvable constants + ``<dyn>`` holes."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else _DYN
    if isinstance(node, ast.Name):
        return constants.get(node.id, _DYN)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                parts.append(_approx_text(part.value, constants))
            else:
                parts.append(_approx_text(part, constants))
        return "".join(parts)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            return _approx_text(node.left, constants) + _approx_text(
                node.right, constants
            )
        if isinstance(node.op, ast.Mod):
            return _approx_text(node.left, constants) + _DYN
        return _DYN
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "format":
            return _approx_text(node.func.value, constants)
        if node.func.attr == "join":
            separator = _approx_text(node.func.value, constants)
            if not node.args:
                return _DYN
            iterable = node.args[0]
            if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
                elements = [_approx_text(el, constants) for el in iterable.elts]
                return separator.join(elements)
            return separator + _DYN
    return _DYN


def _is_sql_shaped(text: str) -> bool:
    """The case-sensitive SQL-shape heuristic (design §F.1.5)."""
    return any(pattern.search(text) for pattern in _SQL_SHAPE_PATTERNS)


def _snippet(lines: list[str], line: int) -> str:
    if 1 <= line <= len(lines):
        return lines[line - 1].strip()[:120]
    return ""


def find_violations(source: str) -> list[Violation]:
    """Return every flagged SQL construction in ``source`` (pure function)."""
    tree = ast.parse(source)
    constants = _module_constants(tree)
    lines = source.splitlines()
    violations: list[Violation] = []

    def record(node: ast.AST, kind: str) -> None:
        line = getattr(node, "lineno", 1)
        violations.append(
            Violation(kind=kind, line=line, snippet=_snippet(lines, line))
        )

    def walk(node: ast.AST) -> None:
        if isinstance(node, ast.JoinedStr):
            if _is_sql_shaped(_approx_text(node, constants)):
                record(node, "f-string")
            return  # one report per construction expression (outermost)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "format":
                if _is_sql_shaped(_approx_text(node, constants)):
                    record(node, "format")
                    return
            elif (
                node.func.attr == "join"
                and _join_is_dynamic(node, constants)
                and _is_sql_shaped(_approx_text(node, constants))
            ):
                record(node, "join")
                return
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Mod):
                if _is_string_like(node.left, constants) and _is_sql_shaped(
                    _approx_text(node, constants)
                ):
                    record(node, "percent-format")
                    return
            elif isinstance(node.op, ast.Add):
                operands = _flatten_add(node)
                if not all(_is_static_str(op, constants) for op in operands):
                    text = "".join(_approx_text(op, constants) for op in operands)
                    if _is_sql_shaped(text):
                        record(node, "concat")
                        return
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return violations


def _scoped_files() -> list[Path]:
    """Every production `*.py` in the guard's scope, sorted (design §F.1.1)."""
    files: list[Path] = []
    for pattern in _SCOPE_GLOBS:
        for src_root in sorted(ROOT.glob(pattern)):
            if not src_root.is_dir():
                continue
            for path in sorted(src_root.rglob("*.py")):
                rel = path.relative_to(ROOT)
                if "__pycache__" in rel.parts or "tests" in rel.parts:
                    continue
                files.append(path)
    return files


# --------------------------------------------------------------------------
# Synthetic positives (must flag) — design §F.3
# --------------------------------------------------------------------------

POSITIVE_CASES: list[tuple[str, str, str]] = [
    ("fstring_runtime_columns", 'sql = f"SELECT {cols} FROM t"\n', "f-string"),
    (
        "fstring_constant_columns",
        '_COLS = "id, state"\nsql = f"SELECT {_COLS} FROM t"\n',
        "f-string",
    ),
    ("concat_where_dynamic_join", 'sql = " WHERE " + " AND ".join(x)\n', "concat"),
    (
        "concat_update_set_join",
        'sql = "UPDATE t SET " + ", ".join(assignments) + " WHERE id = %s"\n',
        "concat",
    ),
    (
        "format_update_sets",
        'sql = "UPDATE t SET {sets} WHERE id = %s".format(sets=sets)\n',
        "format",
    ),
    (
        "percent_where_format",
        'sql = "SELECT id FROM t WHERE id = %s" % (row_id,)\n',
        "percent-format",
    ),
    (
        "multiline_fstring",
        'sql = f"""SELECT {c}\nFROM t\nWHERE id = %s"""\n',
        "f-string",
    ),
    ("dynamic_join_with_sql_literal", 'sql = " ".join(["SELECT", cols])\n', "join"),
]

NEGATIVE_CASES: list[tuple[str, str]] = [
    ("error_message_fstring", 'msg = f"Version {version} already exists"\n'),
    ("plain_sql_literal", 'SQL = "SELECT id FROM t WHERE id = %s"\n'),
    (
        "statically_constant_concat",
        '_SELECT_X = "SELECT id FROM t"\nsql = _SELECT_X + " WHERE id = %s"\n',
    ),
    (
        "docstring_containing_sql",
        (
            '"""SELECT * FROM t WHERE x = 1"""\n\n\n'
            'def f() -> None:\n    """DELETE FROM t WHERE id = %s"""\n'
        ),
    ),
    ("dynamodb_key_update_hash", 'key = f"UPDATE#{update_id}"\n'),
    ("non_sql_join_of_fixed_literals", 'joined = ", ".join(["id", "name"])\n'),
    ("non_sql_dynamic_join", 'joined = ", ".join(parts)\n'),
    (
        "percent_placeholders_in_plain_literal",
        'SQL = "SELECT * FROM t WHERE id = %s AND name = %s"\n',
    ),
    ("non_sql_format_message", 'msg = "Version {} already exists".format(version)\n'),
    ("dynamic_concat_non_sql", 'label = "prefix-" + str(x)\n'),
    ("dynamic_join_non_sql_fragments", 's = ", ".join([prefix, "suffix"])\n'),
]


def test_guard__synthetic_positives__flag_sql_shaped_construction() -> None:
    """Design §F.3 positives: every SQL-shaped construction shape flags."""
    for name, source, expected_kind in POSITIVE_CASES:
        violations = find_violations(source)
        assert violations, f"expected a violation for {name}"
        assert len(violations) == 1, f"{name}: {violations}"
        assert violations[0].kind == expected_kind, f"{name}: {violations}"
        assert violations[0].line >= 1
        assert violations[0].snippet


def test_guard__synthetic_negatives__leave_non_sql_and_static_forms_unflagged() -> None:
    """Design §F.3 negatives: error messages, plain literals, docstrings,
    statically-constant concatenation, the DynamoDB key and non-SQL joins
    stay unflagged."""
    for name, source in NEGATIVE_CASES:
        assert find_violations(source) == [], f"false positive for {name}"


def test_guard__nested_plus_chain_reports_once_at_the_outermost_node() -> None:
    """Design §F.1.3: nested ``+`` chains count once (outermost)."""
    source = 'sql = "SELECT " + str(cols) + " FROM t WHERE id = %s"\n'
    violations = find_violations(source)
    assert [violation.kind for violation in violations] == ["concat"]


def test_guard__violation_names_the_line_of_the_construction() -> None:
    """Failure output names the file/line of the flagged node."""
    source = 'header = "ok"\n\nsql = (\n    "SELECT " + str(cols)\n    + " FROM t"\n)\n'
    violations = find_violations(source)
    assert len(violations) == 1
    assert violations[0].line == 4
    assert violations[0].snippet.startswith('"SELECT "')


def test_guard__accepted_residual_classes_are_not_flagged_within_contract() -> None:
    """SEC-TM-2 / board m-1585: the documented boundary of the guard.

    Lowercase SQL in an f-string (case-sensitive heuristic), a bare dynamic
    ``.join`` whose literal fragments individually look non-SQL, and indirect
    ``getattr``-style construction are outside the regression-prevention
    contract; the helper's fail-closed runtime validation is the backstop.
    """
    assert find_violations('sql = f"select {cols} from t"\n') == []
    assert find_violations('sql = " ".join(["select", cols])\n') == []
    assert find_violations('sql = ", ".join([prefix, "suffix"])\n') == []
    assert find_violations("sql = getattr(builder, name)(columns)\n") == []


def test_guard__docstring_records_the_accepted_residual_and_allowlist_policy() -> None:
    """Task 4.2 (SEC-TM-2): the residual note and the two-entry policy exist."""
    doc = __doc__ or ""
    assert "Accepted residual" in doc
    assert "lowercase SQL" in doc
    assert "getattr" in doc
    assert "runtime" in doc and "backstop" in doc
    assert "code review owns this residual" in doc
    assert "packages/py-common/src/galaxy_common/db.py" in doc
    assert "services/event-hub/src/event_hub/sweeper.py" in doc


def test_guard__allowlist_is_exactly_the_two_sanctioned_entries() -> None:
    """Task 4.1: exactly two commented entries; widening is a visible diff."""
    assert list(ALLOWLIST) == [
        "packages/py-common/src/galaxy_common/db.py",
        "services/event-hub/src/event_hub/sweeper.py",
    ]
    assert all(rationale.strip() for rationale in ALLOWLIST.values())
    scoped = {path.relative_to(ROOT).as_posix() for path in _scoped_files()}
    assert set(ALLOWLIST) <= scoped


def test_guard__production_tree_has_no_fstring_or_concatenation_built_sql() -> None:
    """The build gate: zero violations across the scoped production tree."""
    scoped = _scoped_files()
    assert scoped, "the guard's scope is empty — tree walk is wrong"
    failures: list[str] = []
    checked = 0
    for path in scoped:
        rel = path.relative_to(ROOT).as_posix()
        if rel in ALLOWLIST:
            continue
        checked += 1
        violations = find_violations(path.read_text(encoding="utf-8"))
        if violations:
            failures.append(
                "\n".join(f"{rel}:{v.line} [{v.kind}] {v.snippet}" for v in violations)
            )
    assert checked > 0
    assert not failures, (
        "f-string/concat-built SQL outside galaxy_common.db helpers:\n"
        + "\n".join(failures)
        + "\n"
        + REMEDIATION
    )
