# Threat model — allow-retired-versions-for-lifecycle-orders (#28)

- **Mode:** threat-model (post-LLD). Reviewer: `security-reviewer`. Date: 2026-12-14.
- **Proportionality note:** this is a surgical change — one domain predicate
  (`domain.validate_item_version`) refined at its single existing call site.
  No new endpoints, events, resources, Lambdas, auth, secrets or outbound
  calls. The model is scoped to the delta; the platform-wide baseline is the
  delivered product-ordering/product-catalog threat models.
- **Inputs reviewed:** `proposal.md`; both spec deltas; `design.md` (HLD +
  LLD §1–§13); board m-1467 (requirements decision), m-1568 (LLD decision),
  m-1504 (HLD adoption), m-1476 (archive order). Delivered code verified
  against the LLD's claims: `domain.validate_item_version`
  (`domain.py:372-407`), accept loop step 5 (`accept.py:293-329`), revision
  guard (`accept.py:276-291`), contract edits
  (`contracts/openapi/product-ordering.yaml` — descriptions + one additive
  example only), catalog read posture (`product-catalog.yaml` — reads
  auth-only, "the catalog is global").

---

## 1. Assets and data classification

| Asset | Classification | Notes |
|---|---|---|
| Catalog definitions, incl. retired versions | Internal reference data | Readable by **any authenticated caller** in any state (delivered contract: "the catalog is global"); no PII; `retired` is terminal/immutable |
| Order payloads | Customer-adjacent | `relatedParty`, `billingAccount`, site refs, product characteristics — classification unchanged by this change; the rule adds no data shape |
| Item `action` field | **Sender-asserted semantics** | Not verified server-side against the installed base until roadmap #11. This is the trust anchor the primary focus analyzes (§6) |
| Credentials | M2M Cognito JWT, SQS IAM, idempotency keys | All delivered; nothing new in scope; no secret is read, written, logged or echoed by the rule |
| 400 rejection body | Caller's own data + catalog state | Item label, version id and action are the **caller's own input**; lifecycle state is readable by that same caller via the auth-only catalog read (§4 TM-5) |
| Seed data | Public deterministic UUIDv5 ids | No secret content; seeds are data, not runtime logic |

## 2. Trust boundaries and entry points (delta only)

- **Inbound (unchanged, shared):** `POST /productOrder` sync REST (Cognito M2M
  JWT + fail-closed Cedar `manageProductOrder`) and the IAM-only SQS intake
  queue — one idempotent handler, `accept_product_order`. Revision creates are
  creates on the same operation. **No new endpoint or channel exists.**
- **Change point:** `domain.validate_item_version`, single call site
  `accept.py` step 5 (all-items-before-any-write loop). The `action` it
  receives is the boundary-validated Pydantic `Literal["add","modify","delete","noChange"]`
  (`ItemCreate.action`), mirrored by the DSQL `CHECK` on
  `product_order_item.action`.
- **Outbound (unchanged):** catalog `GET /productSpecification/{id}` on
  product-ordering's own M2M token (fixed configured URL); outbox →
  EventBridge with the existing event types only.
- **Not present in this change:** callbacks/webhooks, integration-hub
  outbound calls, simulators' new runtime surface (seeded data only), agents
  and MCP tools, UIs, AppSync channels.

