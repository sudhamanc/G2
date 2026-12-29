# Demo and release notes: refactor-shared-outbox-sweeper

**Roadmap #25 — an internal hygiene refactor** (`docs/roadmap/full-platform.md`
row 25). Nothing a customer sees changes: every API contract, event envelope,
TMF event type name, database schema, UI, agent, MCP tool and simulator outcome
is preserved. What changes is *where the plumbing lives*:

1. the post-commit **outbox publish tail** — re-implemented (and drifted) in
   ten emitters — moves into one shared `galaxy_common.outbox` implementation
   (ADR-0032);
2. **SQL statement composition** moves onto validated helpers in
   `galaxy_common.db` (ADR-0033), and a repository AST guard enforces AGENTS.md
   §8.4 against f-string or concatenation-built SQL going forward.

The act below is ~5 minutes: place an order, watch its state-change event flow
through the outbox → shared-tail publish → listener queue, reproduce the
unpublished-row state and watch the unchanged sweeper republish the same event
id, then show the SQL-safety proof offline (validating helper, byte-identical
goldens, guard).

---

## Release notes

### Shared outbox publish tail in `galaxy_common` (ADR-0032)

- New module `packages/py-common/src/galaxy_common/outbox.py`:
  `OutboxBinding(table, publisher, provider_default=None)` (frozen dataclass)
  with `write()` (pass-through to the owned `OutboxWriter`) and
  `publish(rows, *, provider=None)` — the canonical per-row post-commit tail:
  publish each committed outbox row after the transaction commits, in write
  order, through the hub publish boundary; conditionally mark it published
  only after a successful publish (own `db.transaction` per row); on any
  failure absorb, log and (for publish failures) metric so the scheduled
  sweeper recovers the row. Plus the shared conditional mark
  `mark_outbox_published(conn, row_id, table)`, composed through the validated
  SQL helper (`UPDATE <table> SET published_at = now() WHERE id = %s AND
  published_at IS NULL`).
- The ten emitters switch to it and delete their local implementations:
  **product-ordering, service-ordering, orchestration, inventory-sync,
  party-account, billing-bridge, project-management, product-catalog,
  service-catalog, model-registry**. Each keeps its `OUTBOX_TABLE` constant and
  a module-level `OUTBOX = OutboxBinding(table=OUTBOX_TABLE,
  publisher=deps.get_publisher)`; `publish_rows` / `publish_state_change` stay
  as signature-identical shims (no call site changed). Repository
  `mark_outbox_published` copies and their constants are deleted from all ten
  services; the duplicated conditional-mark scenarios (12 call sites across
  the ten services) — including the two injection-style cases (service-catalog
  `EVIL`, orchestration `hostile`) — moved verbatim to
  `packages/py-common/tests/test_common_outbox.py` and now guard the shared
  statement once.
- Deviant shapes preserved: product-catalog's single-row
  `publish_state_change` delegates to `publish([row])`; model-registry's
  `GALAXY_OUTBOX_TABLE` env resolution (`outbox_table()`, import time) is
  unchanged; service-catalog's `OutboxSink` owns a binding built from its
  constructor-injected publisher/provider seams (no module-level binding), and
  its two module-level single-row publishers build a per-call binding from the
  live `deps` seams.
- **Integration-hub is SQL-composition-only**: its appointment-notification
  ingress publishes outside the shared tail and keeps its delivered retryable
  `503` contract on publish failure (acceptance stands; the sweeper recovers
  the row; no `PublishFailures` metric). It uses the shared
  `mark_outbox_published` for the conditional mark.
- **No change** to the event-hub recovery sweeper, the hub publish boundary,
  `event_sweep_state`, envelopes, TMF event type names, table schema or the
  `GALAXY_OUTBOX_TABLES` registry. The notifications service publishes and
  recovers through the same tail (delivered in parallel).

### Two deliberate additive-observability convergences (design §G)

