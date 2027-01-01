"""The document domain + handlers (add-project-documents-and-notes — tasks
3.2/3.4/3.5/4.1/4.2/4.3; design › Handlers).

The ``document`` resource is shaped on TMF667 v4 (name, description, MIME type,
version, authoring ``relatedParty``, retrievable content) extended with the
Galaxy ``documentType`` and the scope references ``customerProjectId`` (required)
with optional ``siteId`` / ``orderId`` (**at most one** — enforced by a CHECK and
re-validated here). Versioning identity is (normalized name, type, scope): a new
upload with the same identity becomes the next version of the same document.

The upload is the two-step presigned flow (ADR-0023): **intent** (policy + Cedar
decided first, presigned PUT for a server-generated staging key) → browser PUTs
the bytes → **confirm** (S3-HEAD re-check with the stored type winning, then one
DSQL transaction: copy → find-or-create header under OCC → immutable version row
→ outbox row). Downloads are 15-minute presigned GETs generated only after the
authorization decision.

Authorization (design › Security / D7 — fail closed): ``manageProjectData`` for
the upload legs and the requirement configuration (the latter **unrestricted
admin only** — platform-wide data, no customer context), ``readProjectData`` for
the reads (collections decided once + row-filtered, items per-item). The policy
service fails closed; **no presigned URL is ever issued before the decision**.
"""

from __future__ import annotations

import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg.errors
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.policy import authorize
from galaxy_common.secrets import SecretLeakError, assert_no_secrets
from pydantic import ValidationError

from project_management import (
    deps,
    domain,
    events,
    projection,
    reads,
    repository,
)
from project_management.config import BASE_PATH, auth_config, documents_bucket_name
from project_management.document_storage import (
    DOWNLOAD_TTL_SECONDS,
    DocumentStorage,
    final_key,
    staging_key,
)
from project_management.models import (
    DocumentContentDownload,
    DocumentCreate,
    DocumentRequirementCreate,
    DocumentRequirementStatus,
    DocumentRequirementStatusItem,
    DocumentRequirementStatusSatisfiedBy,
    DocumentUploadIntentCreate,
    DocumentUploadIntentResult,
)
from project_management.upload_policy import (
    DocumentPolicy,
    effective_vocabulary,
    get_policy_reader,
    list_document_types,
)

__all__ = [
    "compute_requirement_status",
    "create_document",
    "create_document_handler",
    "create_document_requirement",
    "create_document_requirement_handler",
    "create_document_upload_intent",
    "create_document_upload_intent_handler",
    "delete_document_requirement",
    "delete_document_requirement_handler",
    "fetch_delivered_spec_refs",
    "get_document",
    "get_document_content",
    "get_document_content_handler",
    "get_document_handler",
    "get_document_requirement_status",
    "get_document_requirement_status_handler",
    "get_document_upload_policy",
    "get_document_upload_policy_handler",
    "get_document_version",
    "get_document_version_handler",
    "list_document",
    "list_document_handler",
    "list_document_requirement",
    "list_document_requirement_handler",
    "list_document_type",
    "list_document_type_handler",
    "list_document_version",
    "list_document_version_handler",
    "load_project_and_scope",
    "normalize_document_name",
    "validate_scope_shape",
]

_MANAGE_ACTION = "manageProjectData"
_PROJECT_RECORD = "ProjectRecord"

#: An aware epoch floor for the ``satisfiedBy`` deterministic pick (highest
#: ``last_updated``, then id) — aware so the comparison never mixes naive and
#: offset-aware datetimes (``last_updated`` is always set; defensive only).
_EPOCH = datetime.min.replace(tzinfo=UTC)


# --------------------------------------------------------------------------
# Task 3.2 — name normalization + scope helpers
# --------------------------------------------------------------------------


def normalize_document_name(name: str) -> str:
    """The pinned normalization (design › Contracts): Unicode **NFKC**,
    **casefold**, strip leading/trailing whitespace, collapse internal
    whitespace runs to a single space. So ``"SOW-2027"`` ≡ ``"sow-2027"`` while
    ``"SOW-2027"`` ≠ ``"SOW 2027"`` (hyphen and space are distinct)."""
    folded = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(folded.split())


def validate_scope_shape(*, site_id: str | None, order_id: str | None) -> None:
    """At most one of ``siteId`` / ``orderId`` (the D1 scope rule; the DB CHECK
    is the second layer)."""
    if site_id is not None and order_id is not None:
        raise domain.invalid_input("at most one of siteId and orderId is allowed")


