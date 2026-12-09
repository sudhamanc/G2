# Demo: add-identity-access — Act 3, identity & access

**Act 3 of the platform-foundations roadmap** (`docs/roadmap/platform-foundations.md`).
~5 minutes. A user signs in through the PKCE flow; a customer project manager
queries a customer-scoped collection and sees **only their assigned
customer's** records; a request for another customer's record is rejected with
a TMF-shaped 403; an admin **flips the assignment live** and the viewer watches
the PM's access change with no redeploy; finally a machine-to-machine client
obtains a client-credentials token and calls the same protected endpoint.

The whole act is one script: `scripts/demo-identity-access.py`. It plays the
proposal's demo story end to end and asserts every expected result — exit 0
means the act passed.

## Setup (before the demo)

- `Galaxy-dev-Foundation` and `Galaxy-dev-Identity` deployed
  (`docs/runbooks/deploy-dev.md` §3b), so `infra/cdk-outputs.dev.json`
  contains the `IdentityApiUrl`, `UserPoolDomain`, `UserPoolClientId` and
  `M2MClientId` outputs. The script reads them automatically (or take
  `--api-url` / `--domain` / `--client-id` / `--m2m-client-id` flags).
- Valid AWS credentials for the M2M secret read in the last step
  (`aws sts get-caller-identity --profile aws-toolkit`; the script's boto3
  call uses the ambient profile — export `AWS_PROFILE=aws-toolkit` if needed).
- A browser, and the two seeded users' passwords from Secrets Manager
  (`galaxy/dev/identity/pm-user-password`,
  `galaxy/dev/identity/admin-user-password`) — read them on screen or have
  them ready; they are never printed by the script.
- Demo state is the seed state: PM assigned to **customer-a**, customers A and
  B seeded with demo records. If a previous Act-3 run flipped the assignment,
  restore it first (`docs/runbooks/deploy-dev.md` › "Demo state after Act 3").

Run it:

```bash
uv run --with boto3 python scripts/demo-identity-access.py
```

(Standard library only, except boto3 for the M2M secret read. The API URL is
guarded: only `https://*.execute-api.us-east-2.amazonaws.com` is accepted.)

## Steps and expected results

### 1. PKCE sign-in as the PM (1:30 — the hero moment)

The script generates an S256 `code_verifier`/`code_challenge`, prints the
Cognito hosted-UI authorize URL and waits.

- Open the printed URL, sign in as **galaxy-pm** (password from Secrets
  Manager). The browser lands on a dead demo page — that is expected.
- Copy the **full redirect URL** from the address bar
  (`https://galaxy-dev.example.com/oauth2/idpresponse?code=...&state=...`) and
  paste it back (a bare `code` also works). The script exchanges the code +
  verifier at the token endpoint.

**Expected:** `✓ PM signed in (sub=…)`. Talking point while pasting: this is
the authorization-code + PKCE flow — no client secret exists for a browser
client, and the script proves it holds the verifier, not a secret.

*Non-interactive fallback:* `GALAXY_DEMO_PM_TOKEN` env var or `--pm-token`.

### 2. PM collection query — only the assigned customer (0:30)

The script calls `GET /tmf-api/identityAccessManagement/v1/demoCustomerRecord`
with the PM's token.

**Expected:** `✓ PM sees N record(s), all customer-a`. The collection is
decided once (`readDemoCollection`) and **row-filtered by the caller's
assignments before serialization** — the PM never receives customer-b data,
not even to filter client-side.

### 3. Forbidden call — TMF 403 (0:45)

The script first lists the collection with the admin token (prompted, or
`GALAXY_DEMO_ADMIN_TOKEN`) — sign in as **galaxy-admin** in a second tab and
paste the access token — then requests one of the customer-b records **by id**
with the PM's token.

**Expected:**
`✓ admin sees all N records (both customers) — the admin view`, then
`✓ PM GET /demoCustomerRecord/<id> → 403: 403 Forbidden ...`. The 403 is a
TMF `Error` body (`code`/`reason` non-empty) with **no item data**, and a
`denied` audit entry is written by the decision helper.

### 4. Admin assignment flip — live, no redeploy (1:00 — the climax)

