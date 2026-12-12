# BB-DEV-3 root-cause diagnosis — charge-start never reaches `confirmed` in dev

**Stage:** build (root-cause diagnosis — read-only, no deploy, no code/infra change)
**Agent:** devops-engineer · **Date:** 2026-12-09 · **Change:** `add-nrm-simulator-and-billing-bridge`
**Defect:** BB-DEV-3 (red-flag m-0871; test-report §10.8/§10.9; factory log §27 DEFERRED)
**Scope:** diagnosis only. No code, infra, tasks.md or roadmap was changed.

---

## 1. Verdict (root cause + owner)

**BB-DEV-3 is a confirmation-seam CONTRACT/CONFIG defect, not a hub-wiring, seam-timeout or
billing-bridge-code defect.** The charge-start confirmation path is non-functional end-to-end
because **both** confirmation mechanisms are dead:

1. **The poll fallback can never resolve (the blocking defect).** The live registry entry's
   `startCharge` operation declares a poll-fallback status path (`status: {path: /v1/charges/{id}}`)
   but **no `responseMapping`**. With no mapping, the hub's poll reads the target response's
   **top-level `state` field** (`integration_hub/poll.py:166-167`). The NRM simulator's charge
   resource returns **`status`** (`"active"`), **not `state`** — so the poll always maps to
   `pending` and never to `confirmed`. The sweeper therefore polls → `pending` → re-dispatches
   (same key) until `attempts` exhaust → `failed`. This is the mechanism behind every stuck-in-`sent`
   leg, and it is what the `late-confirmation` leg specifically depends on.

2. **The signed callback (the declared `completion: callback`) never fires.** The simulator's
   `callbackUrl` is seeded **`null`** and nothing in deploy, registration or the test ever sets it
   to the hub's `/callbacks/nrm-simulator` receiver — so `apply.py` skips the callback send
   (`router.py:412-415`: `if not callback_url: return`). The rest of the callback topology **is**
   wired (hub `/callbacks/{systemId}` receiver, the `hub_caller` row with
   `callback_url = …/callbacks/billing-bridge`, and `delivery.route_completion` → billing-bridge
   receiver all exist) — only the simulator-side URL is missing.

**The billing-bridge's own poll/confirmation logic is correct and needs no change**
(`sweeper.py:97-147` polls first and applies the guarded confirmation; `hub_adapter.py:323-349`
maps the poll result). **The hub's `/invoke` and `/poll` logic is correct and generic.** The defect
is entirely in the confirmation seam's contract/config: the status mapping is missing and the
callback is unwired.

**Recommended fix owner: backend-developer** (primary — the confirmation-seam contract: define the
status `responseMapping` expression and/or the simulator status shape; the billing-bridge code is
correct), **with devops-engineer applying the registry/config change** (update
`scripts/register-nrm-simulator.py` with the status mapping + re-run, and/or set the simulator
`callbackUrl`). technical-designer to confirm the mechanism (design D5 declared the poll-fallback
status path but never specified its mapping — the gap that allowed this). Then test-engineer re-runs
the 9.3 suite.

---

## 2. Symptom (as recorded)

From the factory log §27 and test-report §10.8/§10.9: every task-9.3 leg that requires a charge-start
to reach `confirmed` is **stuck in `sent`** and times out after 540 s (ample for the rate(1 min)
sweeper + 120 s confirmation deadline). Captured instruction state at timeout:

```
state: 'sent', attempts: 4, externalChargeRef: 'ch-…'   (the charge WAS created at NRM)
lastError: 'seam-error: hub seam call failed: TimeoutError', sentAt set,
never advancing to confirmed/failed.
```

6 legs blocked: reject→retry, cancel-before, cancel-after-PONR, charge-stop, slow, late-confirmation.
The `down` leg (failure path) passes; the happy-path leg is the m-0082 skip (not a billing-bridge
defect).

---

## 3. Evidence

### 3.1 CloudWatch Logs (us-east-2, profile aws-toolkit) — the seam calls are FAST, the poll never resolves

The 9.3 confirming re-run ran **2026-12-09 ~02:50–03:42 UTC**. Pulled from the deployed log groups.

**billing-bridge sweeper** (`Galaxy-dev-BillingBridge-BillingBridgeSweeperFunctionLogGroup…`) — the
stuck pattern, repeated per instruction: `sent` → `redispatch->sent` (poll returned `pending`, so it
re-dispatched) → eventually `exhausted->failed`:

