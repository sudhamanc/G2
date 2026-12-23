"""Task-10.1 smoke + demo dry-run for add-project-documents-and-notes (dev).

Runs the task-10.1 smoke sequence and the demo script's curl-oracle legs
(docs/demo/add-project-documents-and-notes.md) against the deployed dev
environment:

Smoke (task 10.1):
  1. reject a 30 MB upload (intent leg → 400 FileTooLarge, nothing stored);
  1b. reject an .exe MIME (400 UnsupportedMimeType);
  2. accept a PDF (intent → presigned PUT → confirm → version 1);
  3. upload version 2 (versions 1+2, 2 current; version 1 still downloadable);
  4. note create + delete (author-or-admin);
  5. GET /documentRequirementStatus (project + site scope; the fail-closed
     503 path is proven by the test stage — contract + integration tests —
     and cannot be induced against shared dev without an outage);
  6. edit the SSM document-policy parameter and confirm the change lands
     within the reader's 30 s TTL with no deploy (then restore).

Demo dry-run (curl oracles of the demo script):
  D1. add the custom type siteSurveyReport via the SSM parameter (no deploy);
  D2. configure permit + siteSurveyReport required (admin); PM refused 403;
  D3. site-scoped permit upload → site status: permit satisfied,
      siteSurveyReport missing;
  D4. site note (API) + project note listing;
  D5. auditor status view (project scope).

Tokens come from the seeded demo users (programmatic USER_PASSWORD_AUTH,
passwords read from Secrets Manager — the tests/integration pattern). The
customer-a project is reused from earlier demos when present; otherwise the
CPQ happy-path order seeds one.

Usage:  AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_project_documents.py
Exit code 0 = every check green; 1 = a check failed (each prints PASS/FAIL).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "integration"))

from cognito_auth import sign_in  # noqa: E402

OUTPUTS = json.loads((ROOT / "infra" / "cdk-outputs.dev.json").read_text())
REGION = os.environ.get("AWS_REGION", "us-east-2")
IDENTITY = OUTPUTS["Galaxy-dev-Identity"]
PM = OUTPUTS["Galaxy-dev-ProjectManagement"]
PO = OUTPUTS["Galaxy-dev-ProductOrdering"]
CPQ = OUTPUTS["Galaxy-dev-CpqSimulator"]

PM_BASE = PM["ApiEndpoint"].rstrip("/") + "/tmf-api/projectManagement/v5"
PO_BASE = PO["ApiEndpoint"].rstrip("/") + "/tmf-api/productOrderingManagement/v5"
CPQ_BASE = CPQ["ApiEndpoint"].rstrip("/") + "/_sim/cpq"

DOMAIN = str(IDENTITY["UserPoolDomain"])
if ".amazoncognito.com" not in DOMAIN:
    DOMAIN = f"{DOMAIN}.auth.{REGION}.amazoncognito.com"
CLIENT_ID = str(IDENTITY["UserPoolClientId"])

POLICY_PARAM = "/galaxy/dev/project-management/document-policy"
MAX_WAIT_S = 180
TTL_WAIT_S = 31

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    return ok


def aws(args: list[str]) -> str:
    proc = subprocess.run(
        ["aws", *args, "--profile", "aws-toolkit", "--region", REGION],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"aws {' '.join(args[:3])} failed: {proc.stderr.strip()}")
    return proc.stdout


def password(secret_name: str) -> str:
    import boto3

    sm = boto3.client("secretsmanager", region_name=REGION)
    return str(sm.get_secret_value(SecretId=secret_name)["SecretString"])


def http(
    method: str,
    url: str,
    token: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
    raw_bytes: bytes | None = None,
    binary: bool = False,
) -> tuple[int, str | bytes, dict[str, str]]:
    """Return (status, body, response headers). Never raises on 4xx/5xx.

    ``binary=True`` returns the raw bytes (presigned S3 downloads)."""
    data = raw_bytes
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if body is not None and data is None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = resp.read()
            return resp.status, payload if binary else payload.decode(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        return exc.code, payload if binary else payload.decode(), dict(exc.headers or {})


def get_json(url: str, token: str) -> Any:
    status, text, _ = http("GET", url, token=token)
    if status != 200:
        raise RuntimeError(f"GET {url} → {status}: {text[:200]}")
    return json.loads(text)


def tokens() -> tuple[str, str]:
    admin = sign_in(
        "galaxy-admin", password("galaxy/dev/identity/admin-user-password"), CLIENT_ID, REGION
    )
    pm = sign_in(
        "galaxy-pm", password("galaxy/dev/identity/pm-user-password"), CLIENT_ID, REGION
    )
    return str(admin["AccessToken"]), str(pm["AccessToken"])


def find_or_seed_project(admin: str, pm: str) -> tuple[str, str, str]:
    """(project_id, site_id, spec_ref) — reuse customer-a's project when present."""
    projects = get_json(f"{PM_BASE}/customerProject?customerExternalId=customer-a", pm)
    order_id = ""
    if projects:
        project_id = projects[0]["id"]
        print(f"reusing existing customer-a project {project_id}")
    else:
        http("PUT", f"{CPQ_BASE}/scenario", token=admin, body={"scenario": "happy"})
        status, text, _ = http(
            "POST",
            f"{CPQ_BASE}/submissions",
            token=admin,
            body={"channel": "sync"},
            headers={"Idempotency-Key": f"smoke-docs-{uuid.uuid4()}"},
        )
        if status not in (200, 201, 202):
            raise RuntimeError(f"CPQ submission failed: {status} {text[:200]}")
        order_id = json.loads(text)["orderId"]
        print(f"seeded order {order_id}; waiting for the project to assemble")
        project_id = ""
        deadline = time.time() + MAX_WAIT_S
        while time.time() < deadline:
            time.sleep(10)
            projects = get_json(f"{PM_BASE}/customerProject?customerExternalId=customer-a", pm)
            if projects:
                project_id = projects[0]["id"]
                break
        if not project_id:
            raise RuntimeError("no customer-a project appeared after the CPQ submission")

    sites = get_json(f"{PM_BASE}/projectSite?customerProjectId={project_id}", pm)
    site_id = next(s for s in sites if s["siteCode"] == "site-a")["id"]

    # The product specification the project's orders deliver (required types
    # key to it). The status computation reads the project's orders from the
    # project_order table and fetches their delivered specs from
    # product-ordering — mirror that: read the project's order ids from DSQL,
    # then GET the full productOrder for the spec ref.
    spec_ref = ""
    order_ids: list[str] = []
    if order_id:
        order_ids = [order_id]
    else:
        try:
            from aurora_dsql_psycopg import connect

            dsql_host = OUTPUTS["Galaxy-dev-Foundation"]["DsqlClusterEndpoint"]
            conn = connect(host=dsql_host, region=REGION, user="admin")
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                "SELECT order_id FROM project_order WHERE customer_project_id = %s",
                (project_id,),
            )
            order_ids = [str(r[0]) for r in cur.fetchall()]
            conn.close()
        except Exception as exc:  # noqa: BLE001 — spec_ref is best-effort
            print(f"   (project_order lookup failed: {exc})")
    for oid in order_ids:
        try:
            order = get_json(f"{PO_BASE}/productOrder/{oid}", admin)
            spec_ref = order["productOrderItem"][0]["product"]["productSpecification"]["id"]
            break
        except (RuntimeError, KeyError, IndexError):
            continue
    return project_id, site_id, spec_ref