## 3. STRIDE table

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| TM-1 | **Spoofing:** sender asserts `action=modify`/`delete` on a genuinely new-sale item to obtain a retired version and bypass the new-sales block | `action` field → `validate_item_version` | Low / Low-Med | Server-side installed-base validation that a modify/delete item maps to a live installed-base service — **roadmap #11**, explicitly out of scope here. Interim: authorized senders only, human-decided trust model, post-hoc detectability (usage rows + stored `action`) | **Partially** — HLD › Security asserts the relaxation "grants no principal anything new" (true of the principal set) but does not analyze action-semantics trust. Recorded as residual risk **R-1** (§6); board red-flag **m-1577** to factory |
| TM-2 | **Tampering:** steer the rule with an unvalidated/malformed action value (case variants, injection payloads, unknown enum members) | create-payload boundary | Low / Low | Closed typed validation at the boundary so unknown values never reach the predicate | **Yes** — LLD §1/§9: required `Literal` enum (Pydantic v2) + DSQL `CHECK`; unknown action rejected before the rule (verified: `ItemCreate.action`) |
| TM-3 | **Tampering (TOCTOU/staleness):** version retires after the catalog read (or within the TTL cache window) and a new-sale item is accepted citing what is now `retired` | `CatalogClient` TTL cache | Low / Low | Bounded acceptance window; either invalidate on `ProductSpecificationStateChangeEvent` (adds an event consumer this proposal excludes) or accept | **Yes** — HLD D4 + Risks: accepted, bounded by the short TTL, mirror-image of the delivered activation posture |
| TM-4 | **Repudiation:** an acceptance citing a retired version cannot be attributed or reconstructed later | accepted order + events | Low / Med | Persist the claim (item `action`, version ref) and the usage seam; log rejections | **Yes** (platform) — `product_order_item.action` + `product_spec_usage` rows written at acceptance (LLD §3); rejections logged `outcome=rejected-permanent` (LLD §11); delivered audit trail |
| TM-5 | **Information disclosure:** the 400 message leaks catalog internals beyond item/version/state/reason | rejection body | Low / Low | Message limited to the caller's own input + state the caller can read anyway | **Yes** — LLD §1 pins the exact message: item label, version id, state, reason, and the caller's own action value. It does **not** echo spec name, family, characteristics, version number, or any secret. The state itself is not new information: catalog reads are auth-only in any state (TM under §7(4)) |
| TM-6 | **Information disclosure:** secrets/PII in logs, events or error bodies | logs, outbox | Low / Low | No sensitive content in the new path; redaction unchanged | **Yes** — message carries catalog ids only; no new event; redaction filters unchanged (HLD › Security, LLD §9/§11) |
| TM-7 | **Denial of service:** the rule adds latency, a failure mode or storage cost; rejection floods | accept path | Low / Low | No new I/O; rejection cheap; unchanged catalog-unavailable posture | **Yes** — rule consumes the catalog read the pipeline already performs; rejection short-circuits before the acceptance transaction (strictly less work); 503 posture unchanged (LLD › NFRs, §11) |
| TM-8 | **Elevation of privilege:** the relaxation grants a principal new capability beyond the decided rule | authN/authZ | Low / Med | No IAM/policy/audience/Cedar change; rule enforces exactly the decided matrix | **Yes** — LLD §9: same authN (Cognito JWT / IAM-only queue), same fail-closed Cedar `manageProductOrder`; the only widening is the decided retired×{modify,delete} acceptance itself |
| TM-9 | **Spoofing via revisions:** a revision's `modify` item is never checked against the original order's items, so a revision can carry retired citations under a `modify` label for items that amend nothing | revision guard (`accept.py:276-291`) | Low / Low-Med | Revision-item ↔ original-item consistency validation — same family as TM-1, belongs to #11/#12 amendment semantics | **No explicit analysis in design** — folded into **R-1**; the revision guard today checks only original-order existence + revisable state, a pre-existing property this change does not alter |

## 4. Galaxy-specific checks (proportionate)

| Check | Result |
|---|---|
| SSRF via registry URLs | **N/A** — no new outbound call; the catalog client's URL is fixed configuration; no registry/connector/JSONata surface in this change |
| Callback spoofing | **N/A** — no callback endpoint, signature or correlation key touched |
| IDOR | **No delta** — the rule touches no customer data and no read path; order reads stay behind the delivered `viewProductOrderData` Cedar policy |
| Prompt injection / agent tool overreach | **N/A** — no agent, MCP tool or gateway change; the contract edits are description/example-only, so the future `order-intake` tool schema is unchanged (LLD §7) |
| Secrets in step results / logs / events | **N/A / clean** — no secrets in scope; seed ids are public UUIDv5; no new event type; no durable-execution surface touched (LLD §4) |
| Mass assignment in TMF PATCH | **N/A** — no PATCH change; create remains a closed payload (the proposal explicitly rejected the order-level-flag alternative for contract reasons) |
| DLQ replay safety | **Verified consistent** — the new 400 ∈ `PERMANENT_STATUSES`: logged + acked, never redelivered, DLQ untouched; a failed command does not consume its idempotency key and re-validation is deterministic, so re-submission returns the same rejection with no order (LLD §11; matches the delivered consumer classification) |

## 5. Verification of design claims (spot-checked against delivered code)

- Single gate claim: `validate_item_version` is the only version-state check;
  confirmed at `domain.py:372-407` with the exact delivered message the LLD
  pins as byte-identical for `draft`/`test`.
- All-or-nothing claim: confirmed — `accept.py:293-329` validates **every**
  item before any write; the first offending item raises; zero order/usage/
  outbox rows result (pinned by scenario PO-8).
- Shared-path claim: sync router, SQS consumer and revision creates all run
  `accept_product_order` — the rule cannot be bypassed by choosing a channel.
- Contract claim: `product-ordering.yaml` edits are description text + one
  additive example (`retiredNewSalesVersion`, line 2294-2299); no operation,
  schema, securityScheme or header change. `cpq.yaml` grows a closed
  scenario-name enum only.

## 6. PRIMARY FOCUS — action-trust bypass and the #11 dependency: verdict

**Question:** can a caller set `action=modify` on what is genuinely a NEW item
to obtain a retired version and bypass the new-sales block? **Yes, mechanically
— and that is acceptable for #28 alone, with a recorded interim residual risk.**

Reasoning:

