# Demo: add-project-documents-and-notes — sign it, version it, gate on it

The additive extension of the customer-project core: a PM attaches a
**versioned SOW** at project level and a **site permit** at site level through
the Project Portal — the portal **rejects a 40 MB file and an `.exe`** with the
server's TMF error messages, then accepts the PDF. She uploads a **revised
SOW**: the version badge goes 1 → 2 while **version 1 stays downloadable**. The
required-document indicator shows `permit` satisfied but `siteSurveyReport`
**missing**; she adds a note explaining the delay, which appears **instantly**
in her open view. Finally, an **auditor API view** shows the required-document
checklist status listing the unsatisfied type — the exact gate the handoff
checklist (`add-pm-assignment-and-checklists`, roadmap #15) will consume.

A ~5-minute walkthrough: portal clicks plus the curl legs that verify each
result. Every step matches the delivered endpoints in
`contracts/openapi/project-management.yaml` (17 new operations) and the
behaviour proven by the test stage (41/41 spec-delta scenarios —
`factory/test-report.md`); the deploy task (10.1) dry-runs this script against
dev.

## Setup (before the demo)

- Stacks deployed (`docs/runbooks/deploy-dev.md` §3o + the
  `add-project-documents-and-notes` additive extension): Foundation, Identity,
  ComponentIdentities, EventHub, PartyAccount, ProductOrdering,
  **ProjectManagement** (the documents/notes routes, the documents-bucket
  grants, the staging lifecycle rule and the seeded SSM policy parameter all
  ride the existing stack).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (the requirement configuration is
    **unrestricted-admin only**);
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a** by the
    delivered identity-access machinery.
- **Seed a project with sites and an order.** Reuse a customer-a project from
  an earlier demo, or follow the change-#6 setup
  (`docs/demo/add-project-management-core.md`): seed an active product
  specification, align the CPQ happy template (`tpl-ott-dia-3site` — three
  sites site-a/b/c, customer-a) with it, point the simulator at
  product-ordering, then submit:

  ```bash
  SIM_URL=<CpqSimulator ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  curl -s -X PUT "$SIM_BASE/scenario" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d '{"scenario": "happy"}' > /dev/null
  ORDER_ID=$(curl -s -X POST "$SIM_BASE/submissions" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-docs-order-$(uuidgen)" \
    -d '{"channel": "sync"}' \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["orderId"])')
  ```

  Then capture the ids (the project assembles itself from the order events):

  ```bash
  PM_URL=<ProjectManagement ApiEndpoint output>
  PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
  sleep 20
  PROJECT_ID=$(curl -s "$PM_BASE/customerProject?customerExternalId=customer-a" \
    -H "Authorization: Bearer $PM_TOKEN" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
  SITE_ID=$(curl -s "$PM_BASE/projectSite?customerProjectId=$PROJECT_ID" \
    -H "Authorization: Bearer $PM_TOKEN" \
    | python3 -c 'import json,sys; print([s for s in json.load(sys.stdin) if s["siteCode"]=="site-a"][0]["id"])')
  # The product specification the order delivers — the required types are
  # keyed to it (read the same way the status computation reads forward):
  PO_URL=<ProductOrdering ApiEndpoint output>
  SPEC_REF=$(curl -s "$PO_URL/tmf-api/productOrderingManagement/v5/productOrder/$ORDER_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["productOrderItem"][0]["product"]["productSpecification"]["id"])')
  ```

  **Expected:** one project (`customerExternalId: "customer-a"`), three sites,
  one milestone; `SPEC_REF` is the order's product specification id.

- **Add the custom document type `siteSurveyReport` — deploy-free.** The known
  type set is `sow`/`bom`/`msa`/`handoffForm`/`permit`; `siteSurveyReport`
  comes from the SSM policy parameter's `customDocumentTypes`. Edit the seeded
  parameter in place (the RC-PD-1 seed-once custom resource means the edit
  **survives every redeploy** — full procedure:
  `docs/runbooks/deploy-dev.md` §3o › "Editing the document upload policy"):

  ```bash
  POLICY_PARAM=/galaxy/dev/project-management/document-policy
  aws ssm get-parameter --name "$POLICY_PARAM" --profile aws-toolkit --region us-east-2 \
    --query Parameter.Value --output text \
    | python3 -c 'import json,sys; p=json.load(sys.stdin); p["customDocumentTypes"]=["siteSurveyReport"]; print(json.dumps(p))' \
    > policy.json
  aws ssm put-parameter --name "$POLICY_PARAM" --type String --overwrite \
    --value "$(cat policy.json)" --profile aws-toolkit --region us-east-2 > /dev/null
  sleep 31   # the reader's 30 s TTL — the change lands within it
  curl -s "$PM_BASE/documentType" -H "Authorization: Bearer $PM_TOKEN" \
    | python3 -c 'import json,sys; print([t["documentType"] for t in json.load(sys.stdin)])'
  ```

  **Expected:** the vocabulary now lists `siteSurveyReport` (`custom: true`)
  alongside the five known types — **no deployment happened**.

- **Configure the required types (admin only).** Declare `permit` and
  `siteSurveyReport` required for the order's product specification:

  ```bash
  for TYPE in permit siteSurveyReport; do
    curl -s -X POST "$PM_BASE/documentRequirement" \
      -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -H "Idempotency-Key: demo-docs-req-$TYPE-$(uuidgen)" \
      -d "{\"productSpecificationRef\": \"$SPEC_REF\", \"documentType\": \"$TYPE\"}" \
      | python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["documentType"], r["enabled"])'
  done
  # The gate is admin-only — a scoped PM is refused with a clean 403:
  curl -si -X POST "$PM_BASE/documentRequirement" \
    -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-docs-req-deny-$(uuidgen)" \
    -d "{\"productSpecificationRef\": \"$SPEC_REF\", \"documentType\": \"msa\"}" | head -1
  ```

  **Expected:** two `201` requirement rows; the PM's create is `HTTP/2 403`
  (TMF `Error`, `Forbidden` — platform-wide configuration, no customer
  context).

- **Start the portal against dev** (the app is delivered; hosting is a later
  roadmap item — run the dev server with the dev stack's env):

  ```bash
  VITE_COGNITO_DOMAIN=<Identity UserPoolDomain output> \
  VITE_COGNITO_CLIENT_ID=<Identity UserPoolClientId output> \
  VITE_API_BASE_URL="$PM_URL" \
  npm run dev -w apps/project-portal
  ```

- **Demo fixtures** (generated, not committed):

  ```bash
  # A valid PDF (the happy path) and a 40 MB file + an .exe (the rejections):
  printf '%%PDF-1.4\n%%%% demo SOW\n' > SOW-2027-v1.pdf
  dd if=/dev/zero of=big-sow.pdf bs=1m count=40 2>/dev/null
  printf 'MZ\x90\x00' > malware.exe   # the browser declares application/x-msdownload
  ```

## Steps and expected results

### 1. The portal rejects the bad uploads, then accepts the PDF (1:30)

Sign in as `galaxy-pm` at the portal URL → open the customer-a project →
**Documents** (`/projects/<projectId>/documents`).

1. Click **Upload document** (`documents-upload-button`). In the dialog set
   name `SOW-2027`, type `sow`, scope **project**, pick `big-sow.pdf` (40 MB)
   and submit. The dialog's pre-check warns from `GET /documentUploadPolicy`
   (friendly, not enforcement) — the **intent leg** then refuses:
   `upload-intent-error` shows the TMF message verbatim with the reason code
   `FileTooLarge` ("file exceeds the configured maximum of 26214400 bytes").
   **Nothing is listed** — a failed leg never leaves a half-listed document.
2. Repeat with `malware.exe` (declared `application/x-msdownload`): the intent
   refuses with `UnsupportedMimeType` naming the type. Nothing stored.
3. Repeat with `SOW-2027-v1.pdf` (application/pdf, ~1 MB): intent → the
   browser PUTs the bytes straight to S3 (no byte transits the API) → confirm.
   The dialog closes and the list invalidates: **`SOW-2027` appears with type
   `sow`, scope project, version badge 1**, author = your user.

The same three legs over curl (the API oracle for the steps above):

```bash
# 40 MB declared → 400 FileTooLarge at the intent leg:
curl -s -X POST "$PM_BASE/document/uploadIntent" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-docs-big-$(uuidgen)" \
  -d "{\"name\": \"SOW-2027\", \"documentType\": \"sow\", \"customerProjectId\": \"$PROJECT_ID\",
       \"mimeType\": \"application/pdf\", \"sizeBytes\": 41943040, \"fileName\": \"big-sow.pdf\"}"
# .exe declared → 400 UnsupportedMimeType:
curl -s -X POST "$PM_BASE/document/uploadIntent" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-docs-exe-$(uuidgen)" \
  -d "{\"name\": \"SOW-2027\", \"documentType\": \"sow\", \"customerProjectId\": \"$PROJECT_ID\",
       \"mimeType\": \"application/x-msdownload\", \"sizeBytes\": 3584, \"fileName\": \"malware.exe\"}"
```

**Expected:** both are TMF `400` bodies (`reason: "FileTooLarge"` /
`"UnsupportedMimeType"`, message naming the limit/type) — **no presigned URL,
no S3 object, no event** (a rejected upload publishes nothing).

### 2. The revised SOW bumps the version — version 1 stays downloadable (1:00)

In the portal, upload `SOW-2027-v2.pdf` (same name `SOW-2027`, type `sow`,
scope project). The list's **version badge goes 1 → 2** live (the
`DocumentVersionCreateEvent` patches the list through the AppSync bridge — no
reload). Open the document (`document-versions-drawer`): **both versions
render, version 2 marked current**; click the version-1 download
(`document-download-v1`) — the presigned GET opens **v1's bytes**.

The API verification:

```bash
DOC_ID=$(curl -s "$PM_BASE/document?customerProjectId=$PROJECT_ID&documentType=sow" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
curl -s "$PM_BASE/document/$DOC_ID/versions" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(v["version"], "current" if v.get("current") else "") for v in json.load(sys.stdin)]'
# Version 1 is still retrievable — authorize first, then presign:
curl -s -X POST "$PM_BASE/document/$DOC_ID/content?version=1" \
  -H "Authorization: Bearer $PM_TOKEN" > dl.json
curl -s -o v1.pdf "$(python3 -c 'import json; print(json.load(open("dl.json"))["downloadUrl"])')"
head -c 4 v1.pdf; echo
```

**Expected:** versions `1` and `2` with `2` current; the v1 download returns
the original bytes (`%PDF`). Versioning identity is **(normalized name, type,
scope)** — `"SOW-2027"` ≡ `"sow-2027"` (NFKC → casefold → trim → collapse
whitespace) while `"SOW 2027"` would be a **separate document**. The version
rows are **immutable**; the header bump is OCC-checked, so two concurrent
same-name confirms yield exactly one header and versions 1+2 (the task-8.3
race test).

### 3. The site permit — and the gap indicator (1:00)

Upload `permit-site-a.pdf` with scope **site → site-a** (portal: the scope
picker; or the API legs below). The project's required-document banner
(`gap-indicator-project`) and the site badge show each required type with
icon + label and `data-state="satisfied|missing"` — **never color alone**:

```bash
# Site-scoped upload (intent → PUT → confirm), then the site status:
curl -s "$PM_BASE/documentRequirementStatus?customerProjectId=$PROJECT_ID&siteId=$SITE_ID" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -m json.tool
```

**Expected:** the site status lists `permit` **satisfied** (`satisfiedBy`
names the document + version) and `siteSurveyReport` **missing**
(`satisfiedBy: null`), aggregate `satisfied: false`. A site-scope document
satisfies **its site's** status; a project-scope document satisfies every
site (the union reading). A new version never un-satisfies a requirement (the
status reads current-version headers).

### 4. The site note — instant (0:45)

The portal ships the **project-level notes panel** (project detail →
"Project notes"); site/order note panels land with the portal follow-up —
site notes are API-delivered today. Add the site note explaining the delay:

```bash
curl -s -X POST "$PM_BASE/note" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-docs-note-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\", \"siteId\": \"$SITE_ID\",
       \"text\": \"Site survey delayed — landlord access pending; permit filed meanwhile.\"}" \
  | python3 -c 'import json,sys; n=json.load(sys.stdin); print(n["id"], n["text"][:40])'
curl -s "$PM_BASE/note?customerProjectId=$PROJECT_ID&siteId=$SITE_ID" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(n["text"][:50]) for n in json.load(sys.stdin)]'
```

**Expected:** `201` — the author is the **verified JWT `sub`** (there is no
author field in the payload), newest-first listing shows it. In the portal, a
note typed into the project composer appears **instantly** in the open view
(the `NoteCreateEvent` patches the panel through the AppSync bridge; a ≥30 s
refetch fallback and a stale banner cover a disconnect). Notes are
**immutable** — no update path exists; delete is **author-or-admin** (a
non-author's delete is a 403 and the note still exists).

### 5. The auditor view — the checklist gate (0:45)

The status query **is** the auditor view — a computed, read-only result (no
stored status, no `id`/`href`; the `jeopardySummary` precedent):

```bash
curl -s "$PM_BASE/documentRequirementStatus?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; s=json.load(sys.stdin); print("satisfied:", s["satisfied"]); [print("-", i["documentType"], i["satisfied"], i["requiredByProductSpecifications"]) for i in s["items"]]'
```

**Expected:** `satisfied: false` with `permit` satisfied and
`siteSurveyReport` missing, each naming the product specifications that
require it — the exact gate `add-pm-assignment-and-checklists` (#15) consumes.
The configuration is read at query time (a change is reflected immediately);
only **non-cancelled** orders contribute required types; and the gate is
**fail closed** — a product-ordering outage answers `503
UpstreamUnavailable`, never an empty or false-satisfied status.

## Talking points

- **TMF standards:** the `document` resource is shaped on the **published
  TMF667 v4** resource (name, description, MIME type, version, authoring
  `relatedParty`, retrievable content) extended with the Galaxy `documentType`
  and scope references; `note` is a Galaxy-custom TMF630-style entity. Both
  follow the TMF630 conventions — closed payloads, required
  `Idempotency-Key`, paging with `X-Total-Count`/`X-Result-Count`, `fields=`,
  the TMF `Error` schema — one contract
  (`contracts/openapi/project-management.yaml`), Schemathesis-verified.
- **No bytes through the API (ADR-0023):** the two-step presigned upload —
  intent (Cedar + policy decided **before any URL is issued**) → browser PUTs
  straight to S3 → confirm re-HEADs the stored object (**declared values are
  never trusted; the stored type wins**) → copy-then-transaction. Server-
  generated S3 keys from validated UUIDs; 15-minute single-object presigned
  URLs that never touch a log; a 1-day lifecycle rule garbage-collects
  orphans.
- **Deploy-free configuration:** the upload restrictions and the custom type
  vocabulary live in **one SSM parameter**, seeded **once** by a custom
  resource (RC-PD-1) so operator edits survive every redeploy; the reader
  caches ≤30 s and **fails closed** (cold-start unreadable policy → 503
  `PolicyUnavailable` — an unvalidated upload is never accepted; a malformed
  parameter can never widen restrictions).
- **Versioning as a data invariant:** (normalized name, type, scope) identity
  with a unique index + OCC header bump + immutable version rows — a concurrent
  same-name upload race yields exactly one header and versions 1+2, proven by
  the integration suite.
- **Fail-closed gates everywhere:** Cedar before every presign; the
  required-document status is computed live and **never** reported satisfied
  when it cannot be computed; documents and notes are scoped to assigned
  customers (403 with no data); rejected operations publish **nothing** (the
  outbox row is written only inside the committed transaction).
- **Live updates:** the four events (`DocumentCreateEvent`,
  `DocumentVersionCreateEvent`, `NoteCreateEvent`, `NoteDeleteEvent`) ride the
  same transactional outbox as every other component event — the portal's
  version badge and notes panel patch live through AppSync Events.
- **Catalog-driven, configuration-driven:** required types are keyed to
  product specifications (configuration data, not code); when the archetype
  registry lands they can be re-keyed to archetypes with no contract break.

## Cleanup (after the demo)

Optional: the documents and notes are disposable demo data — delete the
`project_document` / `project_document_version` / `project_note` rows for the
project with any DSQL client (children first), empty the
`project-documents/{projectId}/` S3 prefix (the staging prefix expires itself
after 1 day), and delete the two `documentRequirement` rows (or
`DELETE /documentRequirement/{id}`). The SSM policy edit **persists** (that is
the point of RC-PD-1) — revert `customDocumentTypes` to `[]` if you want the
seeded defaults back. Full environment teardown:
`docs/runbooks/deploy-dev.md` §5 (project-management teardown + the
`add-project-documents-and-notes` rollback). **Re-running the demo:** a second
run's CPQ submission *joins* the existing customer-a project; re-uploading the
same name+type+scope bumps the version again (the identity story), so use a
fresh document name per run if you want version 1.

---

*Status note: the steps match the delivered code and contract
(`services/project-management/src/project_management/documents.py`,
`notes.py`, `upload_policy.py`, `document_storage.py`;
`contracts/openapi/project-management.yaml`) and the test stage's 41/41
scenario matrix (`factory/test-report.md`); the deploy task (10.1) dry-runs
this script against dev. One deliberate mapping from the proposal's demo
story: the portal's delivered notes panel is **project-level** (the site/order
panels land with the portal follow-up — the `GapIndicator`/`NotesPanel`
components are target-generic), so the site note is shown through the API and
the project note through the portal composer; the site-level gap indicator is
shown through the status query's `siteId` leg.*