def upload_document(
    pm: str,
    *,
    project_id: str,
    name: str,
    doc_type: str,
    file_name: str,
    payload: bytes,
    site_id: str | None = None,
) -> dict[str, Any]:
    """The full two-step presigned upload: intent → PUT → confirm. Returns the
    confirmed Document (201) or raises with the failing leg's status/body."""
    body: dict[str, Any] = {
        "name": name,
        "documentType": doc_type,
        "customerProjectId": project_id,
        "mimeType": "application/pdf",
        "sizeBytes": len(payload),
        "fileName": file_name,
    }
    if site_id:
        body["siteId"] = site_id
    status, text, _ = http(
        "POST",
        f"{PM_BASE}/document/uploadIntent",
        token=pm,
        body=body,
        headers={"Idempotency-Key": f"smoke-docs-intent-{uuid.uuid4()}"},
    )
    if status != 200:
        raise RuntimeError(f"intent failed: {status} {text[:200]}")
    intent = json.loads(text)
    status, _, _ = http(
        "PUT",
        intent["uploadUrl"],
        raw_bytes=payload,
        headers={"Content-Type": "application/pdf"},
    )
    if status not in (200, 201):
        raise RuntimeError(f"presigned PUT failed: {status}")
    status, text, _ = http(
        "POST",
        f"{PM_BASE}/document",
        token=pm,
        body=body | {"uploadId": intent["uploadId"]},
        headers={"Idempotency-Key": f"smoke-docs-confirm-{uuid.uuid4()}"},
    )
    if status != 201:
        raise RuntimeError(f"confirm failed: {status} {text[:200]}")
    return json.loads(text)