```
02:52:38  reconciled 8e25dbb0…  state=sent  outcome=redispatch->sent
02:55:36  reconciled 8e25dbb0…  state=sent  outcome=redispatch->sent
03:04:39  reconciled 8e25dbb0…  state=sent  outcome=exhausted->failed
03:08:37  reconciled f85488b7…  state=sent  outcome=redispatch->sent
03:20:36  reconciled f85488b7…  state=sent  outcome=exhausted->failed
```

`redispatch->sent` is only produced when the poll did **not** return `confirmed`/`failed`
(`sweeper.py:112-134`) — i.e. the poll returned `pending` every cycle.

**integration-hub router** (`Galaxy-dev-IntegrationHub-RouterFunctionLogGroup…`) — `/invoke` and
`/poll` are received and complete in milliseconds (no timeout, no blocking):

```
03:05:52  POST /invoke   → Duration: 644.89 ms
03:05:56  POST /invoke   → Duration: 268.19 ms
03:06:36  POST /invoke   → Duration: 309.10 ms
```

**NRM simulator** (`Galaxy-dev-NrmSimulator-NrmSimulatorApiFunctionLogGroup…`) — the charge-start
`POST /v1/charges` is received and answered fast, and the sweeper's poll `GET /v1/charges/{id}` is
received and answered fast:

```
03:05:52  POST /v1/charges          → Duration: 306.58 ms   (charge created)
03:06:36  POST /v1/charges          → Duration: 7.46 ms     (re-dispatch, idempotent)
03:08:36  GET  /v1/charges/ch-62fcba0bb637  (the poll status read)
03:11:36  GET  /v1/charges/ch-62fcba0bb637  (the poll status read)
```

**Conclusion from the logs:** the target is reachable and fast; the hub does not block; the charge is
created. The failure is **not** a slow/unreachable target, **not** a hub timeout, and **not** a
missing charge. It is the **poll status resolution** (and the absent callback) — exactly the seam the
logs cannot show as "wrong" because the poll *succeeds* and simply answers `pending`.

### 3.2 Live registry entry (read-only probe, 2026-12-09) — no status `responseMapping`

`GET {hub}/tmf-api/integrationHubManagement/v5/integrationSystem/nrm-simulator` → HTTP 200. The
`startCharge` operation:

```json
{
  "name": "startCharge",
  "path": "/v1/charges",
  "method": "POST",
  "status": { "path": "/v1/charges/{id}", "method": "GET" },
  "transport": "rest",
  "completion": "callback",
  "requestMapping": "startcharge-req",
  "externalRefPath": "$.chargeId",
  "responseMapping": "startcharge-resp"
}
```

The `status` block has **no `responseMapping`** (the `responseMapping` shown is the *invoke* response
mapping, not the status mapping). This matches `scripts/register-nrm-simulator.py:253-264`, which
defines `status: {"path": "/v1/charges/{id}"}` with no mapping — and the four registered mappings
(`startcharge-req/resp`, `stopcharge-req/resp`) include **no status mapping**.

### 3.3 Live simulator config (read-only probe, 2026-12-09) — `callbackUrl: null`

`GET {sim}/_sim/nrm/config` → HTTP 200:

```json
{"scenario": "happy", "seed": "demo-seed-1", "latencyMs": 250, "failureRate": 0,
 "callbackDelayMs": 500, "callbackUrl": null, "chargeCounter": 0}
```

`callbackUrl` is `null` — the simulator sends **no callback**. This is the seeded default
(`simulators/nrm/src/nrm_simulator/seed.py:25`), and nothing sets it: the registration script does
not, the deploy does not, and the 9.3 suite's `_sim_scenario` only PUTs `{"scenario": …}`
(`tests/integration/test_billing_bridge_dev.py:679-692`).

### 3.4 Code path (the exact mismatch)

- **Hub poll** (`services/integration-hub/src/integration_hub/poll.py:148-167`): with no
  `status.responseMapping`, it falls back to `state = str(outcome.body.get("state", "pending"))` —
  it reads a **`state`** field.
- **NRM simulator charge** (`simulators/nrm/src/nrm_simulator/apply.py:228-238` stores
  `status: "active"`; `router.py:392-404` `GET /v1/charges/{id}` returns the stored charge verbatim)
  — the body carries **`status`**, never `state`.
- Therefore `body.get("state", "pending")` → `"pending"` on every poll → the poll returns
  `pending` → the sweeper re-dispatches → exhausts → `failed`.

The callback side: `apply.py:255-273` sends the signed callback only when `callback_url` is truthy;
`router.py:407-415` (`_callback_sender`) returns early when `callbackUrl` is null. So no callback is
ever sent.

---

## 4. The `TimeoutError` in `lastError` — secondary symptom, not the blocker

