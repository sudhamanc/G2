# ADR-0033: Validated SQL identifier composition and a repository f-string-SQL guard

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory HLD stage), scope set by product-analyst (board m-1483, D3)
- **Change:** `refactor-shared-outbox-sweeper` (roadmap #25)

## Context

AGENTS.md §8.4 states: "parameterized SQL only. Never build SQL with f-strings
or concatenation." Nine repositories violate the letter of that rule — values are
bound `%s` parameters and interpolated identifiers are module constants, so
nothing is injectable today, but the pattern is fragile and duplicated (flagged by
the 2026-12-09 review):

- column-list interpolation `f"SELECT {_COLUMNS} FROM …"` across product-ordering,
  service-ordering, orchestration, inventory-sync, billing-bridge, service-catalog,
  integration-hub and product-catalog;
- project-management's shared `_paged_query` interpolates `ORDER BY {order_by}`
  (callers pass constants such as `"generated_at DESC"` today — the one construct
  a step away from request-derived) plus f-string-built INSERT column/value lists;
- integration-hub interpolates a runtime-joined `WHERE {where}` fragment (today
  fixed literals from condition dicts).

Identifiers cannot be parameterized in SQL, so some interpolation path must exist;
the platform already validates interpolated table names against
`^[a-z_][a-z0-9_]*$` (`events._TABLE_NAME_RE`, the sweeper's `TABLE_NAME_RE`, D9/T-7).
What is missing is (a) one validated composition helper and (b) enforcement that
the rule holds going forward. The repository has no GitHub Actions; checks run via
`npm run check` → `scripts/workspace-tasks.mjs` and a bare root `uv run pytest`
that collects cross-cutting trees under `tests/`.

## Decision

1. **Validated composition helper in `galaxy_common.db`** (the handoff's named
   home): `SQL_IDENTIFIER_RE = ^[a-z_][a-z0-9_]*$` (the platform's existing
   identifier family); `safe_identifier(name)` fail-closed (`ValueError`, never
   echoing the rejected value into logs); `column_list(*columns)`;
   `order_by_clause(*terms)` (identifier + optional `ASC`/`DESC`, comma-joined);
   `select_from(columns, table, *, where=None, order_by=None)` composing from
   validated identifiers with fixed-fragment joining inside the helper.
2. **Semantics, stated honestly:** runtime validation covers the **identifier**
   surface — the surface that becomes an injection vector if a request-derived
   value ever reaches it (project-management's `order_by` after migration cannot
   compose a dynamic or malformed sort term at all). WHERE/SET fragments stay
   fixed literals with `%s`-bound values; the guarantee they never become dynamic
   is **structural** — the guard below rejects f-string/concatenation-built SQL
   outside the helper, so fragments can only be plain literals or module
   constants. Values were and remain bound parameters everywhere.
3. **Migrate the nine repositories** onto the helper (Phase C of the change's
   migration plan), one repository per commit group, generated SQL semantically
   identical (values still bound); the shared outbox mark of ADR-0032 composes
   through the same helper (dogfooded from day one), and `OutboxWriter`'s own
   INSERT migrates with it.
4. **Repository guard as a pytest AST check** (e.g. `tests/repo/`, collected by
   the root `uv run pytest` and thus by `npm run check`): scans production
   sources (`services/*/src`, `packages/*/src`, `simulators/*/src`; `tests/`
   excluded — fixtures legitimately contain hostile SQL strings) and fails on any
   f-string (`JoinedStr`), `+` concatenation (`BinOp`), `str.format()` or
   `%`-formatting whose literal content is SQL-shaped, outside an explicit,
   commented allow-list: the helper module and `services/event-hub/src/event_hub/
   sweeper.py` (its `{table}` interpolations are regex-validated per D9/T-7 and
   the sweeper is out of scope per m-1483 D1; migrating them is a noted
   follow-up). Landing order: guard last, after the nine migrations, so it is
   green on arrival (an allow-list-shrinking variant landing at the start of
   Phase C is acceptable).

## Consequences

- **Positive:** the §8.4 gap closes structurally — a reviewer (or the guard) sees
  every statement composed by a validating helper, and reintroducing f-string SQL
  fails the build; the fragile `order_by` interpolation becomes
  composition-time-rejectable; identifier validation is uniform with the existing
  table-name validations instead of a third ad-hoc pattern; the shared outbox mark
  and writer are dogfood proof the helper is sufficient for the platform's real
  query shapes.
- **Negative / risk:** the guard is a heuristic — SQL-shaped-string detection can
  false-positive on unusual literals (mitigated: keyword-shape requirement,
  `tests/` exclusion, per-node failure messages) and cannot be an un-bypassable
  sandbox (a determined indirect construction evades AST patterns; the helper's
  fail-closed validation is the runtime backstop and review owns the residual).
  The allow-list must stay small and review-visible — widening it is an explicit
  diff.
- **Neutral:** no schema, contract, runtime-behavior or infra change; the event-
  hub sweeper keeps its statements (allow-listed) until a follow-up; nine repos'
  SQL text stays semantically byte-compatible.

## Alternatives

- **ORM / query-builder layer** — rejected: far beyond a hygiene refactor's scope
  and risk budget; would rewrite every repository's data access at once.
- **Ruff custom rule** — rejected: ruff has no supported custom-rule mechanism;
  would mean a flake8 plugin side-car for one check.
- **Standalone script wired into `workspace-tasks.mjs`** — acceptable but
  rejected in favour of pytest: adds a second check mechanism, and the root
  pytest invocation is already the cross-cutting check home (tests/security,
  tests/contract) with per-file failure messages for free.
- **Migrate the event-hub sweeper's two `{table}` interpolations in this change**
  — rejected: the sweeper is explicitly out of scope (m-1483 D1: not moved, not
  reimplemented); allow-listing it with rationale keeps the scope honest. Recorded
  as a follow-up that would shrink the allow-list to the helper alone.
- **Leave `order_by` as-is (module constants are "safe enough")** — rejected: it
  is the one interpolation one refactor away from request-derived, and the
  roadmap bundles its fix with the rest.