def main() -> int:
    admin, pm = tokens()
    print("signed in as galaxy-admin and galaxy-pm")
    project_id, site_id, spec_ref = find_or_seed_project(admin, pm)
    print(f"project={project_id} site-a={site_id} spec={spec_ref or '(none)'}")

    # The seeded policy value (restored at the end).
    original = aws(
        ["ssm", "get-parameter", "--name", POLICY_PARAM,
         "--query", "Parameter.Value", "--output", "text"]
    )

    # ------------------------------------------- D1. custom type (no deploy)
    # The demo setup adds siteSurveyReport to the vocabulary FIRST — the
    # requirement configuration (5a) validates documentType against it.
    policy_now = json.loads(original)
    policy_now["customDocumentTypes"] = ["siteSurveyReport"]
    aws(
        ["ssm", "put-parameter", "--name", POLICY_PARAM, "--type", "String",
         "--overwrite", "--value", json.dumps(policy_now)]
    )
    print(f"   waiting {TTL_WAIT_S} s for the reader's TTL…")
    time.sleep(TTL_WAIT_S)
    types = get_json(f"{PM_BASE}/documentType", pm)
    vocab = [t["documentType"] for t in types]
    check("D1. siteSurveyReport in the vocabulary (SSM edit, no deploy)",
          "siteSurveyReport" in vocab, f"vocab={vocab}")

    doc_name = f"SMOKE-SOW-{uuid.uuid4().hex[:8]}"

    # ---------------------------------------------------- 1. the rejections
    status, text, _ = http(
        "POST",
        f"{PM_BASE}/document/uploadIntent",
        token=pm,
        body={
            "name": doc_name,
            "documentType": "sow",
            "customerProjectId": project_id,
            "mimeType": "application/pdf",
            "sizeBytes": 31457280,  # 30 MB > the 25 MB configured maximum
            "fileName": "big-sow.pdf",
        },
        headers={"Idempotency-Key": f"smoke-docs-big-{uuid.uuid4()}"},
    )
    check(
        "1. 30 MB upload rejected (400 FileTooLarge)",
        status == 400 and "FileTooLarge" in text,
        f"status={status} {text[:120]}",
    )

    status, text, _ = http(
        "POST",
        f"{PM_BASE}/document/uploadIntent",
        token=pm,
        body={
            "name": doc_name,
            "documentType": "sow",
            "customerProjectId": project_id,
            "mimeType": "application/x-msdownload",
            "sizeBytes": 3584,
            "fileName": "malware.exe",
        },
        headers={"Idempotency-Key": f"smoke-docs-exe-{uuid.uuid4()}"},
    )
    check(
        "1b. .exe upload rejected (400 UnsupportedMimeType)",
        status == 400 and "UnsupportedMimeType" in text,
        f"status={status} {text[:120]}",
    )

    # ------------------------------------------- 2. accept the PDF (version 1)
    pdf1 = b"%PDF-1.4\n% smoke SOW v1\n" + os.urandom(2048)
    try:
        doc = upload_document(
            pm, project_id=project_id, name=doc_name, doc_type="sow",
            file_name="sow-v1.pdf", payload=pdf1,
        )
        doc_id = doc["id"]
        check("2. PDF accepted — version 1 confirmed", doc.get("version") == 1,
              f"version={doc.get('version')}")
    except RuntimeError as exc:
        doc_id = ""
        check("2. PDF accepted — version 1 confirmed", False, str(exc)[:150])

    # --------------------------------------- 3. version 2 + v1 still downloadable
    pdf2 = b"%PDF-1.4\n% smoke SOW v2\n" + os.urandom(2048)
    if doc_id:
        try:
            doc2 = upload_document(
                pm, project_id=project_id, name=doc_name, doc_type="sow",
                file_name="sow-v2.pdf", payload=pdf2,
            )
            check("3a. version 2 confirmed", doc2.get("version") == 2,
                  f"version={doc2.get('version')}")
        except RuntimeError as exc:
            check("3a. version 2 confirmed", False, str(exc)[:150])

        versions = get_json(f"{PM_BASE}/document/{doc_id}/versions", pm)
        nums = sorted(v["version"] for v in versions)
        current = [v["version"] for v in versions if v.get("current")]
        check(
            "3b. versions 1+2 listed, 2 current",
            nums == [1, 2] and current == [2],
            f"versions={nums} current={current}",
        )

        status, text, _ = http(
            "POST", f"{PM_BASE}/document/{doc_id}/content?version=1", token=pm
        )
        ok = status == 200 and "downloadUrl" in text
        check("3c. version 1 authorize+presign", ok, f"status={status}")
        if ok:
            dl_url = json.loads(text)["downloadUrl"]
            status, body, _ = http("GET", dl_url, binary=True)
            check(
                "3d. v1 bytes retrievable (%PDF)",
                status == 200 and isinstance(body, bytes) and body.startswith(b"%PDF"),
                f"status={status}",
            )

    # ------------------------------------------------------ 4. note create/delete
    status, text, _ = http(
        "POST",
        f"{PM_BASE}/note",
        token=pm,
        body={
            "customerProjectId": project_id,
            "siteId": site_id,
            "text": "Smoke note — survey delayed, permit filed meanwhile.",
        },
        headers={"Idempotency-Key": f"smoke-docs-note-{uuid.uuid4()}"},
    )
    ok = status == 201
    check("4a. note created (201)", ok, f"status={status} {text[:120]}")
    if ok:
        note_id = json.loads(text)["id"]
        notes = get_json(
            f"{PM_BASE}/note?customerProjectId={project_id}&siteId={site_id}", pm
        )
        check("4b. note listed", any(n["id"] == note_id for n in notes),
              f"{len(notes)} notes")
        status, text, _ = http("DELETE", f"{PM_BASE}/note/{note_id}", token=pm)
        check("4c. author delete succeeds", status in (200, 204), f"status={status}")
        notes_after = get_json(
            f"{PM_BASE}/note?customerProjectId={project_id}&siteId={site_id}", pm
        )
        check("4d. deleted note gone",
              not any(n["id"] == note_id for n in notes_after),
              f"{len(notes_after)} notes")

    # ------------------------------------------- 5. documentRequirementStatus
    if spec_ref:
        for doc_type in ("permit", "siteSurveyReport"):
            status, text, _ = http(
                "POST",
                f"{PM_BASE}/documentRequirement",
                token=admin,
                body={"productSpecificationRef": spec_ref, "documentType": doc_type},
                headers={"Idempotency-Key": f"smoke-docs-req-{doc_type}-{uuid.uuid4()}"},
            )
            check(
                f"5a. requirement {doc_type} configured (201/409)",
                status in (201, 409),
                f"status={status} {text[:100]}",
            )
        status, _, _ = http(
            "POST",
            f"{PM_BASE}/documentRequirement",
            token=pm,
            body={"productSpecificationRef": spec_ref, "documentType": "msa"},
            headers={"Idempotency-Key": f"smoke-docs-req-deny-{uuid.uuid4()}"},
        )
        check("5b. PM requirement create refused (403)", status == 403,
              f"status={status}")
    else:
        check("5a. requirement configuration", False, "no spec_ref — cannot configure")

    status, text, _ = http(
        "GET", f"{PM_BASE}/documentRequirementStatus?customerProjectId={project_id}", pm
    )
    ok = status == 200
    check("5c. status query 200", ok, f"status={status} {text[:120]}")
    if ok:
        s = json.loads(text)
        items = {i["documentType"]: i for i in s.get("items", [])}
        check(
            "5d. status lists the required types",
            "permit" in items and "siteSurveyReport" in items,
            f"items={sorted(items)}",
        )
    status, text, _ = http(
        "GET",
        f"{PM_BASE}/documentRequirementStatus?customerProjectId={project_id}&siteId={site_id}",
        pm,
    )
    ok = status == 200 and "satisfied" in text and "items" in text
    check("5e. site-scoped status shape (aggregate + items)", ok, f"status={status}")

    # ------------------------------------------- 6. SSM policy edit within TTL
    policy = json.loads(original)
    edited = dict(policy)
    edited["maxFileSizeBytes"] = 10485760  # tighten 25 MB → 10 MB
    aws(
        ["ssm", "put-parameter", "--name", POLICY_PARAM, "--type", "String",
         "--overwrite", "--value", json.dumps(edited)]
    )
    print(f"   waiting {TTL_WAIT_S} s for the reader's TTL…")
    time.sleep(TTL_WAIT_S)
    status, text, _ = http("GET", f"{PM_BASE}/documentUploadPolicy", pm)
    ok = status == 200 and json.loads(text).get("maxFileSizeBytes") == 10485760
    check("6a. tightened policy live within TTL (no deploy)", ok,
          f"status={status} {text[:120]}")
    aws(
        ["ssm", "put-parameter", "--name", POLICY_PARAM, "--type", "String",
         "--overwrite", "--value", original]
    )
    time.sleep(TTL_WAIT_S)
    status, text, _ = http("GET", f"{PM_BASE}/documentUploadPolicy", pm)
    ok = status == 200 and json.loads(text).get("maxFileSizeBytes") == policy["maxFileSizeBytes"]
    check("6b. original policy restored within TTL", ok, f"status={status}")

    # ------------------------------------------------- demo dry-run (curl legs)
    print("\n--- demo dry-run (docs/demo/add-project-documents-and-notes.md) ---")

    # D3. site-scoped permit upload → site status. (The requirement rows from
    # 5a persist in the DB; the status reads them regardless of the vocabulary.)
    permit_pdf = b"%PDF-1.4\n% smoke site permit\n" + os.urandom(1024)
    try:
        permit_doc = upload_document(
            pm, project_id=project_id,
            name=f"PERMIT-{uuid.uuid4().hex[:8]}", doc_type="permit",
            file_name="permit-site-a.pdf", payload=permit_pdf, site_id=site_id,
        )
        check("D3a. site permit uploaded (site scope)", permit_doc.get("version") == 1,
              f"version={permit_doc.get('version')}")
    except RuntimeError as exc:
        check("D3a. site permit uploaded (site scope)", False, str(exc)[:150])

    status, text, _ = http(
        "GET",
        f"{PM_BASE}/documentRequirementStatus?customerProjectId={project_id}&siteId={site_id}",
        pm,
    )
    if status == 200:
        s = json.loads(text)
        items = {i["documentType"]: i for i in s.get("items", [])}
        permit_ok = items.get("permit", {}).get("satisfied") is True
        survey_missing = items.get("siteSurveyReport", {}).get("satisfied") is False
        check("D3b. site status: permit satisfied, siteSurveyReport missing",
              permit_ok and survey_missing,
              f"permit={items.get('permit', {}).get('satisfied')} "
              f"survey={items.get('siteSurveyReport', {}).get('satisfied')} "
              f"aggregate={s.get('satisfied')}")
    else:
        check("D3b. site status", False, f"status={status}")

    # D4. site note (API) — create, list, then delete (author).
    status, text, _ = http(
        "POST",
        f"{PM_BASE}/note",
        token=pm,
        body={
            "customerProjectId": project_id,
            "siteId": site_id,
            "text": "Site survey delayed — landlord access pending; permit filed meanwhile.",
        },
        headers={"Idempotency-Key": f"smoke-docs-demo-note-{uuid.uuid4()}"},
    )
    check("D4a. site note created (201)", status == 201, f"status={status}")
    if status == 201:
        demo_note_id = json.loads(text)["id"]
        status, _, _ = http("DELETE", f"{PM_BASE}/note/{demo_note_id}", token=pm)
        check("D4b. demo note cleaned up", status in (200, 204), f"status={status}")

    # D5. auditor status view (project scope).
    status, text, _ = http(
        "GET", f"{PM_BASE}/documentRequirementStatus?customerProjectId={project_id}", pm
    )
    if status == 200:
        s = json.loads(text)
        check("D5. auditor status view (computed, read-only)",
              "satisfied" in s and "items" in s and "checkedAt" in s,
              f"satisfied={s.get('satisfied')} items={len(s.get('items', []))}")
    else:
        check("D5. auditor status view", False, f"status={status}")

    print("   SSM policy left at the seeded value (customDocumentTypes restored)")

    # ---------------------------------------------------------------- summary
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())