# Threat model — refactor-shared-outbox-sweeper

Mode: `threat-model` (post-LLD) · Reviewer: security-reviewer · Date: 2026-12-14

Inputs: `proposal.md`, `design.md` (HLD D-H1…D-H7 + LLD §A–§J), board m-1483 (scope D1–D4),
m-1549 (HLD decisions), m-1569 (LLD decisions), `docs/adr/0032`, `docs/adr/0033`,
AGENTS.md §8.4 (SQL safety) / §8.6 (security). Every design claim marked "verified" below was
re-checked against the delivered code on 2026-12-14 with file:line evidence.

Scope note: this is a `skip_specs` behavior-preserving refactor (`.openspec.yaml`
`skip_specs: true` — verified). No contract, schema, IAM, network or agent surface changes.
The model is proportionate to that, weighted toward the two security-relevant deltas:
**(1)** the validated SQL-composition helper + AST guard (the §8.4 hardening mechanism) and
**(2)** the shared outbox publish tail (platform-wide event-delivery concentration).

---

## 1. Assets and data classification

| Asset | Class | Change in this refactor |
|---|---|---|
| Customer / order / project data (domain tables) | Confidential — customer business data | **None.** Statements semantically identical (byte-shape goldens, §E.3); values stay `%s`-bound. No new read/write paths. |
| Event envelopes in `*_outbox` tables + on the bus | Confidential — TMF payloads (may carry order/site data) | **None.** Envelopes are built by the unchanged `build_envelope`/`OutboxWriter` path before commit (design › Events); the tail only changes *who runs the publish loop*. |
| M2M tokens / hub Bearer credential | Secret | **None.** Per-component `m2m.py` untouched (m-1483 D4, ADR-0003); no new credential path, no new egress. |
| Model API keys / model profiles | Secret | **None.** No agent/model surface touched. |
| `assert_no_secrets` guard (envelope secrets filter) | Security control | **None** — runs before any row is written, unchanged (verified: `events.py:291` calls it inside `write()`; the binding's `write()` is a pass-through, §A.1; pinned by relocated test §C.1 case 11). |
| **New:** SQL-composition helper (`galaxy_common.db`) | Security control — the mechanism that closes f-string SQL paths | **New.** Its soundness is the crux of §5.1 below. |
| **New:** AST guard (`tests/repo/test_no_fstring_sql.py`) | Security control — regression prevention for §8.4 | **New.** Bypass-resistance assessed in §5.2; stated contract is regression-prevention, not a sandbox. |
| **New:** shared outbox tail (concentration) | Availability/reliability control — one publish path for 10 emitters | **New.** Assessed in §5.3. |

Classification outcome: the refactor introduces **no new secrets, no new PII path, no new
log surface content**. Tail logs carry `eventId`/`status`/`error_type` only — never the
envelope or payload (design §A.2 property 4, pinned by §C.1 case 12); the shared logger runs
`CorrelationFilter` + `RedactionFilter` (verified: `observability.py:28,185-189`).

## 2. Trust boundaries and entry points

**Unchanged boundaries (verified against design §Security/§Integration and code):**

- Public APIs, CPQ M2M, callbacks/webhooks: none touched (no contract change; `skip_specs`).
- Integration-hub outbound calls, simulators, SSRF guard: untouched — integration-hub appears
  only in the SQL-hardening half (its `WHERE {where}` sites, verified at
  `repository.py:648,666`; fragments come from the fixed `_SYSTEM_LIST_CONDITIONS`/
  `_MAPPING_LIST_CONDITIONS` dicts via `_filter_clauses` — verified `repository.py:640-666`),
  never a connector or transport change.
- Agents, MCP tools, AgentCore Gateway, model profiles: none (design › Agents and MCP).
- UIs: none. Event-hub recovery sweeper + hub publish boundary: unchanged (m-1483 D1).
- Network egress: the tail calls only the env-configured `GALAXY_HUB_PUBLISH_URL`
  (existing boundary) — never user input. SSRF posture unchanged.

**Changed boundaries (the two deltas):**

1. **Data-access boundary (code → DSQL).** Every interpolated identifier position
   (table, column list, ORDER BY term) is now mediated by fail-closed runtime validation
   before SQL text exists; clause fragments are guard-enforced fixed literals. Injection-
   reachable surface today: **none** — all interpolated values are module constants; the one
   construct a step away from request-derived is project-management's
   `f"… ORDER BY {order_by} …"` (verified: `repository.py:242`), and **all** its call sites
   pass literals today (verified: `repository.py:381,474,849,1070,1112,1399,1507` —
   `"created_at"`, `"due_date"`, `"generated_at DESC"`, `"valid_for_start"` et al.). After
   migration a dynamic or malformed sort term cannot compose at all.
2. **Publish boundary (concentration).** One shared tail is now the post-commit publish path
   for all ten emitters. A semantic defect there is platform-wide — treated as the primary
   availability risk in §5.3 and the STRIDE-D rows.

**Check-pipeline boundary (new):** the guard joins the existing check flow (root
`uv run pytest` via `testpaths` — verified `pyproject.toml:81`; `tests/run_all_pytest.py`
exists; `npm run check`). A weakened guard (e.g. allow-list growth) is a review-visible diff.
## 3. STRIDE analysis

Weighted toward **SQL injection (T)** and **outbox reliability (T/D)**; unchanged-surface
categories are recorded to show they were considered, not skipped.

| # | Threat | Category | Affected element | L / I | Required mitigation | Design covers it? |
|---|---|---|---|---|---|---|
| S-1 | Forged/duplicated publish to the hub boundary by a non-component caller | Spoofing | Hub publish edge (`POST GALAXY_HUB_PUBLISH_URL`, Bearer) | L / M | Per-component M2M client credentials (ADR-0003); hub validation rules 0–6 | **Yes — unchanged.** `m2m.py` untouched (D4); boundary unchanged (D1). No delta. |
| S-2 | Attacker-controlled value reaches an interpolated SQL identifier (e.g. a future request-derived `order_by`) | Spoofing/Tampering | Helper callers (`select_from`/`order_by_clause`/`column_list`/`insert_into`/`update_from`) | M / **H** | Every identifier regex-validated **fail-closed at composition time**, before SQL text exists; values bound | **Yes** (D-H4, §B semantics 1). Verified sound — §5.1; one precision nit: finding **SEC-TM-1** (minor). |
| T-1 | SQL injection via clause fragments (`where=`/`set_fragments=`) becoming dynamic | Tampering | `select_from`/`count_from`/`update_from` fragment params | L / **H** | Fragments are fixed literals — structural guarantee via the guard — plus runtime fragment rejection of `;`, `--`, `/*` | **Yes** (§B semantics 2). Fragment rejection is a substring check on the whole fragment; `;`/`--`/`/*` cannot be smuggled past it (§5.1). |
| T-2 | Tampering with the conditional mark (row marked published without publishing, or double-marked) | Tampering | Shared `mark_outbox_published` | L / M | Statement byte-identical to the ten copies; table validated every call; `row_id` always bound | **Yes** (§A.3). `EVIL` + `hostile` injection-style cases relocate verbatim and now guard the shared statement (§C.3). |
| T-3 | Event loss or duplication introduced by the consolidation | Tampering | Shared publish tail (10 emitters) | M / M | At-least-once preserved: failure → row stays unmarked → sweeper republish; publish-ok/mark-lost duplicate is effect-free via consumer dedupe on `eventId`; **no** new idempotency layer | **Yes** (§A.2, §G). Verified line-by-line vs the canonical delivered tail — §5.3. |
| T-4 | Guard allow-list silently widened / guard disabled | Tampering | `tests/repo/test_no_fstring_sql.py` `ALLOWLIST` | L / M | Exactly two commented entries; widening is a review-visible diff; tree test is the build gate | **Yes** (§F.2). Both entries verified sound in code: sweeper `{table}` interpolations regex-validated per call (`sweeper.py:69,173`). |
| T-5 | Guard bypass by construction shapes it does not flag (lowercase SQL, bare dynamic `.join`, indirect construction) | Tampering | Guard heuristic scope | M / M | Guard's stated contract is regression-prevention, not a sandbox; helper fail-closed validation is the runtime backstop; code review owns the residual | **Partially — by design, documented** (HLD Risks; §E.1(f)). Residual **enumerated** in §5.2; finding **SEC-TM-2** (minor: record + optional refinement). |
| R-1 | Publish failures undiagnosable / non-repudiable | Repudiation | Tail logs | L / L | `correlation_id` on every tail log record (strengthened); `eventId` in every failure log | **Yes** (§G.5, §A.2). |
| R-2 | Log injection via echoed rejected values / error text | Repudiation | Helper `ValueError`s; tail logs | L / M | Error messages **never echo the rejected value**; tail logs carry `eventId`/`status`/`error_type` only; `RedactionFilter` applies | **Yes** (§B semantics 3; §A.2 property 4; pinned §C.1 cases 10/12). |
| I-1 | SQL text or schema leaked through error paths | Information disclosure | Composition errors; absorbed marking errors | L / M | Composition fails **before SQL text exists**; marking failures logged as `error_type` only; `OccExhaustedError` semantics unchanged and absorbed | **Yes** (§H error model). |
| I-2 | Secrets in step results, logs, events | Information disclosure | Envelope path; tail logs | L / **H** | `assert_no_secrets` before any row write (unchanged, verified `events.py:291`); tail logs payload-free; sweeper re-validation (RS-03) unchanged | **Yes — no delta**; binding `write()` pass-through preserves the ordering (pinned §C.1 case 11). |
| D-1 | One poison row blocks the publish loop for later rows | Denial of service | Shared tail loop | M / M | Per-row absorb: every failure branch `continue`s | **Yes** (§A.2 property 2; pinned §C.1 cases 2/3/5). Verified vs the canonical delivered loop (product-ordering `events.py:208-250`). |
| D-2 | Hub outage turns into request failures / retry storms | Denial of service | Tail + hub edge | M / M | Publish failure never fails the request (unchanged); tail adds no retry (layered retry ownership, AGENTS.md §2.4); sweeper `LIMIT 100`/run + quarantine-after-5 unchanged | **Yes** (§NFRs, §G). |
| D-3 | **Concentration**: a semantic bug in the shared tail degrades all ten emitters at once | DoS / integrity | `galaxy_common/outbox.py` | L / **H** | Canonical-form generalization; full error-matrix py-common suite lands **before** any service switches (Phase A); per-service suites as regression nets; one service per commit group; per-row marking transactions preserved (no OCC-shape change) | **Yes** — mitigations concrete and verifiable; accepted (design Risks, first bullet). |
| D-4 | Guard false positives break the build / false negatives let §8.4 regress | DoS (of checks) | Guard heuristic | M / M | SQL-shape heuristic requires SQL-shaped literal content; `UPDATE … SET` tightening removes the simulator false positive (verified: `simulators/inventory/src/inventory_simulator/store.py:141` — `f"UPDATE#{update_id}"`, no whitespace after `UPDATE`); synthetic self-tests + negative demo; tree test fails Phase D on any un-migrated flagged node → 12-group coverage is **self-correcting** | **Yes** (§F.1, §F.3, §E.0). Case-sensitivity residual in §5.2. |
| E-1 | Privilege escalation via request-derived sort field widening a query (IDOR-adjacent exposure) | Elevation of privilege | project-management `_paged_query` | L / **H** (would-be) | `order_by_clause` rejects anything not `identifier [ASC\|DESC]` — `"1=1"` / `"created_at; DROP …"` error at composition time; authZ/Verified Permissions unchanged | **Yes** — the hardening's headline closure (§B semantics 1). Verified: no request-derived caller exists today (`repository.py:242` + literal call sites). |
| E-2 | Mass assignment via TMF PATCH during SQL migration | Elevation of privilege | Patch-UPDATE builders (product-ordering, service-ordering, model-registry) | L / M | `set_fragments` come only from the fixed `_*_PATCHABLE_*_COLUMNS` allow-list dicts + fixed extras; migration preserves the dicts verbatim (pattern (c)) | **Yes** — patchable-column sets unchanged; no new assignable field. |
| — | Callback spoofing · DLQ replay safety · prompt injection · SSRF via registry URLs | (various) | — | — | — | **N/A — unchanged surfaces** (§4). |

## 4. Galaxy-specific checks (AGENTS.md §8.6, proportionate to the delta)

| Check | Applies? | Verdict |
|---|---|---|
| SSRF via registry URLs (allowlist; private/link-local/metadata blocked) | Not this change | **Unchanged.** The tail calls only the env-configured `GALAXY_HUB_PUBLISH_URL`, never user input; no connector/registry/transport edit. |
| Callback spoofing (HMAC/OAuth, replay protection) | Not this change | **Unchanged.** No callback receiver touched; hub boundary validation rules 0–6 untouched. |
| IDOR (PM sees only assigned customers; Verified Permissions) | Not this change | **Unchanged.** No authZ surface, policy or route touched. The nearest adjacent risk — a request-derived sort field widening a query across customer boundaries — is closed by `order_by_clause` (E-1 above). |
| Prompt injection through tool outputs/documents; agent tool overreach | Not this change | **Unchanged.** No agent, MCP tool, Gateway surface or eval set changes; agents observe identical events/API responses. |
| Secrets in durable step results, logs or events | Yes (logs) | **Sound.** Tail logs carry `eventId`/`status`/`error_type` only — never envelope/payload (pinned §C.1 case 12); `RedactionFilter` + `CorrelationFilter` on the shared logger (verified `observability.py:185-189`); `assert_no_secrets` ordering unchanged; no durable-execution step touched. Error messages never echo rejected values (no log-injection vector for a future request-derived value). |
| Mass assignment in TMF PATCH | Adjacent | **Sound.** Migration preserves the fixed patchable-column dicts verbatim (E-2). |
| DLQ replay safety (idempotency) | Adjacent | **Unchanged.** Sweeper, quarantine-after-5, consumer dedupe on `eventId` untouched; the tail deliberately adds no idempotency layer (that would change specified behavior); the conditional mark keeps publisher/sweeper races effect-free. |
| SQL safety §8.4 (parameterized only; no f-string/concat SQL) | **Yes — the point of the change** | **Sound with two minor precisions** (§5.1, §5.2; findings SEC-TM-1, SEC-TM-2). Values stay `%s`-bound everywhere; identifiers fail closed; guard lands last, green on arrival. |
| `cdk-nag` / IAM | Not this change | **N/A.** No `infra/` change; no role or policy delta (design › AWS fit, verified consistent with the no-new-resources claim). |

## 5. Focus analysis

### 5.1 SQL-composition helper soundness — VERDICT: sound, fail-closed

**Identifier surface (`SQL_IDENTIFIER_RE = ^[a-z_][a-z0-9_]*$`).** The pattern is the same
identifier family already enforced platform-wide — verified identical in
`events._TABLE_NAME_RE` (`events.py:52`), the sweeper's `TABLE_NAME_RE`
(`sweeper.py:69`, applied per registry entry at `:173`) and `OutboxWriter.__init__`
(`events.py:270`). Character class `[a-z0-9_]` after a leading `[a-z_]` **excludes every
injection metacharacter**: quotes, spaces, `;`, `-` (so `--`), `*` and `/` (so `/*` and
`*/`), `.`, parentheses, commas, backslashes, non-ASCII. There is no path by which an
identifier can smuggle `;`, `--` or `/*` past the regex — those characters are not in the
allowed set, and the rejection is a full-string match, not a scan. Uppercase, leading
digits, empty string and all hostile test strings are rejected; §C.2 pins exactly those.

**Fail-closed and non-echoing.** `safe_identifier` raises `ValueError` at composition time —
before any SQL text exists — so a rejected value can never reach the DB driver or a DB error
message either. Messages name the helper and the rule, never the value (§B semantics 3):
correct, because a rejected value could be request-derived one day and echoing it into logs
would be log injection (§R-2). `OutboxBinding.__post_init__` validates the table at
construction (§A.1), so a bad registry key fails at import, before any publish — the same
fail-closed moment as today's `OutboxWriter.__init__`. Pinned by §C.1 case 10 and §C.2.

**Clause fragments (`where=`, `set_fragments=`).** Not identifier-validated (they are clause
text) — the dynamic guarantee is structural (the guard rejects any f-string/concat/format/%
construction outside the helper, so a fragment can only ever be a plain literal or module
constant at a call site; verified the current fragment inventory is fixed
`"column = %s"` literals — e.g. integration-hub `_filter_clauses` over
`_SYSTEM_LIST_CONDITIONS`, `repository.py:640-666`). The runtime `;`/`--`/`/*` rejection is
sound defense in depth: it is a substring check over the whole fragment, so the three
statement-terminator/comment-openers cannot be split or smuggled past it, and no current
fragment contains any of them (design §B semantics 2 — verified consistent with every cited
site). Residual note (accepted, non-exploitable): the rejection list does not cover
`$$` (Postgres dollar-quoting) or backslashes — but since fragments are structurally fixed
literals, there is no attacker-reachable input to those characters, and an unpaired `$$`
would yield a DB syntax error (fail closed), not an injection. Not worth widening the
list; recorded here so a future fragment-dynamic change re-opens this row.

**Helpers beyond the ADR list (`count_from`/`insert_into`/`update_from`).** Justified by the
audit — `select_from` cannot express `SELECT COUNT(*)`, `INSERT` or `UPDATE … SET` shapes
(verified against the real statements: identity-access `_AUDIT_COUNT_BASE`, project-management
INSERT lists, model-registry patch UPDATE at `repository.py:238`). `insert_into` generates
placeholders **from the column count** (no user text reaches the placeholder shape);
`limit_offset` appends the literal `" LIMIT %s OFFSET %s"` (values stay bound). Keeping
fragment joining *inside* the statement composers (no standalone `join_fragments`) is the
right call — it removes the `frag + ...` composition path the guard would otherwise have to
 police.

**`order_by_clause`.** The per-term pattern `^[a-z_][a-z0-9_]*( (ASC|DESC))?$` (case-folded)
admits only `[a-z0-9_ ]` plus the two direction words: no comma within a term (so no
multi-expression injection), no `;`, no quotes, no comments. Verified against every real
caller (`repository.py:381,474,849,1070,1112,1399,1507` — all literals incl.
`"generated_at DESC"`). After migration, the one construct a step away from
request-derived (project-management's `ORDER BY {order_by}`, `repository.py:242`) **cannot
compose** a dynamic term at all. Implementation note (non-exploitable, pin in a golden):
"case-folded" leaves open whether an uppercase term (`CREATED_AT DESC`) validates-then-
interpolates as-is or folded — both variants are safe (same character class either way);
the §C.2 goldens should pin which text is emitted.

**Precision finding SEC-TM-1 (minor).** Python's `$` anchor also matches immediately
before a *trailing newline*, so `"product_ordering_outbox\n"` would pass `re.match`. Not
exploitable — a newline is whitespace in SQL and the character class is still identifier-
only, so nothing injectable can hide behind it — and the two pre-existing regexes share the
shape (consistency). But this regex becomes the platform's canonical validator; the strict
fail-closed form is `re.fullmatch` (or `\Z`). Fix is one token in the build; owned by
technical-designer (design pin) / backend-developer (implementation).

**Phase C coverage — the audit-corrected 12 groups reach every dynamic site.** The
prototype AST audit (design §E.0, recorded on m-1569) found 134 flagged nodes across 14
files; the per-file inventory sums to 133 real + 1 simulator false positive — arithmetic
consistent. Coverage: Phase A migrates `events.py`'s INSERT (verified f-string at
`events.py:300`); Phase C's 12 groups cover all twelve service/repository files
(product-catalog → identity-access, including the three audit-found concat-only files:
party-account `repository.py:420`, model-registry `:200,238`, identity-access
`audit_entries.py:116,179,183` — all verified present). Statically-constant concatenation
(`_SELECT_X + " WHERE id = %s"`) is documented outside the guard's contract (§E.1(f)) —
sound: fixed reviewable text, request-uninfluencable. **Self-correcting property:** Phase D
lands last and its tree test fails the build on any flagged node left un-migrated, so a
missed site cannot ship silently. Residual boundary (recorded, SEC-TM-2): the guard flags
node *shapes*, and three shape classes are outside its stated contract (§5.2).

### 5.2 AST guard bypass analysis — VERDICT: bypass-resistant within its stated contract

The design is explicit (HLD Risks; §E.1(f)) that the guard is **regression prevention, not
an un-bypassable sandbox**: the helper's fail-closed runtime validation is the backstop and
code review owns the residual. Tested against that contract:

1. **Case-sensitive heuristic** (`SELECT\b`, `INSERT\s+INTO`, `DELETE\s+FROM`,
   `UPDATE\s+\S+\s+SET`, `ORDER\s+BY`, `WHERE`). A lowercase f-string
   (`f"select {cols} from t"`) evades detection — and, more importantly, so would any
   *new* raw-executor site written in any case the heuristic misses. The rationale is
   sound and evidence-backed (the prototype was run over the tree; mixed-case error-message
   f-strings in service-catalog's repository must not flag). Note the simulator false
   positive would NOT have required case sensitivity (`UPDATE#id` has no whitespace, so
   `UPDATE\s+\S+\s+SET` misses it case-insensitively too) — case sensitivity is purely
   about prose keywords. Accepted residual: this is the documented "determined bypass"
   class; the helper + code review own it.
2. **`UPDATE … SET` tightening.** Verified correct against the actual false-positive site:
   `simulators/inventory/src/inventory_simulator/store.py:141` builds
   `f"UPDATE#{update_id}"` — no whitespace after `UPDATE`, so the tightened rule cannot
   match; genuine `UPDATE t SET …` still matches. No allow-list entry needed, no simulator
   change.
3. **Dynamic-operand concat rule.** `BinOp(+)` is flagged only when an operand is not
   statically resolvable — correct split: statically-constant concatenation is fixed text
   (safe), runtime-determined concatenation is the injection-reachable class (flagged).
   Residual shape (recorded): a **bare** `"".join([...])` call whose operands are dynamic
   and whose literal fragments individually look non-SQL is not one of the flagged node
   kinds (`JoinedStr`, `.format`, `BinOp %`, `BinOp +`). No such site exists today (the
   audit's flagged set contains joins only inside `BinOp`s — e.g.
   `" WHERE " + " AND ".join(...)` — which the `+` rule catches). Optional cheap refinement:
   add dynamic-operand `.join` calls to the flagged kinds. Recorded as SEC-TM-2 (minor).
4. **Scope.** `services/*/src`, `packages/*/src`, `simulators/*/src`; `tests/` excluded
   (correct — hostile fixtures legitimately live there). Excluded trees checked for actual
   SQL: `scripts/` and `agents/` contain no `execute()` calls and no SQL-shaped f-strings
   (verified by grep — the only `DELETE` hits are HTTP status messages like
   `f"DELETE /hub/{id} failed"`, which match no heuristic keyword). The exclusion is safe
   today; the guard's scope is the design's stated contract.
5. **Allow-list integrity.** Exactly two entries, each verified sound in code: the helper
   module (the sanctioned interpolation point) and the event-hub sweeper (its `{table}`
   interpolations are regex-validated per call — `sweeper.py:69,173` — and it is the
   recovery owner, out of scope per m-1483 D1). Widening is a review-visible diff to a
   commented dict; there is no config file to grow silently.
6. **Wiring.** Collected by the bare root `uv run pytest` (`testpaths` includes `tests` —
   verified `pyproject.toml:81`) and `tests/run_all_pytest.py`, hence by `npm run check`.
   No GitHub Actions exists to be bypassed. Python-version trap is called out (guard must
   run under uv/3.13) — good.
7. **Self-tests.** Synthetic positives/negatives + the pure `find_violations(source)`
   seam + the negative demonstration (HLD Phase D exit) make the detector testable without
   touching the tree. The tree test doubles as the Phase C completeness oracle (D-4).

**Conclusion:** within the guard's stated contract (regression prevention for the §8.4
pattern), the heuristic is bypass-resistant for realistic regressions; the accepted bypass
classes (case, bare dynamic join, indirect construction) are documented design positions
with the helper as runtime backstop — proportionate for a showcase-grade hygiene control,
and the design says so honestly rather than overclaiming.

### 5.3 Outbox reliability under extraction — VERDICT: exactly-once-publish semantics preserved

Compared the shared tail spec (§A.2) line-by-line against the canonical delivered tail
(product-ordering `events.py:208-250`, verified):

- **Publish ordering and absorb semantics are a faithful generalization.** Hub error →
  warn + `PublishFailures` + continue; any other exception → warn (`error_type` only) +
  metric + continue; mark in its own `db.transaction` per row (batching explicitly rejected
  — the OCC/race shape is preserved, not "improved"); marking failure → absorb. The loop
  `continue`s on every failure branch: one poison row never blocks later rows (D-1).
- **Byte-identical conditional mark.** `UPDATE <table> SET published_at = now() WHERE id =
  %s AND published_at IS NULL` with `row_id` always a bound parameter and `table` validated
  on every call through `update_from` — textually identical to the ten deleted copies
  (pinned by the §C.2 golden and the ten-table parameterized scenario in §C.3). The two
  injection-style tests (`EVIL`, `hostile`) relocate verbatim and now guard the *shared*
  statement — the hostile row id flows through as a bound param, SQL text unchanged.
- **No event loss.** Every failure mode leaves the row unmarked → the (unchanged) sweeper
  republishes; a `None` publisher skips with the sweeper as the recovery path (service-
  catalog's canonical form, made uniform — the other nine never hit it in production).
- **No harmful duplication.** The only new duplicate window is publish-ok/mark-lost —
  identical to today's tails — and is effect-free because consumers dedupe on `eventId`
  (specified behavior). Adding a dedupe layer here would *change* specified behavior; its
  deliberate absence is correct.
- **Recovery integrity untouched.** Sweeper re-validation (RS-03), quarantine-after-5,
  per-table containment, `LIMIT 100`/run: the refactor does not touch them, so it cannot
  weaken them.
- **Concentration risk (D-3) is mitigated as designed:** the error-matrix suite (§C.1,
  12 cases incl. never-raises full matrix and logs-carry-no-payload) lands in Phase A
  *before* any service switches; per-service suites stay green unchanged as a second net;
  one service per commit group makes any regression attributable; per-group rollback.
- **Convergence deltas are additive, not behavioral:** orchestration gains the
  `PublishFailures` metric (verified missing today — no `PublishFailures` in
  `services/orchestration/src/orchestration/events.py`) — closes a real hub-alarm blind
  spot in the unchanged `Galaxy` namespace; log wording converges with no test asserting
  exact text (design verified); service-catalog's sink-owned binding (§D.10) preserves the
  constructor-injected publisher/provider test seams (verified `events.py:124-135`).
- **Notes (non-findings, behavior-identical):** (a) §A.2 resolves the publisher factory
  *per row* while today's tails resolve once before the loop — unobservable, since every
  delivered `deps.get_publisher()` is a lazily cached module global; (b) "never raises"
  covers publish and marking failures; a *factory* exception would propagate — exactly as
  in today's canonical tails (the factory call sits outside the try there too), so
  behavior is preserved; §C.1 case 8 pins the seam.

### 5.4 Behavior / contract preservation (skip_specs) — CONFIRMED

- `skip_specs: true` in `.openspec.yaml` (verified); proposal records the justification
  (no spec text mandates the duplication; existing outbox/recovery/dedupe specs stay true).
- No contract file, envelope shape, TMF event type name, schema, IAM, env-var or infra
  change (design › Detailed design scope note; HLD › Integration; all consistent with the
  code state verified here).
- The single observable delta is the additive orchestration `PublishFailures` metric —
  additive observability closing a blind spot, not a behavior change (design §G.1).
- The generated SQL text is pinned byte-identical per Phase C group by captured-text golden
  assertions (§E.3) — the strongest available behavior-preservation proof for a
  text-preserving migration.

## 6. Findings

| ID | Severity | Owner | Summary |
|---|---|---|---|
| SEC-TM-1 | minor | technical-designer (pin) / backend-developer (build) | `SQL_IDENTIFIER_RE` uses `$`, which also matches before a trailing newline. Not exploitable (newline = SQL whitespace; character class still identifier-only), but this regex becomes the platform's canonical validator — pin `re.fullmatch` (or `\Z`) in §B and the §C.2 tests. |
| SEC-TM-2 | minor | technical-designer | Record the guard's accepted bypass residual (case sensitivity; bare dynamic `.join`; indirect construction — all outside the stated regression-prevention contract, helper is the backstop). Optional cheap refinement: add dynamic-operand `.join` calls to the flagged node kinds. |

Neither finding is a missing required mitigation; both are precision improvements on an
otherwise sound design. No blocker or major.

## 7. Threat-model mitigation verification (design claim → verified?)

| Design security claim | Verified |
|---|---|
| Identifier family identical to `events._TABLE_NAME_RE` / sweeper `TABLE_NAME_RE` | **Yes** — `events.py:52`, `sweeper.py:69`, both `^[a-z_][a-z0-9_]*$` |
| Identifiers fail closed at composition, before SQL text exists; values `%s`-bound | **Yes** — §B semantics 1; byte-identical text + bound params pinned (§E.3, §C.2) |
| Fragments fixed literals + `;`/`--`/`/*` rejection; no current fragment contains them | **Yes** — cited sites are fixed condition dicts (e.g. `integration_hub/repository.py:640-666`) |
| Error messages never echo rejected values; tail logs payload-free | **Yes** — §B semantics 3, §A.2 property 4, pinned §C.1 cases 10/12 |
| project-management `order_by` is the one near-injection construct; callers are literals today; post-migration dynamic terms cannot compose | **Yes** — `repository.py:242` + literal call sites `:381,474,849,1070,1112,1399,1507` |
| Guard heuristic removes the simulator `UPDATE#` false positive | **Yes** — `simulators/inventory/src/inventory_simulator/store.py:141` |
| Phase C (12 groups) + Phase A reach every flagged node; tree test is self-correcting | **Yes** — §E.0 inventory arithmetic consistent; spot-verified party-account `:420`, model-registry `:200,238`, identity-access `:116,179,183`, integration-hub `:648,666` |
| Allow-list = 2 entries; sweeper interpolations regex-validated | **Yes** — `sweeper.py:69,173` |
| Guard collected by root `uv run pytest` / `npm run check` | **Yes** — `pyproject.toml:81` `testpaths` includes `tests`; `tests/run_all_pytest.py` present |
| Orchestration tail omits `PublishFailures` today (convergence closes a blind spot) | **Yes** — no `PublishFailures` in `services/orchestration/src/orchestration/events.py`; other nine emit (e.g. product-ordering `events.py:228,235`) |
| `assert_no_secrets` runs before any row write, preserved through the binding pass-through | **Yes** — `events.py:291`; §A.1/§C.1 case 11 |
| Shared logger runs `CorrelationFilter` + `RedactionFilter` | **Yes** — `observability.py:28,185-189` |
| service-catalog sink takes publisher/provider as constructor params (sink-owned binding preserves seams) | **Yes** — `events.py:124-135` |
| No SSRF/egress delta (tail calls only env-configured hub URL) | **Yes** — design › Security/Integration; no transport change |
| Sweeper / quarantine / consumer dedupe untouched (replay + DLQ safety unchanged) | **Yes** — m-1483 D1; no code path in scope |

## 8. Verdict

**PASS.** The SQL hardening is **sound and fail-closed** on the injection-reachable
surface: identifiers pass a platform-consistent, character-class-complete regex before any
SQL text exists; fragments are structurally fixed and additionally screened; error paths
leak nothing. The AST guard is **bypass-resistant within its stated contract** (regression
prevention, not a sandbox) — the accepted bypass classes are documented design positions
with the helper as runtime backstop, and the tree test makes the 12-group Phase C coverage
self-correcting. The shared outbox tail **preserves exactly-once-publish semantics**
(at-least-once + consumer dedupe + conditional mark + unchanged sweeper recovery) with the
concentration risk mitigated by a pre-migration error-matrix suite and per-service commit
groups. `skip_specs` behavior preservation is confirmed; the only observable delta is the
additive orchestration metric. Two minor precision findings (SEC-TM-1, SEC-TM-2) ride as
follow-ups; no blocker or major → no CHANGES_REQUESTED.