With the admin token the script deletes the PM→customer-a assignment
(`DELETE /customerAssignment/<id>` → 204) and creates PM→customer-b
(`POST /customerAssignment` with `Idempotency-Key` → 201).

**Expected:** `✓ created PM→customer-b assignment — effective for the very
next decision`. Talking point: the next policy decision reads fresh
assignments from DSQL — no token reissue, no redeploy, no sync. (Bound:
already-issued *tokens* stay valid until expiry, ≤ 60 min — recorded in the
threat model.)

### 5. PM re-query — access changed under the viewer's eyes (0:30)

The script re-runs the PM's collection query with the **same token**.

**Expected:** `✓ PM now sees N record(s), all customer-b`. Same token, same
endpoint, different data — the assignment flip is the only thing that changed.

### 6. M2M client — systems authenticate too (0:30)

The script reads the M2M client secret from Secrets Manager
(`galaxy/dev/identity/m2m-client-secret`) **at run time**, obtains a
client-credentials token, and calls the protected collection endpoint.

**Expected:** `✓ obtained M2M access token (secret read from Secrets Manager
at run time)` and `✓ M2M client sees all N records (both customers)` — the
demo-scope grant (`m2mReadDemoCollection`) admits the `Client` principal; the
secret never appears in the script output, logs or responses.

**Expected ending:** `══ Act 3 complete: PKCE sign-in, scoped collection, 403,
live flip, M2M ✓`, exit 0.

### Optional: fail-closed 503 (manual, 0:45)

The policy service failing must **deny, never allow**. The test-only toggle
`GALAXY_POLICY_FORCE_FAIL` (never set by the stack) forces the VP call to fail
on the deployed Lambda:

```bash
# Set on the identity API Lambda (IdentityFunction in Galaxy-dev-Identity):
aws lambda update-function-configuration --function-name <identity-function> \
  --environment Variables="{GALAXY_POLICY_FORCE_FAIL=true,...existing vars...}" \
  --profile aws-toolkit --region us-east-2

# Any protected call now returns a TMF 503 (reason PolicyServiceUnavailable)
# and writes a `failed` audit entry — e.g. re-run the demo's step 2 call.

# ALWAYS unset afterwards:
aws lambda update-function-configuration --function-name <identity-function> \
  --environment Variables="{...existing vars without the toggle...}" \
  --profile aws-toolkit --region us-east-2
```

Then read the audit trail as admin (`GET /auditEntry?outcome=failed`) to show
the denial was recorded. This step is proven automatically by the test suite
(unit + integration); the manual version is for the live audience.

## Talking points

- **TMF standards:** TMF672-shaped admin resources (`role`, `userRole`),
  TMF630 conventions throughout (`Idempotency-Key`, paging, `fields=`, TMF
  `Error` bodies on every rejection — 401/403/404/409/503), one contract
  (`contracts/openapi/identity-access.yaml`, Schemathesis-verified).
- **Fail-closed authorization:** every request is decided by the policy
  service (Verified Permissions/Cedar); an unavailable policy service yields
  a 503 and a `failed` audit entry — never an allow. Even an audit-write
  failure keeps the request denied.
- **Live scoping:** PM-to-customer assignments are data, not code — flipping
  one changes access for the very next decision, no redeploy. This is the same
  mechanism every later component uses for "a PM sees only their assigned
  customers".
- **Secrets by construction:** the M2M secret and seeded passwords exist only
  in Secrets Manager; the provisioning custom resources never return secret
  values to CloudFormation, logs or responses.
- **Required-by-default auth:** every handler must declare an explicit auth
  decision at construction — a handler can never silently become an anonymous
  endpoint. The only unauthenticated endpoint is the bounded health probe
  (Act 1), now with an opaque build identifier.

## Cleanup (after the demo, on human decision)

Restore the seed demo state (runbook › "Demo state after Act 3") so the next
run starts from customer-a. Full environment teardown:
`docs/runbooks/deploy-dev.md` §5 (identity-stack cleanup: seeded users, the
orphaned M2M client, the galaxy secret paths — before `cdk destroy`).

---

*Status note: the script is verified (`python -m py_compile`, `--help` dry
run) and the doc matches its behaviour; the live run against dev happens in
deploy task 9.3, which also records the demo transcript in
`factory/deploy-report.md`.*