def _resolve_scope(
    conn: Any, *, project_id: str, site_id: str | None, order_id: str | None
) -> tuple[str | None, str | None, str]:
    """The belong-to validation + canonical scope. Returns
    ``(site_uuid, order_uuid, scope_key)`` — the canonical UUIDs (from the
    component's own projections) and the ``scope_key`` the header CHECK
    constrains. A site/order that does not belong to the project is a 400
    ``ScopeTargetNotInProject`` (the spec's rejection scenarios)."""
    if site_id is not None:
        site = repository.get_site_by_id(conn, site_id)
        if site is None or str(site["customer_project_id"]) != project_id:
            raise domain.scope_target_not_in_project("siteId")
        site_uuid = str(site["id"])
        return site_uuid, None, f"site:{site_uuid}"
    if order_id is not None:
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None or str(order["customer_project_id"]) != project_id:
            raise domain.scope_target_not_in_project("orderId")
        try:
            order_uuid = str(uuid.UUID(str(order["order_id"])))
        except ValueError:
            raise domain.invalid_input("orderId must be a UUID") from None
        return None, order_uuid, f"order:{order_uuid}"
    return None, None, "project"


# --------------------------------------------------------------------------
# Shared handler helpers
# --------------------------------------------------------------------------


def _actor() -> str:
    """The authenticated principal's verified ``sub`` — the author/creator
    (never client input). Fail closed: a missing principal is a 401."""
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _authorize_manage(project_id: str, target_customer: str) -> None:
    """The per-item ``manageProjectData`` decision (deny → 403 + audit, nothing
    written; VP unavailable → 503 fail closed — D7)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=project_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _storage() -> DocumentStorage:
    return DocumentStorage(s3=deps.get_s3(), bucket=documents_bucket_name())


def _secret_pattern_field(*fields: tuple[str, str | None]) -> str | None:
    """The first user-controlled field whose value matches the platform secret
    guard (:func:`galaxy_common.secrets.assert_no_secrets`) — ``None`` when
    none matches.

    The outbox guard fires on the **full** event envelope, so it cannot say
    which field offended; the envelope carries the user-controlled values
    verbatim, so re-running the same guard field-by-field attributes the
    rejection to the offending field (board m-2245 — decision (b): the 400
    message names the field only, never the value or the pattern)."""
    for name, value in fields:
        if value is None:
            continue
        try:
            assert_no_secrets({name: value}, context=name)
        except SecretLeakError:
            return name
    return None


def _secret_pattern_rejection(*fields: tuple[str, str | None]) -> TmfApiError:
    """Map the guard's :class:`SecretLeakError` (raised inside the command
    transaction, which has already rolled back — nothing stored, no outbox
    row) to the clean 400 ``SecretPatternContent`` naming the offending field
    (board m-2245 — decision (b); design › Error model)."""
    return domain.secret_pattern_content(_secret_pattern_field(*fields))


def load_project_and_scope(
    *, customer_project_id: str, site_id: str | None, order_id: str | None
) -> tuple[str, str, str | None, str | None, str]:
    """Load the project (404 unknown) and resolve the canonical scope
    (belong-to, 400). Returns ``(project_id, customer_external_id, site_uuid,
    order_uuid, scope_key)``."""
    validate_scope_shape(site_id=site_id, order_id=order_id)

    def work(conn: Any) -> tuple[dict[str, Any], str | None, str | None, str]:
        project = repository.get_project_by_id(conn, customer_project_id)
        if project is None:
            raise domain.not_found("customer project", customer_project_id)
        project_id = str(project["id"])
        site_uuid, order_uuid, scope_key = _resolve_scope(
            conn, project_id=project_id, site_id=site_id, order_id=order_id
        )
        return project, site_uuid, order_uuid, scope_key

    project, site_uuid, order_uuid, scope_key = db.transaction(
        work, provider=deps.get_provider()
    )
    return (
        str(project["id"]),
        str(project["customer_external_id"]),
        site_uuid,
        order_uuid,
        scope_key,
    )


def _get_policy() -> DocumentPolicy:
    """The current upload policy (cached ≤30 s; fails closed with 503
    ``PolicyUnavailable`` on a cold-start read failure)."""
    return get_policy_reader().get()


# --------------------------------------------------------------------------
# Task 3.5 — the required-document status computation (pure + read-forward)
# --------------------------------------------------------------------------


def _delivered_spec_refs_for_order(order_client: Any, order_id: str) -> set[str]:
    """The product-spec refs of one order; any read failure is a 503."""
    try:
        resource = order_client.get_order(order_id)
    except Exception as exc:
        # fail-closed 503 (the response carries no upstream detail).
        raise domain.upstream_unavailable() from exc
    refs: set[str] = set()
    for item in resource.get("productOrderItem") or []:
        if not isinstance(item, dict):
            continue
        product = item.get("product")
        if not isinstance(product, dict):
            continue
        spec = product.get("productSpecification")
        if not isinstance(spec, dict):
            continue
        ref = spec.get("id")
        if ref:
            refs.add(str(ref))
    return refs


def fetch_delivered_spec_refs(
    *, order_client: Any, order_rows: list[dict[str, Any]]
) -> set[str]:
    """The read-forward (design › Handlers / read-forward): the project's
    **non-cancelled** linked orders → each order's items'
    ``productSpecification`` refs. Any product-ordering failure (including a 404
    on a linked order) is a 503 ``UpstreamUnavailable`` — a gate that cannot be
    computed is **never** reported as satisfied (the fail-closed gate; #15
    m-1526). The delivered ``OrderClient`` has no batch endpoint, so this is one
    read per active order (bounded by the project's order count), issued
    concurrently with a bounded pool so the wall time does not grow with the
    order count."""
    order_ids = [str(order["order_id"]) for order in order_rows]
    if not order_ids:
        return set()
    if len(order_ids) == 1:
        return _delivered_spec_refs_for_order(order_client, order_ids[0])
    refs: set[str] = set()
    # Each read runs a product-ordering Lambda; dev allows 10 at once in total,
    # and a throttled read fails the whole gate.
    with ThreadPoolExecutor(max_workers=min(4, len(order_ids))) as pool:
        results = pool.map(
            lambda order_id: _delivered_spec_refs_for_order(order_client, order_id),
            order_ids,
        )
        for result in results:
            refs.update(result)
    return refs


def compute_requirement_status(
    *,
    project_id: str,
    site_id: str | None,
    spec_refs: set[str],
    requirement_rows: list[dict[str, Any]],
    project_scope_docs: list[dict[str, Any]],
    site_scope_docs: list[dict[str, Any]],
    checked_at: datetime,
) -> DocumentRequirementStatus:
    """The pure status evaluation (design › Handlers / getDocumentRequirementStatus).

    A required type is **satisfied** when a current-version document of that
    type exists at project scope **or** (site query only) at that site's scope —
    the union reading. ``satisfiedBy`` is a deterministic pick (highest
    ``last_updated``, then id). The aggregate ``satisfied`` is vacuously true
    when no required types are configured (empty configuration is not a gap)."""
    required: dict[str, set[str]] = {}
    for row in requirement_rows:
        ref = str(row["product_specification_ref"])
        if ref in spec_refs:
            required.setdefault(str(row["document_type"]), set()).add(ref)

    items: list[DocumentRequirementStatusItem] = []
    for document_type in sorted(required):
        candidates = [
            doc
            for doc in project_scope_docs
            if str(doc["document_type"]) == document_type
        ]
        if site_id is not None:
            candidates.extend(
                doc
                for doc in site_scope_docs
                if str(doc["document_type"]) == document_type
            )
        satisfied_by: DocumentRequirementStatusSatisfiedBy | None = None
        if candidates:
            pick = max(
                candidates,
                key=lambda doc: (
                    # An aware fallback so the comparison never mixes naive and
                    # offset-aware datetimes (last_updated is always set — the
                    # fallback is defensive only).
                    doc.get("last_updated") or _EPOCH,
                    str(doc["id"]),
                ),
            )
            satisfied_by = DocumentRequirementStatusSatisfiedBy(
                documentId=str(pick["id"]),
                version=int(pick["current_version"]),
            )
        items.append(
            DocumentRequirementStatusItem(
                documentType=document_type,
                satisfied=satisfied_by is not None,
                satisfiedBy=satisfied_by,
                requiredByProductSpecifications=sorted(required[document_type]),
            )
        )
    return DocumentRequirementStatus(
        customerProjectId=project_id,
        siteId=site_id,
        satisfied=all(item.satisfied for item in items),
        checkedAt=checked_at,
        items=items,
    )


# --------------------------------------------------------------------------
# Task 4.1 — the upload legs (intent + confirm)
# --------------------------------------------------------------------------


def create_document_upload_intent(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/document/uploadIntent`` — the
    **intent** leg. Order of operations, each gating the next: parse →
    scope/belong-to → Cedar ``manageProjectData`` (fail closed) → policy check →
    presign. **No event** (an intent stores nothing); a failed intent does not
    consume its idempotency key (the gateway deletes the in-progress record)."""
    if request.json is None:
        raise domain.invalid_input("a document upload intent body is required")
    try:
        body = DocumentUploadIntentCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.name.strip():
        raise domain.invalid_input("name must not be empty")

    # The same clean rejection as confirm (board m-2245 — decision (b)): a
    # secret-pattern free-form field is refused at intent too — before any
    # DB/Cedar/S3 call — so the caller gets the actionable 400 without
    # burning an upload that confirm would reject anyway.
    offending = _secret_pattern_field(("name", body.name), ("fileName", body.fileName))
    if offending is not None:
        raise domain.secret_pattern_content(offending)

    project_id, customer, _site, _order, _scope = load_project_and_scope(
        customer_project_id=body.customerProjectId,
        site_id=body.siteId,
        order_id=body.orderId,
    )
    # Cedar before any S3 call (fail closed — no URL before the decision).
    _authorize_manage(project_id, customer)

    policy = _get_policy()
    if body.documentType not in effective_vocabulary(policy):
        raise domain.unknown_document_type(body.documentType)
    if body.sizeBytes > policy.max_file_size_bytes:
        raise domain.file_too_large(policy.max_file_size_bytes)
    if body.mimeType not in policy.allowed_mime_types:
        raise domain.unsupported_mime_type(body.mimeType)

    upload_id = str(uuid.uuid4())
    storage = _storage()
    _staging_key, upload_url = storage.presign_upload(
        project_id=project_id, upload_id=upload_id, mime_type=body.mimeType
    )
    expires_at = datetime.now(UTC) + timedelta(seconds=DOWNLOAD_TTL_SECONDS)
    result = DocumentUploadIntentResult(
        uploadId=upload_id,
        uploadUrl=upload_url,
        uploadMethod="PUT",
        expiresAt=expires_at,
    )
    return TmfResponse(200, result.model_dump(mode="json"))


def create_document(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/document`` — the **confirm** leg.
    Re-runs validation, Cedar before any S3 call, HEAD re-check with the stored
    type winning, then **copy → one DSQL transaction** (find-or-create header
    under OCC → immutable version row → outbox row); best-effort staging delete
    post-commit. Exactly one outbox row per committed confirm; a rejected
    confirm publishes nothing."""
    if request.json is None:
        raise domain.invalid_input("a document body is required")
    try:
        body = DocumentCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.name.strip():
        raise domain.invalid_input("name must not be empty")

    project_id, customer, site_uuid, order_uuid, scope_key = load_project_and_scope(
        customer_project_id=body.customerProjectId,
        site_id=body.siteId,
        order_id=body.orderId,
    )
    # Cedar before any S3 call (fail closed).
    _authorize_manage(project_id, customer)

    policy = _get_policy()
    if body.documentType not in effective_vocabulary(policy):
        raise domain.unknown_document_type(body.documentType)

    # HEAD the staging object — declared values are never trusted; the stored
    # type wins (HLD question 4).
    try:
        uuid.UUID(body.uploadId)
    except ValueError:
        raise domain.invalid_input("uploadId must be a UUID") from None
    storage = _storage()
    staged_key = staging_key(project_id=project_id, upload_id=body.uploadId)
    head = storage.head(key=staged_key)
    if head is None:
        raise domain.upload_not_found()
    if head.size_bytes > policy.max_file_size_bytes:
        raise domain.file_too_large(policy.max_file_size_bytes)
    if head.mime_type not in policy.allowed_mime_types:
        raise domain.unsupported_mime_type(head.mime_type)
    if head.mime_type != body.mimeType:
        raise domain.invalid_input(
            "the declared MIME type does not match the stored object"
        )

    actor = _actor()
    name_key = normalize_document_name(body.name)
    new_document_id = str(uuid.uuid4())

    def work(conn: Any) -> tuple[dict[str, Any], dict[str, Any], Any]:
        header = repository.get_document_header_by_identity(
            conn,
            name_key=name_key,
            document_type=body.documentType,
            customer_project_id=project_id,
            scope_key=scope_key,
        )
        if header is not None:
            document_id = str(header["id"])
            expected_version = int(header["current_version"])
            new_version = expected_version + 1
        else:
            document_id = new_document_id
            expected_version = None
            new_version = 1

        # Copy staging → final INSIDE the transaction, before the rows that
        # reference the key (idempotent: a re-copy overwrites the same bytes;
        # the OCC retry re-runs this with the recomputed version).
        stored_key = final_key(
            project_id=project_id, document_id=document_id, version=new_version
        )
        storage.copy_staging_to_final(staging_key=staged_key, final_key=stored_key)

        if expected_version is not None:
            bumped = repository.bump_document_header(
                conn,
                document_id=document_id,
                expected_version=expected_version,
                name=body.name,
                description=body.description,
            )
            if not bumped:
                # A concurrent bump moved current_version first — raise the
                # serialization conflict so the whole transaction retries (the
                # loser becomes version N+1).
                raise psycopg.errors.SerializationFailure(
                    "document header version conflict"
                )
        else:
            repository.insert_document_header(
                conn,
                document_id=document_id,
                name=body.name,
                name_key=name_key,
                description=body.description,
                document_type=body.documentType,
                customer_project_id=project_id,
                site_id=site_uuid,
                order_id=order_uuid,
                scope_key=scope_key,
                created_by=actor,
            )

        version_row = repository.insert_document_version(
            conn,
            version_id=str(uuid.uuid4()),
            document_id=document_id,
            version=new_version,
            file_name=body.fileName,
            s3_key=stored_key,
            mime_type=head.mime_type,
            size_bytes=head.size_bytes,
            author=actor,
        )
        header_row = repository.get_document_header_by_id(conn, document_id)
        assert header_row is not None  # pragma: no cover — just written
        outbox = events.write_document_change_event(
            conn,
            header_row=header_row,
            version=new_version,
            version_row=version_row if new_version == 1 else None,
            base_path=BASE_PATH,
        )
        return header_row, version_row, outbox

    try:
        header_row, version_row, outbox = projection.run_transaction(
            work, provider=deps.get_provider()
        )
    except SecretLeakError:
        # The outbox guard fired inside the transaction (the full envelope
        # carries the user-controlled content): the transaction rolled back —
        # nothing stored, no outbox row — and the rejection is the clean 400
        # naming the offending field (board m-2245 — decision (b)).
        raise _secret_pattern_rejection(
            ("name", body.name),
            ("description", body.description),
            ("fileName", body.fileName),
        ) from None
    # Best-effort staging cleanup post-commit (the 1-day lifecycle is the
    # backstop); then publish (the sweeper recovers a failed publish).
    storage.delete_staging(key=staged_key)
    events.publish_rows([outbox], provider=deps.get_provider())

    resource = events.document_to_resource(header_row, version_row, BASE_PATH)
    return TmfResponse(
        201,
        resource,
        headers={"Location": f"{BASE_PATH}/document/{header_row['id']}"},
    )


# --------------------------------------------------------------------------
# Task 4.2 — the document reads
# --------------------------------------------------------------------------


def _current_version_map(
    conn: Any, document_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """The current-version row of each document (grouped by document id, the
    highest version picked — which equals the header's ``current_version``)."""
    versions = repository.list_document_versions_by_ids(conn, document_ids)
    by_doc: dict[str, dict[str, Any]] = {}
    for row in versions:
        doc_id = str(row["document_id"])
        current = by_doc.get(doc_id)
        if current is None or int(row["version"]) > int(current["version"]):
            by_doc[doc_id] = row
    return by_doc


def list_document(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/document`` — headers at their current
    version, filters + paging + ``fields=``."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, domain.DOCUMENT_FIELDS)
    project_filter = reads.parse_filter(request, "customerProjectId")
    site_filter = reads.parse_filter(request, "siteId")
    order_filter = reads.parse_filter(request, "orderId")
    type_filter = reads.parse_filter(request, "documentType")
    scope = reads._authorize_collection()
    project_filter, project_ids = reads._subresource_project_ids(
        customer_project_filter=project_filter, scope=scope
    )

    def work(conn: Any) -> tuple[int, list[dict[str, Any]], dict[str, dict[str, Any]]]:
        total, rows = repository.list_documents(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            site_id=site_filter,
            order_id=order_filter,
            document_type=type_filter,
            project_ids=project_ids,
        )
        version_map = _current_version_map(conn, [str(row["id"]) for row in rows])
        return total, rows, version_map

    total, rows, version_map = db.transaction(work, provider=deps.get_provider())
    items: list[dict[str, Any]] = []
    for row in rows:
        version_row = version_map.get(str(row["id"]))
        if version_row is None:  # pragma: no cover — a header always has v1
            continue
        items.append(events.document_to_resource(row, version_row, BASE_PATH))
    items = reads.apply_fields(items, fields, domain.DOCUMENT_REQUIRED)
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def _get_document_row(document_id: str) -> dict[str, Any]:
    row = db.transaction(
        lambda conn: repository.get_document_header_by_id(conn, document_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("document", document_id)
    return row


def _authorize_document_item(document_id: str, project_id: str) -> str:
    """The per-item ``readProjectData`` decision via the document's project;
    returns the project's customer."""

    def work(conn: Any) -> str | None:
        return reads._project_customer(conn, project_id)

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:  # pragma: no cover — the document's project exists
        raise domain.not_found("customer project", project_id)
    reads.authorize_item(document_id, customer)
    return customer


def get_document(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/document/{id}`` — current-version
    metadata."""
    fields = reads.parse_fields(request, domain.DOCUMENT_FIELDS)
    document_id = str(reads.uuid_or_404(reads.path_id(request, "document")))
    row = _get_document_row(document_id)
    _authorize_document_item(document_id, str(row["customer_project_id"]))
    version_row = db.transaction(
        lambda conn: repository.get_document_version(
            conn, document_id=document_id, version=int(row["current_version"])
        ),
        provider=deps.get_provider(),
    )
    if version_row is None:  # pragma: no cover — a header always has v1
        raise domain.not_found("document version", document_id)
    resource = events.document_to_resource(row, version_row, BASE_PATH)
    return TmfResponse(
        200, reads.apply_fields_one(resource, fields, domain.DOCUMENT_REQUIRED)
    )


def list_document_version(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/document/{id}/versions`` — the
    immutable version history, oldest first, ``current`` flagged."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, domain.DOCUMENT_VERSION_FIELDS)
    document_id = str(reads.uuid_or_404(reads.path_id(request, "document")))
    row = _get_document_row(document_id)
    _authorize_document_item(document_id, str(row["customer_project_id"]))
    current_version = int(row["current_version"])

    def work(conn: Any) -> tuple[int, list[dict[str, Any]]]:
        versions = repository.list_document_versions(conn, document_id=document_id)
        total = len(versions)
        return total, versions[offset : offset + limit]

    total, versions = db.transaction(work, provider=deps.get_provider())
    items = [
        events.document_version_to_resource(
            version_row,
            document_id=document_id,
            base_path=BASE_PATH,
            current=int(version_row["version"]) == current_version,
        )
        for version_row in versions
    ]
    items = reads.apply_fields(items, fields, domain.DOCUMENT_VERSION_REQUIRED)
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def get_document_version(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/document/{id}/versions/{version}`` —
    one version's metadata, unchanged by later versions."""
    fields = reads.parse_fields(request, domain.DOCUMENT_VERSION_FIELDS)
    document_id = str(reads.uuid_or_404(reads.path_id(request, "document")))
    # The {version} segment is the path tail (after /versions).
    segments = [segment for segment in request.path.split("/") if segment]
    version_value = segments[-1] if segments else None
    try:
        version = int(str(version_value))
    except (TypeError, ValueError):
        raise domain.invalid_input("version must be a positive integer") from None
    if version < 1:
        raise domain.invalid_input("version must be a positive integer")

    row = _get_document_row(document_id)
    _authorize_document_item(document_id, str(row["customer_project_id"]))
    version_row = db.transaction(
        lambda conn: repository.get_document_version(
            conn, document_id=document_id, version=version
        ),
        provider=deps.get_provider(),
    )
    if version_row is None:
        raise domain.not_found("document version", f"{document_id}/{version}")
    resource = events.document_version_to_resource(
        version_row,
        document_id=document_id,
        base_path=BASE_PATH,
        current=version == int(row["current_version"]),
    )
    return TmfResponse(
        200, reads.apply_fields_one(resource, fields, domain.DOCUMENT_VERSION_REQUIRED)
    )


def get_document_content(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/document/{id}/content`` — offer a
    15-minute presigned GET for one version (current when ``version`` is
    absent). Authorize first, then presign; the URL is never logged."""
    document_id = str(reads.uuid_or_404(reads.path_id(request, "document")))
    version_raw = request.query.get("version")
    row = _get_document_row(document_id)
    _authorize_document_item(document_id, str(row["customer_project_id"]))

    if version_raw is None:
        version = int(row["current_version"])
    else:
        try:
            version = int(version_raw)
        except ValueError:
            raise domain.invalid_input("version must be a positive integer") from None
        if version < 1:
            raise domain.invalid_input("version must be a positive integer")

    version_row = db.transaction(
        lambda conn: repository.get_document_version(
            conn, document_id=document_id, version=version
        ),
        provider=deps.get_provider(),
    )
    if version_row is None:
        raise domain.not_found("document version", f"{document_id}/{version}")

    download_url = _storage().presign_download(
        key=str(version_row["s3_key"]),
        file_name=str(version_row["file_name"]),
        mime_type=str(version_row["mime_type"]),
    )
    expires_at = datetime.now(UTC) + timedelta(seconds=DOWNLOAD_TTL_SECONDS)
    result = DocumentContentDownload(
        documentId=document_id,
        version=version,
        fileName=str(version_row["file_name"]),
        mimeType=str(version_row["mime_type"]),
        downloadUrl=download_url,
        expiresAt=expires_at,
    )
    return TmfResponse(200, result.model_dump(mode="json"))


def list_document_type(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/documentType`` — the listable
    controlled vocabulary (known set + configured custom types). Any
    authenticated caller; no DSQL/S3 beyond the cached policy read."""
    policy = _get_policy()
    return TmfResponse(200, list_document_types(policy))


def get_document_upload_policy(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/documentUploadPolicy`` — the current
    restrictions for portal client-side pre-checks (canonical enforcement stays
    server-side). Any authenticated caller."""
    policy = _get_policy()
    return TmfResponse(
        200,
        {
            "maxFileSizeBytes": policy.max_file_size_bytes,
            "allowedMimeTypes": policy.allowed_mime_types,
        },
    )


# --------------------------------------------------------------------------
# Task 4.3 — the requirement-config + status routes
# --------------------------------------------------------------------------


def _require_unrestricted_admin() -> None:
    """The requirement-configuration gate: **unrestricted admin only** (the
    delivered ``adminFullAccess`` permit — platform-wide configuration, no
    customer context, so ``manageProjectData``'s customer scoping does not
    apply). A scoped PM (or an M2M client) is refused with a 403."""
    caller = current_caller()
    if caller is None or caller.kind != "user" or "admin" not in caller.roles:
        raise domain.forbidden_requirement_config()


def list_document_requirement(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/documentRequirement`` — admin-scoped
    configuration list."""
    _require_unrestricted_admin()
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, domain.DOCUMENT_REQUIREMENT_FIELDS)
    spec_filter = reads.parse_filter(request, "productSpecificationRef")
    type_filter = reads.parse_filter(request, "documentType")
    total, rows = db.transaction(
        lambda conn: repository.list_document_requirements(
            conn,
            offset=offset,
            limit=limit,
            product_specification_ref=spec_filter,
            document_type=type_filter,
        ),
        provider=deps.get_provider(),
    )
    items = [events.requirement_to_resource(row, BASE_PATH) for row in rows]
    items = reads.apply_fields(items, fields, domain.DOCUMENT_REQUIREMENT_REQUIRED)
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def create_document_requirement(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/documentRequirement`` — admin-scoped
    configuration create. ``documentType`` validated against the vocabulary; a
    duplicate (spec, type) pair is a 409 ``StateConflict``."""
    _require_unrestricted_admin()
    if request.json is None:
        raise domain.invalid_input("a documentRequirement body is required")
    try:
        body = DocumentRequirementCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    policy = _get_policy()
    if body.documentType not in effective_vocabulary(policy):
        raise domain.unknown_document_type(body.documentType)

    requirement_id = str(uuid.uuid4())

    def work(conn: Any) -> dict[str, Any]:
        # Deterministic duplicate pre-check (the unique constraint is the
        # race-safe second layer, caught below).
        existing = repository.get_document_requirement_by_pair(
            conn,
            product_specification_ref=body.productSpecificationRef,
            document_type=body.documentType,
        )
        if existing is not None:
            raise domain.state_conflict(
                f"a requirement for product specification "
                f"'{body.productSpecificationRef}' and type '{body.documentType}' "
                "already exists"
            )
        return repository.insert_document_requirement(
            conn,
            requirement_id=requirement_id,
            product_specification_ref=body.productSpecificationRef,
            document_type=body.documentType,
            enabled=body.enabled,
        )

    try:
        row = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # The race-safe backstop: a concurrent create won the unique constraint.
        raise domain.state_conflict(
            f"a requirement for product specification "
            f"'{body.productSpecificationRef}' and type '{body.documentType}' "
            "already exists"
        ) from None
    resource = events.requirement_to_resource(row, BASE_PATH)
    return TmfResponse(
        201,
        resource,
        headers={"Location": f"{BASE_PATH}/documentRequirement/{requirement_id}"},
    )


def delete_document_requirement(request: TmfRequest) -> TmfResponse:
    """``DELETE /tmf-api/projectManagement/v5/documentRequirement/{id}`` —
    admin-scoped; an unknown id is a 404."""
    _require_unrestricted_admin()
    requirement_id = str(
        reads.uuid_or_404(reads.path_id(request, "documentRequirement"))
    )
    deleted = db.transaction(
        lambda conn: repository.delete_document_requirement(conn, requirement_id),
        provider=deps.get_provider(),
    )
    if not deleted:
        raise domain.not_found("document requirement", requirement_id)
    return TmfResponse(204)


def get_document_requirement_status(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/documentRequirementStatus`` — the
    **computed, read-only** checklist gate. A product-ordering outage yields a
    503 ``UpstreamUnavailable`` — never an empty or false-satisfied status."""
    project_filter = reads.parse_filter(request, "customerProjectId")
    if project_filter is None:
        raise domain.invalid_input("customerProjectId is required")
    project_id = str(reads.uuid_or_404(project_filter))
    site_filter = reads.parse_filter(request, "siteId")

    def work(conn: Any) -> tuple[dict[str, Any], str | None]:
        project = repository.get_project_by_id(conn, project_id)
        if project is None:
            raise domain.not_found("customer project", project_id)
        site_uuid: str | None = None
        if site_filter is not None:
            site = repository.get_site_by_id(conn, site_filter)
            if site is None or str(site["customer_project_id"]) != project_id:
                raise domain.scope_target_not_in_project("siteId")
            site_uuid = str(site["id"])
        return project, site_uuid

    project, site_uuid = db.transaction(work, provider=deps.get_provider())
    # readProjectData per item via the project's customer (fail closed).
    reads.authorize_item(project_id, str(project["customer_external_id"]))

    # The read-forward (non-cancelled orders only — the pinned default) and the
    # current-version document headers (project scope; + site scope for a site
    # query) are independent reads — one transaction for all three, then the
    # concurrent per-order HTTP reads, then the config rows that depend on the
    # delivered specifications.
    def read_inputs(
        conn: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        order_rows = repository.list_orders_for_project(conn, project_id)
        project_docs = repository.list_project_scope_documents(conn, project_id)
        site_docs = (
            repository.list_site_scope_documents(
                conn, customer_project_id=project_id, site_id=site_uuid
            )
            if site_uuid is not None
            else []
        )
        return order_rows, project_docs, site_docs

    order_rows, project_docs, site_docs = db.transaction(
        read_inputs, provider=deps.get_provider()
    )
    active_orders = [
        order for order in order_rows if str(order.get("order_state")) != "cancelled"
    ]
    spec_refs = fetch_delivered_spec_refs(
        order_client=deps.get_order_client(), order_rows=active_orders
    )

    # The enabled configuration rows — read at query time (never cached; the
    # config-immediacy scenario).
    requirement_rows = db.transaction(
        lambda conn: repository.list_enabled_requirements_for_specs(
            conn, sorted(spec_refs)
        ),
        provider=deps.get_provider(),
    )

    status = compute_requirement_status(
        project_id=project_id,
        site_id=site_uuid,
        spec_refs=spec_refs,
        requirement_rows=requirement_rows,
        project_scope_docs=project_docs,
        site_scope_docs=site_docs,
        checked_at=datetime.now(UTC),
    )
    data = status.model_dump(mode="json")
    if data.get("siteId") is None:
        data.pop("siteId", None)  # omitted for project queries (the contract)
    return TmfResponse(200, data)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; the commands carry the gateway)
# --------------------------------------------------------------------------

create_document_upload_intent_handler = tmf_handler(
    create_document_upload_intent,
    idempotency=IdempotencySpec(required=True),
    handler_name="document.uploadIntent",
    auth=auth_config(),
)
create_document_handler = tmf_handler(
    create_document,
    idempotency=IdempotencySpec(required=True),
    handler_name="document.confirm",
    auth=auth_config(),
)
list_document_handler = tmf_handler(
    list_document, handler_name="document.list", auth=auth_config()
)
get_document_handler = tmf_handler(
    get_document, handler_name="document.get", auth=auth_config()
)
list_document_version_handler = tmf_handler(
    list_document_version, handler_name="document.version.list", auth=auth_config()
)
get_document_version_handler = tmf_handler(
    get_document_version, handler_name="document.version.get", auth=auth_config()
)
get_document_content_handler = tmf_handler(
    get_document_content, handler_name="document.content", auth=auth_config()
)
list_document_type_handler = tmf_handler(
    list_document_type, handler_name="documentType.list", auth=auth_config()
)
get_document_upload_policy_handler = tmf_handler(
    get_document_upload_policy,
    handler_name="documentUploadPolicy.get",
    auth=auth_config(),
)
list_document_requirement_handler = tmf_handler(
    list_document_requirement,
    handler_name="documentRequirement.list",
    auth=auth_config(),
)
create_document_requirement_handler = tmf_handler(
    create_document_requirement,
    idempotency=IdempotencySpec(required=True),
    handler_name="documentRequirement.create",
    auth=auth_config(),
)
delete_document_requirement_handler = tmf_handler(
    delete_document_requirement,
    handler_name="documentRequirement.delete",
    auth=auth_config(),
)
get_document_requirement_status_handler = tmf_handler(
    get_document_requirement_status,
    handler_name="documentRequirementStatus.get",
    auth=auth_config(),
)