1. **Orchestration now emits the `PublishFailures` metric** (Count 1, namespace
   `Galaxy`) like the other nine emitters — closing a real blind spot for the
   hub's existing alarm, which watches that metric. No infrastructure change:
   the shared module's metric lands in the same namespace. Pinned by a
   regression test in `services/orchestration/tests/test_events.py`.
2. **Tail warning-log wording unifies** across the ten emitters (content rules
   unchanged: `eventId` plus error `status` or `error_type` only — never the
   envelope or payload; `CorrelationFilter` stamps `correlation_id` and
   `RedactionFilter` applies). No test asserted exact tail log text.

These two are the only observable deltas. **BREAKING: none.**

### Shared outbox-table wiring

- Per-component outbox-table name resolution and `OutboxWriter` wiring are
  centralized in `OutboxBinding`: the binding validates the table fail-closed
  at construction (`safe_identifier`) and owns the single writer. Table names
  are unchanged and stay exactly the `GALAXY_OUTBOX_TABLES` registry the
  platform sweeper iterates. The binding exposes `write()`; per-service write
  helpers keep their existing `OutboxWriter(table=OUTBOX_TABLE).write(...)`
  calls (design §A.1 / Open Question 2 — cosmetic, behavior-identical).
- No outbox table schema change.

### Safe SQL composition in `galaxy_common.db` (ADR-0033)

- Validated composition helpers added to `galaxy_common/db.py`: the identifier
  family `SQL_IDENTIFIER_RE` (`[a-z_][a-z0-9_]*`, matched with
  `re.Pattern.fullmatch` — never a `$` anchor; exported from
  `galaxy_common.db` only), plus `safe_identifier`, `column_list`,
  `order_by_clause`, `select_from`, `count_from`, `insert_into`, `update_from`,
  `delete_from` and `insert_select_if_absent` (re-exported from `galaxy_common`).
  Every identifier is validated fail-closed
  (`ValueError`, the rejected value is never echoed); WHERE/SET/fold fragments
  are fixed literals joined inside the helpers and rejected if they contain
  `;`, `--` or `/*`; values stay `%s`-bound.