1. **The trust is pre-existing, not introduced by this change.** Nowhere in the
   delivered platform is an item's `action` verified against the installed
   base: today a sender can already label a genuinely new item `modify` and
   cite an **active** version, and the revision guard
   (`accept.py:276-291`) never checks revision items against the original
   order's items. #28 does not create the action-trust premise; it extends the
   *consequence* of that premise from active to retired versions for
   lifecycle-labelled items.
2. **Blast radius is bounded and low.** Only `manageProductOrder` holders
   (the CPQ M2M client, admin) can submit at all — fail-closed Cedar, no
   unauthenticated path. The bypass's incremental capability is *citing a
   retired version definition on a new sale* — a commercial-policy violation
   by a trusted first-party sender, not a confidentiality, integrity or
   availability breach, and not a privilege gain (the sender already controls
   product, characteristics, party, billing account and dates).
3. **The trust model is the human's decision.** D2 (2026-12-12) and m-1467
   define "lifecycle order" *as* the per-item `action` field. Requiring
   server-side verification inside #28 would re-litigate a decided scope and
   pull #11's installed-base reads into a change whose proposal explicitly
   excludes them.
4. **Post-hoc detectability is free.** Every retired reference accepted writes
   a `product_spec_usage` row and persists `product_order_item.action`;
   rejections are logged `outcome=rejected-permanent`. An audit query finds any
   suspected bypass without new code.
5. **Closure is planned.** Roadmap #11 (`add-installed-base-read-and-adopt`:
   read the installed base for change/move/suspend/disconnect orders) is the
   natural home for the server-side check that a modify/delete item maps to a
   live service; #12 (lifecycle action set) depends on it. The factory
   arbitration m-1476 (archive order #28 → #22 → #21) means **#28 lands before
   #11** — the gap is interim and bounded.

**Verdict:** #28 alone is safe to deliver **as an accepted interim residual
risk (R-1)**, not as a closed control. No temporary code guard is warranted:
a guard would either duplicate #11's scope or rest on the same untrusted
`action` field. **Condition attached (board red-flag m-1577 to factory):**
deliver #11 — and treat it as a **precondition before the live-CPQ onboarding
demo path** replaces the simulator with an external sender, so that the
action-trust premise is replaced by verification exactly when the sender stops
being first-party.

## 7. Other focus questions

1. **(2) 400-message leakage:** none beyond the four required fields plus the
   caller's own echoed `action`. No spec name/family, characteristic
   definitions, version-number string, customer data or secret appears in the
   message or the log line (TM-5/TM-6). The lifecycle state disclosed is
   readable by the same caller through the auth-only catalog read.
2. **(3) All-or-nothing mixed orders:** structural, verified in code — the
   step-5 loop validates every item before any write and raises on the first
   offender, so a mixed `modify`-retired + `add`-retired order stores nothing
   (no order, no usage row, no outbox row, no event) and cannot leak a retired
   version partially. Scenario PO-8 pins it; the async leg shares the handler.
3. **(4) Retired-version read exposure:** **not a delta.** product-catalog
   reads are auth-only for every version state by the delivered contract
   ("the catalog is global"; verified in `product-catalog.yaml`). This change
   only clarifies spec text and adds the PC-1 pinning regression test. If
   retired-version reads should ever be role-scoped, that is a product-catalog
   authorization decision outside #28 — noted as an observation, not a finding.
4. **(5) New attack surface:** none. No new endpoint, operation, schema,
   event, resource, IAM grant, secret, environment variable or feature flag
   (LLD §2/§3/§5/§9/§10 — each verified; contract edits are
   description/example-only). The only runtime change is the predicate + one
   call-site kwarg; the simulator delta is seeded data with a closed scenario
   enum.

## 8. Residual risks and verdict

| ID | Risk | Severity | Disposition |
|---|---|---|---|
| R-1 | Action-trust interim gap (TM-1/TM-9): retired+modify/delete acceptance relies on the sender-declared `action` until #11 installed-base validation; a `manageProductOrder` holder could pass a new sale off as a lifecycle action | minor | **Accepted residual risk** — human-decided trust model (D2/m-1467), bounded blast radius, free detectability, closure scheduled in #11. Recorded on the board as red-flag **m-1577** (owner: factory — record acceptance; schedule #11 before live-CPQ onboarding) |
| R-2 | Post-retirement cache-staleness window (TM-3) | minor | Accepted by design (HLD D4/Risks); bounded by TTL; mirror-image of the delivered posture |

**Verdict: PASS.** No required mitigation is missing from the design *within
this change's decided scope*; the one enforcement gap (installed-base
validation) is out of scope by the proposal, planned in #11, and recorded as
R-1/m-1577 rather than silently accepted. No issue is owed by
technical-designer or solution-architect.

*Verified mitigations re-checked at code-review stage: TM-2 (closed enum at
the boundary), TM-4 (usage rows + stored action), TM-5 (pinned message
content), TM-7 (no new I/O), TM-8 (no IAM/Cedar delta), DLQ/idempotency
(§11 classification), all-or-nothing (§5).*