`lastError: 'seam-error: hub seam call failed: TimeoutError'` is written by
`accept.py:538-549` / `instructions.py:481` when a dispatch raises. It is **not** the blocking
defect:

- The charge **was** created (`externalChargeRef` set), so dispatches succeed; the blocker is the
  confirmation, which the `TimeoutError` does not touch.
- The hub `/invoke`//`/poll` answer in ~300 ms (§3.1), well under the bridge's 10 s
  `DEFAULT_HUB_TIMEOUT_S` (`hub_adapter.py:70`; `GALAXY_HUB_TIMEOUT_S` is unset in
  `billing-bridge-stack.ts`).
- The clearest source is the **`slow` scenario**: it injects `latencyMs: 16000`
  (`seed.py:44`), which exceeds the bridge's 10 s seam budget, so that leg's dispatch times out —
  expected, since `slow` exists to exercise bounded retries. It may also appear transiently
  (cold-start). Either way it does not change the fix: once the poll resolves the confirmation, the
  charge confirms regardless of these dispatch timeouts.

---

## 5. Ruled out (so this is not misattributed)

- **Not the hub `/invoke`//`/poll` wiring** — both complete in milliseconds (§3.1); the hub's poll
  logic is correct and generic. (Per test-report m-0871's escalation criterion, this does **not**
  escalate to devops as a hub-wiring/seam-timeout issue.)
- **Not the seam-timeout budget** — the 10 s budget is ample for the ~300 ms hub responses; only the
  `slow` scenario's 16 s injection exceeds it, by design.
- **Not the billing-bridge poll/confirmation code** — `sweeper.py`/`hub_adapter.py`/`callback.py`
  behave exactly as designed; they are fed a `pending` poll and no callback.
- **Not the audience gates** — BB-DEV-1/BB-DEV-2 are fixed; registry + catalog reads return 200/404.
- **Not the test harness / timing** — the `_get_instruction` bug is fixed (12624cf); 540 s ≈ 9 sweeper
  cycles is ample.

---

## 6. Recommended fix

Make confirmation work. The **poll-fallback fix is required** (the `late-confirmation` leg depends on
it); the **callback fix is recommended** (it is the declared `completion: callback` primary path and
makes `happy` confirm in ~500 ms instead of waiting out the 120 s deadline).

1. **Poll fallback (required).** Add a status `responseMapping` to the registry entry's
   `startCharge.status` — a JSONata mapping that translates the simulator's `status` to the hub's
   canonical `state` (e.g. `status = 'active'` → `{state: 'completed'}`, `status = 'rejected'` →
   `{state: 'failed'}`, else `pending`). This preserves the simulator's vendor-style contract and uses
   the hub's documented translation mechanism (`poll.py:148-159`). *Alternative (less preferred):*
   make the simulator's `GET /v1/charges/{id}` return the canonical `{state: …}` shape — but that
   changes the vendor contract.
2. **Callback (recommended).** Set the simulator's `callbackUrl` to the hub receiver
   `${hubApiEndpoint}/callbacks/nrm-simulator` (via `PUT /_sim/nrm/config` or the seeded config). The
   rest of the callback topology is already wired (§3.3).

**Owner / routing:**
- **backend-developer (primary):** define the confirmation-seam fix — the status `responseMapping`
  expression (and/or the simulator status shape). The billing-bridge code needs no change.
- **devops-engineer:** apply the registry/config change — update `scripts/register-nrm-simulator.py`
  with the status mapping (+ the new mapping) and re-run it (or PATCH the live entry via the
  management API), and wire the simulator `callbackUrl`.
- **technical-designer (advisory):** confirm the mechanism — design D5 declared the poll-fallback
  status path but never specified its mapping.
- **test-engineer:** re-run the 9.3 suite once the fix is deployed (target all legs green; the
  happy-path may still skip on the pre-existing m-0082 rule-activation latency).

---

## 7. Reproduction / verification notes (read-only)

- Logs: `aws logs filter-log-events --profile aws-toolkit --region us-east-2` over
  `Galaxy-dev-BillingBridge-BillingBridgeSweeperFunctionLogGroup…`,
  `Galaxy-dev-IntegrationHub-RouterFunctionLogGroup…`,
  `Galaxy-dev-NrmSimulator-NrmSimulatorApiFunctionLogGroup…`, window 2026-12-09 02:45–03:45 UTC.
- Live registry + simulator config: read-only `GET`s via the hub management API and the simulator
  control API (admin sign-in reusing `scripts/register-nrm-simulator.py` helpers). No state changed.
- No code, infra, tasks.md or roadmap file was modified for this diagnosis.