- Statements migrated onto the helpers (generated SQL byte-identical to the
  pre-migration text, pinned by `# composed-statement goldens` per repository):
  the **twelve repository groups** — product-catalog, product-ordering,
  service-ordering, orchestration, inventory-sync, billing-bridge,
  service-catalog, integration-hub, project-management, party-account,
  model-registry and identity-access — plus the 2026-12-26 re-audit residuals:
  product-catalog `reference_data.py`/`promotions.py`, product-ordering
  `audit.py`, service-catalog `reference_data.py`/`promotions.py`,
  project-management `domain/assignment.py`/`domain/checklists.py`,
  `galaxy_common/audit.py` and notifications `repository.py`.
  Project-management's `_paged_query` no longer interpolates `ORDER BY
  {order_by}` — a dynamic sort term cannot compose at all.
- Statically-constant concatenation (`_SELECT_X + " WHERE id = %s"`) is **not**
  migrated and **not** flagged (design §E.1(f)); the LIMIT-only tail on
  `upcoming_appointments` and inventory-sync scans is an accepted fixed-literal
  form (design §E.1(g)). `OutboxWriter`'s own INSERT also composes through
  `insert_into` (no public-surface change).
- **Repository guard — `tests/repo/test_no_fstring_sql.py` (test-stage tasks
  4.1–4.3; 8 tests passing).** A pytest
  AST check (`find_violations(source)`) over `services/*/src`,
  `packages/*/src`, `simulators/*/src` (`tests/` excluded) that fails on
  SQL-shaped f-strings, `.format()`, `%`-formatting, runtime-determined `+`
  chains and dynamic-operand `.join` calls. The allow-list has exactly two
  commented entries — `packages/py-common/src/galaxy_common/db.py` and
  `services/event-hub/src/event_hub/sweeper.py` (`{table}` interpolations,
  regex-validated per call; recovery owner, out of scope) — and widening it is
  a review-visible diff. Stated boundary (SEC-TM-2): accepted residual classes
  are lowercase SQL in f-strings, a bare dynamic `.join` whose literal
  fragments individually look non-SQL, and indirect (getattr-style)
  construction; the helper's fail-closed runtime validation is the backstop and
  review owns the residual. The guard is regression prevention, not a sandbox,
  and is collected by the root `uv run pytest` / `npm run check`.

### Not changed

No API contract (`contracts/openapi/**`), no event contract
(`contracts/asyncapi/**`), no event envelope or TMF event type name, no
database schema or migration, no UI, agent, MCP tool or simulator, and no
`infra/` change (`GALAXY_OUTBOX_TABLES`, `GALAXY_OUTBOX_TABLE`,
`GALAXY_HUB_PUBLISH_URL`, `POWERTOOLS_METRICS_NAMESPACE` wiring stay as
deployed). Documentation: `packages/py-common/README.md` documents the shared
tail, the publish-tail contract and the SQL-composition guard; the `py-common`
spec delta (`openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/specs/py-common/spec.md`,
5 requirements / 16 scenarios) syncs into `openspec/specs/py-common/spec.md` at
archive (board decision m-2886).

---

## Setup (before the demo)

- The touched stacks are deployed to `dev` with this change's code (the
  human-executed operator gate in `openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/tasks.md`
  §7 — `stages.deploy` is false, so there is no factory deploy task). The demo
  uses these already-deployed stacks: Foundation, Identity, EventHub,
  ProductCatalog, CpqSimulator, ProductOrdering (the shared library change
  ships inside the service Lambdas; no new stack or resource).
- `infra/cdk-outputs.dev.json` carries the outputs read below (`ApiEndpoint`
  for ProductCatalog, CpqSimulator and ProductOrdering; `EventHubApiUrl` and
  `DemoPublisherFunctionName` for EventHub; `DsqlClusterEndpoint` for
  Foundation; `UserPoolClientId` for Identity).
- AWS credentials for the AWS-side steps (`aws sqs`, `aws dynamodb`,
  `aws cognito-idp`, `aws secretsmanager`):
  `aws sts get-caller-identity --profile aws-toolkit`.

```bash
PO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProductOrdering']['ApiEndpoint'].rstrip('/'))")
HUB_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-EventHub']['EventHubApiUrl'].rstrip('/'))")
SIM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-CpqSimulator']['ApiEndpoint'].rstrip('/'))")
CATALOG_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProductCatalog']['ApiEndpoint'].rstrip('/'))")
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
SIM_BASE="$SIM_URL/_sim/cpq"
CATALOG_BASE="$CATALOG_URL/tmf-api/productCatalogManagement/v5"
```

- An operator access token (`ADMIN_TOKEN`) — the delivered `galaxy-admin` user
  (the `adminFullAccess` blanket permit covers catalog writes, order commands
  and hub operations; the runbook token pattern):

```bash
WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
ADMIN_PASSWORD=$(aws secretsmanager get-secret-value \
  --secret-id galaxy/dev/identity/admin-user-password \
  --query SecretString --output text --profile aws-toolkit --region us-east-2)
ADMIN_TOKEN=$(aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH --client-id "$WEB_CLIENT_ID" \
  --auth-parameters USERNAME=galaxy-admin,PASSWORD="$ADMIN_PASSWORD" \
  --query AuthenticationResult.AccessToken --output text \
  --profile aws-toolkit --region us-east-2)
```

- Seed a fresh **active** catalog version the order cites, point the CPQ
  simulator's happy template at it, and point the simulator at product-ordering
  (the exact commands of `docs/demo/add-product-ordering.md` › Setup, condensed):

```bash
FAMILY="OTT Security + DIA Bundle (refactor-$(date +%s))"
SPEC=$(curl -s -X POST "$CATALOG_BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: refactor-demo-seed-$(uuidgen)" \
  -d "{
    \"name\": \"OTT Security + DIA Bundle\",
    \"familyName\": \"$FAMILY\",
    \"description\": \"Refactor demo seed — the order-intake validation source.\",
    \"characteristics\": [
      {\"name\": \"bandwidthMbps\", \"valueType\": \"integer\", \"required\": true,
       \"cardinality\": {\"min\": 1, \"max\": 1},
       \"constraints\": {\"minValue\": 10, \"maxValue\": 1000}},
      {\"name\": \"ottSecurity\", \"valueType\": \"boolean\", \"required\": true,
       \"cardinality\": {\"min\": 1, \"max\": 1}}
    ]
  }")
SPEC_ID=$(printf '%s' "$SPEC" | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])")
curl -s -X PATCH "$CATALOG_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "test"}' >/dev/null
curl -s -X PATCH "$CATALOG_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "active"}' >/dev/null
VERSION_ID=$SPEC_ID

aws dynamodb update-item --table-name cpq-simulator-state \
  --key '{"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}' \
  --update-expression 'SET productOrder.productOrderItem[0].product.productSpecification.id = :vid' \
  --expression-attribute-values "{\":vid\": {\"S\": \"$VERSION_ID\"}}" \
  --profile aws-toolkit --region us-east-2

curl -s -X PUT "$SIM_BASE/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"targetUrl\": \"$PO_URL\"}"
```

- **A hub listener** for the product-ordering events (TMF688 `POST /hub`;
  register with `component=` — the `eventType=` query can miss events on the
  free plan, board m-0082). The hub provisions queue
  `galaxy-eventhub-ordering-demo` + DLQ + bus rule:

```bash
curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"callback": "sqs:ordering-demo",
       "query": "component=product-ordering"}'
```

**Expected:** `201` with the subscription resource (a `409` means the
registration from an earlier run is already active — reuse it).

- Shell shorthand for the steps below (queue URL + DSQL admin access for the
  two outbox-row queries, the `add-appointment-flowback` demo pattern):

```bash
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-ordering-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)

export GALAXY_DSQL_HOST=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Foundation']['DsqlClusterEndpoint'])")
export GALAXY_DSQL_REGION=us-east-2 GALAXY_DSQL_USER=admin

poll_queue() {
  aws sqs receive-message --queue-url "$QUEUE_URL" \
    --max-number-of-messages 10 --wait-time-seconds 20 \
    --profile aws-toolkit --region us-east-2 \
    --query 'Messages[].Body' --output json \
  | python3 -c "
import json, sys
for body in (json.load(sys.stdin) or []):
    env = json.loads(body)['detail']
    print(env['id'], env['type'], env['source'], env['subject'],
          'orderid=' + str(env.get('orderid')),
          'corr=' + str(env.get('correlationid')))
"
}
```

---

## Steps and expected results

### 1. Place an order (1:00)

Submit the three-site order through the CPQ simulator (sync channel):

```bash
curl -si -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: refactor-demo-happy-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** `201` with the submission record: `status: "completed"`,
`responseStatus: 201`, `orderId: <ORDER_ID>`. Read the order back:

```bash
ORDER_ID=<orderId from the record>
curl -s "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -12
```

**Expected:** `@type: "ProductOrder"`, the three places, the item citing the
seeded active version, `state: "acknowledged"` on acceptance (later states as
the walking skeleton runs its plan are fine). Talking point: the state change
and its `product_ordering_outbox` row committed in **one DSQL transaction**;
what happens next is the shared post-commit tail.

### 2. The state-change event — outbox → shared-tail publish → hub → queue (0:45)

Receive the event from the listener queue:

```bash
poll_queue
```

**Expected:** one line of this shape (the envelope `id` is the first field):

```
<EVENT_ID> galaxy.product-ordering.ProductOrderCreateEvent urn:galaxy:product-ordering <ORDER_ID> orderid=<ORDER_ID> corr=<correlation-id>
```

The envelope `id` is `data.eventId` and equals the outbox row id — one id for
the record, the envelope and the payload. (Later
`ProductOrderStateChangeEvent`s from the running skeleton may also appear;
identify this order's event by `EVENT_ID`.)

```bash
EVENT_ID=<the first field of the line above>
```

Now prove the **conditional mark** the shared tail ran in its own transaction:

```bash
uv run python - "$EVENT_ID" <<'PY'
import sys
from galaxy_common import db

def work(conn):
    return conn.execute(
        "SELECT id, published_at FROM product_ordering_outbox WHERE id = %s",
        (sys.argv[1],),
    )

for row in db.transaction(work):
    print("outbox row:", row[0], "published_at:", row[1])
PY
```

**Expected:** `outbox row: <EVENT_ID> published_at: 2026-…` — the row carries
its published marker, set by the shared `mark_outbox_published` after the hub
publish succeeded. Talking point: both steps (the publish and the mark) now
come from `galaxy_common.outbox`, the same implementation all ten shared-tail
emitters use; the envelope, type name and correlation extensions are exactly
what the unchanged contracts specify.

### 3. Sweeper recovery — the same event id comes back (1:15 + wait)

Reproduce the state a failed immediate publish (or a failed mark) leaves:
the outbox row unpublished. The sweeper only picks rows older than the bounded
delay (`GALAXY_OUTBOX_SWEEP_DELAY_SECONDS`, default 60 s), so the demo
back-dates `created_at` to make the row eligible on the next minute tick:

```bash
uv run python - "$EVENT_ID" <<'PY'
import sys
from datetime import UTC, datetime, timedelta
from galaxy_common import db

def work(conn):
    conn.execute(
        "UPDATE product_ordering_outbox "
        "SET published_at = NULL, created_at = %s WHERE id = %s",
        (datetime.now(UTC) - timedelta(minutes=5), sys.argv[1]),
    )

db.transaction(work)
print("reset: row unpublished and back-dated 5 minutes (eligible on the next sweep)")
PY
```

**Expected:** `reset: row unpublished and back-dated 5 minutes (eligible on the
next sweep)`. Now wait for the scheduled sweeper (`rate(1 minute)`) and poll
the listener queue — the unchanged event-hub sweeper republishes the row:

```bash
for i in $(seq 1 12); do
  sleep 10
  poll_queue | grep "$EVENT_ID" && break
done
```

**Expected:** the same `<EVENT_ID>` arrives again (the republished copy — same
envelope, same `type`, same `subject`; the copy received earlier may reappear
too once the queue's visibility timeout passes — either way the id is the
same). Re-run the step-2 query and see the sweeper's own conditional mark set
it again:

```bash
uv run python - "$EVENT_ID" <<'PY'
import sys
from galaxy_common import db

def work(conn):
    return conn.execute(
        "SELECT id, published_at FROM product_ordering_outbox WHERE id = %s",
        (sys.argv[1],),
    )

for row in db.transaction(work):
    print("outbox row:", row[0], "published_at:", row[1])
PY
```

**Expected:** `published_at` is non-null again. Talking point: delivery is
at-least-once — the republished event carries the **same event id**, so
consumers dedupe on `eventId` and apply it at most once; the tail adds no
dedupe layer of its own, and the conditional mark makes a publisher/sweeper
race leave a single published marker. In production a hub publish failure
leaves the row unpublished with no operator action: the tail logs a warning
with `eventId` + `status`/`error_type`, increments the `PublishFailures`
metric (in the `Galaxy` namespace), and the next sweep recovers. (A no-DSQL
alternative for this leg is the event-hub demo publisher's `sweeper-demo`
mode — `uv run --with boto3 python scripts/demo-event-hub.py` — which proves
the same unchanged sweeper path with a `demo_outbox` event.)

### 4. SQL safety — every statement composed by the validating helper (0:45)

Offline, from the repository root (`uv sync` done).

**(a) The helper rejects a hostile sort term before any SQL text exists:**

```bash
uv run python - <<'PY'
from galaxy_common.db import order_by_clause
try:
    order_by_clause("created_at; DROP TABLE x")
except ValueError as exc:
    print("rejected:", exc)
PY
```

**Expected:** `rejected: invalid ORDER BY term (identifier with optional
ASC/DESC)` — fail closed, and the rejected value is **not** echoed into the
message (no log injection). The same happens for any identifier outside the
`[a-z_][a-z0-9_]*` family matched with `re.fullmatch` — uppercase, leading
digits, dots, quotes, `;`, `--`, `/*`, empty string, a trailing newline.

**(b) The shared mark is composed by the helper — byte-identical to the ten
deleted copies:**

```bash
uv run python - <<'PY'
from galaxy_common.db import update_from
print(update_from(
    "product_ordering_outbox",
    set_fragments=("published_at = now()",),
    where=("id = %s", "published_at IS NULL"),
))
PY
```

**Expected:** `UPDATE product_ordering_outbox SET published_at = now() WHERE
id = %s AND published_at IS NULL`.

**(c) Byte-identical goldens and the canonical tail contract:**

```bash
uv run pytest packages/py-common/tests/test_common_outbox.py \
  packages/py-common/tests/test_sql_composition.py -q      # 151 passed

uv run pytest services/product-ordering/tests/test_product_ordering_repository.py \
  services/project-management/tests/test_repository.py -q   # 69 passed
```

**Expected:** both commands green — the 12-case publish-tail error matrix plus
the relocated conditional-mark scenarios (`test_common_outbox.py`), the helper
acceptance/rejection set with the trailing-newline and fragment cases
(`test_sql_composition.py`), and each migrated repository's
`# composed-statement goldens` asserting the generated SQL is byte-identical to
the captured pre-migration text.

**(d) The repository guard — `tests/repo/test_no_fstring_sql.py`:**

```bash
uv run pytest tests/repo -q
```

**Expected:** `8 passed` — the detector self-tests plus the tree test, which
reports zero violations. Reintroducing one f-string-built SQL under
`services/<component>/src/` makes the tree test fail with
`path:line [kind] snippet` and the remediation pointer (compose via the
`galaxy_common.db` helpers, or allow-list with rationale + review); task 4.3
records that negative demonstration in the change's test report
(`openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/factory/test-report.md`).
Talking point: the guard's allow-list is exactly two commented entries — the
helper module itself and the event-hub sweeper (its `{table}` interpolations
are regex-validated and the sweeper is the recovery owner, out of scope); the
accepted residual classes (lowercase SQL, bare dynamic `.join`, indirect
construction) are documented, with the helper's fail-closed validation as the
runtime backstop.

**(e) The cross-component tail contract —
`tests/integration/test_shared_outbox_tail_contract.py`:**

```bash
uv run pytest tests/integration/test_shared_outbox_tail_contract.py -q   # 7 passed
```

**Expected:** `7 passed` — the local in-process suite (no cloud calls) pinning
the two-emitter `503` parity (same `PublishFailures` count, `eventId`/`status`
warnings, rows left unpublished), the tail → sweeper republish chain with the
sweeper's conditional mark, the publisher/sweeper race leaving a single
published marker, and consumer dedupe on the same event id (republished event
applied at most once).

---

## Talking points

- **TMF standards:** nothing on the contract surface changes — no OpenAPI or
  AsyncAPI delta, the same CloudEvents 1.0 envelopes, the same TMF event type
  names (`ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`, …) and the
  same `correlationid`/`orderid` extensions. The refactor is invisible to TMF
  consumers.
- **One recovery contract, structurally:** ten near-identical publish tails
  became one shared implementation — publish after commit in write order,
  conditional mark only on success, failures absorbed (never failing the
  command), warning + `PublishFailures` on publish failure, the unchanged
  event-hub sweeper as the single recovery path, consumer dedupe on `eventId`.
  Drift between components is now impossible, not merely unlikely.
- **Catalog-driven orchestration and sync/async untouched:** no handler,
  durable execution, plan coordinator, connector, mapping, simulator, UI,
  agent or MCP tool changes; the ~25 production `publish_rows` call sites keep
  their signatures, and every migrated repository statement generates
  byte-identical SQL (pinned by goldens).
- **SQL safety by construction:** values were already `%s`-bound; the gap was
  the f-string *shape*. Every statement that interpolates an identifier is
  now composed by a validating helper that fails closed before SQL text
  exists, a dynamic sort term cannot compose at all, and the pytest guard
  keeps AGENTS.md §8.4 regression-proof. The guard is stated honestly as
  regression prevention (not a sandbox) with the helper as runtime backstop.
- **Additive observability:** orchestration now emits the platform-standard
  `PublishFailures` metric (closing the hub alarm's blind spot with no infra
  change), and tail warning-log wording is unified — log content rules
  unchanged (event id and error status/type only, never the payload).
- **Zero cost / zero infrastructure delta:** no new resources, tables, queues,
  environment variables or `infra/` change (the operator gate's pre-release
  check confirms `cdk synth` is an empty diff; tasks §7).

---

## Follow-ups (recorded, not part of this change)

1. **Migrate the event-hub sweeper's two `{table}` interpolations to the
   validated helper.** The sweeper is the recovery owner and out of scope here
   (board m-1483 D1); it sits on the guard allow-list with a rationale. Doing
   it would shrink the allow-list to the helper module alone. Pointers:
   `openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/design.md` › Open
   Questions item 1; `docs/adr/0033-validated-sql-composition-and-fstring-sql-guard.md`
   › Alternatives; `tasks.md` › Global constraints (allow-list policy).
2. **Normalize statically-constant concatenation to helper calls.**
   `_SELECT_X + " WHERE id = %s"`-style sites (module constant + plain literal)
   are fixed, reviewable text — not migrated and not flagged in this change.
   Pointers: `design.md` › Detailed design §E.1(f).
3. **Per-component `m2m.py` token-provider dedupe.** Each component has a
   distinct M2M client, audience and secret path (ADR-0003), so it is a
   recorded follow-up rather than folded into this refactor. Pointers:
   `proposal.md` › Out of scope; `design.md` › D-H6; board decision m-1483 D4;
   `docs/adr/0003-per-component-m2m-publisher-identity.md`.
4. **The `CHANGELOG.md` entry itself.** Roadmap row 25
   (`docs/roadmap/full-platform.md`) has no `Writes` reservation, so the
   factory task validator rejects `CHANGELOG.md` as a task target; this
   release-notes section is the authoritative text and the entry is a
   coordinator follow-up. Pointers: `tasks.md` › Workflow follow-up; board
   challenge m-3008 and decision m-3009 item 4; board decision m-2886
   (spec-delta archive).

---

## Cleanup (after the demo)

None required for the row reset — the sweeper re-marks the row as part of the
demo itself, and the listener queue is re-runnable. Optional: unregister the
listener (`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>` with an
operator token — the hub deletes its own queue). Full environment teardown:
`docs/runbooks/deploy-dev.md` §5.

---

*Status note. Delivered and verified: the build (`galaxy_common.outbox`
`OutboxBinding` and `mark_outbox_published`, all four phases' build tasks
1.1–3.12 and the re-audit residuals 8.1–8.5, with the ten emitter migrations
and the SQL goldens green) and the test stage — the repository guard
`tests/repo/test_no_fstring_sql.py` (tasks 4.1–4.3; 8 tests passing; allow-list
exactly the helper module and the event-hub sweeper), the cross-component
suite `tests/integration/test_shared_outbox_tail_contract.py` (task 5.3;
7 tests passing) and the spec-scenario traceability matrix in
`openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/factory/test-report.md`.
**Still not claimable:** the human-operated dev release and smoke checks
(tasks §7; `stages.deploy: false`), reported separately from the delivered
behavior above.*
