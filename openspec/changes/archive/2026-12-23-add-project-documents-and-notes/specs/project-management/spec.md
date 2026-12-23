# Spec Delta

## ADDED Requirements

### Requirement: Documents are attached to projects, sites and orders

The component SHALL expose documents as TMF667-shaped resources (name, description, MIME type, version, authoring party, content reference) attached to a customer project and optionally to one of its sites or one of its product orders. A site or order reference MUST belong to that project, otherwise the attachment SHALL be rejected with a 400 TMF `Error`. Content MUST be retrievable as a download carrying the stored file name and MIME type.

#### Scenario: Project-level document is attached and downloaded

- **WHEN** a document named `SOW-2027` of type `sow` and MIME type `application/pdf` is attached to project `proj-1` with file content, and a caller retrieves its content
- **THEN** the response is 201 on attachment, the document is listed under `proj-1` with no site or order reference, and the content download returns the original file with its name and MIME type

#### Scenario: Site-level document is attached

- **WHEN** a document of type `permit` is attached to project `proj-1`, site `site-a`
- **THEN** the response is 201 and the document is listed when filtering by project `proj-1` and site `site-a`

#### Scenario: Site of another project is rejected

- **WHEN** a document is attached to project `proj-1` naming site `site-x`, which belongs to project `proj-2`
- **THEN** the response is 400 with a TMF `Error` body carrying non-empty `code` and `reason`, and no document is stored

#### Scenario: Order of another customer is rejected

- **WHEN** a document is attached to project `proj-1` naming an order that does not belong to `proj-1`'s project
- **THEN** the response is 400 with a TMF `Error` body and no document is stored

#### Scenario: Missing document returns 404

- **WHEN** a caller retrieves a document id that does not exist
- **THEN** the response is 404 with a TMF `Error` body

### Requirement: Documents are typed against a controlled vocabulary

Every document SHALL carry a non-empty `documentType` drawn from the known set (at least `sow`, `bom`, `msa`, `handoffForm`, `permit`) plus configured custom types. A document with a missing or unregistered type MUST be rejected with a 400 TMF `Error`. The known types SHALL be listable so callers and the portal can offer them.

#### Scenario: Document with a known type is accepted

- **WHEN** a document of type `sow` is attached to project `proj-1`
- **THEN** the response is 201 and the document reports type `sow`

#### Scenario: Unknown type is rejected

- **WHEN** a document is attached to project `proj-1` with type `invoice`
- **THEN** the response is 400 with a TMF `Error` body naming the invalid type, and no document is stored

#### Scenario: Missing type is rejected

- **WHEN** a document is attached to project `proj-1` without a `documentType`
- **THEN** the response is 400 with a TMF `Error` body and no document is stored

### Requirement: Documents are versioned per name, type and scope

Uploading a document whose name, type and attachment scope (project, site, order) match an existing document SHALL create a new version of that document with the version number incremented by one; the previous versions SHALL remain retrievable. A collection listing SHALL show the current (highest) version of each document unless a specific version is requested. Uploading the same name and type at a different scope SHALL create a separate document, not a new version.

#### Scenario: Revised document becomes version 2

- **GIVEN** document `SOW-2027` of type `sow` exists at project scope of `proj-1` as version 1
- **WHEN** a document named `SOW-2027` of type `sow` at the same scope is uploaded with new content
- **THEN** the response is 201, the document reports version 2, a listing of project `proj-1` shows it once with version 2, and version 1's content remains retrievable

#### Scenario: Same name at a different scope is a separate document

- **GIVEN** document `permit-a` of type `permit` exists at site scope of `proj-1`/`site-a`
- **WHEN** a document named `permit-a` of type `permit` is uploaded at site scope of `proj-1`/`site-b`
- **THEN** the response is 201 and two independent documents exist, each at version 1

#### Scenario: A specific version is retrieved

- **GIVEN** document `SOW-2027` has versions 1 and 2
- **WHEN** a caller requests version 1 of that document
- **THEN** the response returns version 1's metadata and content, unchanged by version 2

### Requirement: Uploads enforce file-type and size restrictions

The component SHALL reject a document whose file MIME type is not in the configured allow-list or whose size exceeds the configured maximum, with a 400 TMF `Error` naming the violated restriction, and SHALL store nothing in that case. The allow-list and maximum SHALL be platform configuration changeable without a deployment.

#### Scenario: Oversized file is rejected

- **GIVEN** the configured maximum file size is 25 MB
- **WHEN** a 30 MB file is uploaded to project `proj-1`
- **THEN** the response is 400 with a TMF `Error` body stating the size limit, and no document or content is stored

#### Scenario: Disallowed file type is rejected

- **WHEN** an executable file type is uploaded to project `proj-1`
- **THEN** the response is 400 with a TMF `Error` body stating the disallowed type, and no document or content is stored

#### Scenario: Configuration change takes effect without deployment

- **GIVEN** the allow-list initially permits `application/pdf` only
- **WHEN** operations extend the allow-list to also permit `image/png`, and an image file is then uploaded
- **THEN** the upload succeeds with 201

### Requirement: Document and note commands follow TMF630 conventions with idempotency

Document and note creation SHALL require an `Idempotency-Key` header; a duplicate submission with the same key SHALL return the original result and SHALL NOT create a second resource. Document collections SHALL support filtering by project, site, order and type, `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers, and `fields=` selection. Errors SHALL use the TMF `Error` schema.

#### Scenario: Duplicate document submission is idempotent

- **GIVEN** a document upload with `Idempotency-Key` `k-1` returned 201
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the second submission receives the same status and body as the first, and exactly one document version exists

#### Scenario: Documents are filtered and paged

- **GIVEN** project `proj-1` has documents on `site-a` and `site-b`
- **WHEN** a caller lists documents filtered by project `proj-1` and site `site-a` with `offset=0` and `limit=10`
- **THEN** the response is 200 with only `site-a` documents and `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: Unauthenticated request is refused

- **WHEN** a document or note request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no document or note data is disclosed

### Requirement: Required document types are configuration and gate a checklist status

Operations SHALL be able to configure required document types per product specification. The component SHALL compute a required-document checklist status per project and per site: a required type is satisfied by a current-version document attached at project scope or, for a site's status, at that site's scope; otherwise it is missing. The status SHALL be retrievable, naming each type's satisfied/missing state, and SHALL NOT alter handoff-checklist behavior.

#### Scenario: Missing required type is reported

- **GIVEN** product specification `ps-1` requires types `sow` and `signedHandoffForm`, and project `proj-1` delivers `ps-1` with only a `sow` document attached at project scope
- **WHEN** a caller retrieves the required-document checklist status for `proj-1`
- **THEN** the status lists `sow` as satisfied and `signedHandoffForm` as missing

#### Scenario: Site-scope document satisfies a site's status

- **GIVEN** product specification `ps-1` requires type `permit`, and project `proj-1`'s site `site-a` has a `permit` document attached while `site-b` has none
- **WHEN** a caller retrieves the required-document checklist status for `site-a`
- **THEN** `permit` is satisfied for `site-a`, and the same retrieval for `site-b` lists `permit` as missing

#### Scenario: New version does not un-satisfy a requirement

- **GIVEN** `proj-1` satisfies required type `sow` with version 1
- **WHEN** version 2 of that document is uploaded
- **THEN** the checklist status still reports `sow` as satisfied

#### Scenario: Configuration change is reflected immediately

- **GIVEN** project `proj-1` delivers `ps-1` which had no required types configured
- **WHEN** operations configure `ps-1` to require type `msa`, and the checklist status for `proj-1` is retrieved
- **THEN** `msa` appears as a required type, listed as missing

### Requirement: Generic notes are attachable to projects, sites and orders

The component SHALL expose notes as TMF630-conformant resources: non-empty text, author from the authenticated caller, creation timestamp, and exactly one target — a project, a site of it, or an order of it. A nonexistent or out-of-project target SHALL be rejected with a 400 TMF `Error`. Notes SHALL be immutable; only the author or an unrestricted administrator can delete, others SHALL be refused with a forbidden response. Notes SHALL be listable per target, newest first.

#### Scenario: Note is added on a site and listed

- **WHEN** project manager `pm-1` adds the note "permit inspection moved to Tuesday" to project `proj-1`, site `site-a`, and lists the notes of `site-a`
- **THEN** the response is 201 with the note showing `pm-1` as author and a creation timestamp, and the listing contains the note's text

#### Scenario: Note text is required

- **WHEN** a note is created for project `proj-1` without text
- **THEN** the response is 400 with a TMF `Error` body and no note is stored

#### Scenario: Note on another project's order is rejected

- **WHEN** a note is created for project `proj-1` naming an order of project `proj-2`
- **THEN** the response is 400 with a TMF `Error` body and no note is stored

#### Scenario: Non-author cannot delete a note

- **GIVEN** a note on `proj-1` was authored by `pm-1`
- **WHEN** `pm-2`, an unrestricted administrator of a different customer's scope, requests its deletion
- **THEN** the response is 403 with a TMF `Error` body and the note still exists

#### Scenario: Duplicate note submission is idempotent

- **GIVEN** a note creation with `Idempotency-Key` `k-4` returned 201
- **WHEN** the same request is submitted again with `k-4`
- **THEN** the second submission receives the same status and body, and exactly one note exists

### Requirement: Document and note lifecycle changes are announced as events

Document creation, document new-version creation and note creation or deletion SHALL each publish exactly one event: `DocumentCreateEvent`, `DocumentVersionCreateEvent`, `NoteCreateEvent` and `NoteDeleteEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the resource id as subject, a populated `correlationid` (and `orderid` when order-tied), committed in the same transaction as the change. A rejected operation SHALL publish nothing.

#### Scenario: Document upload publishes exactly one create event

- **WHEN** the first version of a document is attached to project `proj-1`
- **THEN** exactly one `DocumentCreateEvent` is published with type `galaxy.project-management.DocumentCreateEvent`, the document id as subject and a populated `correlationid`

#### Scenario: New version publishes a version event

- **WHEN** version 2 of an existing document is uploaded
- **THEN** exactly one `DocumentVersionCreateEvent` is published reporting the document id and version 2

#### Scenario: Rejected upload publishes nothing

- **WHEN** a document upload is refused with 400 for exceeding the size limit
- **THEN** no document event is published

### Requirement: Documents and notes are scoped to assigned customers

A project manager MUST only be able to read, create or delete documents and notes for projects, sites and orders of customers they are assigned to; access to any other customer's documents or notes SHALL be refused with a forbidden response in the TMF `Error` shape, and no document or note data SHALL be disclosed. Enforcement MUST go through the platform policy service and MUST fail closed.

#### Scenario: Unassigned customer's document is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` retrieves a document attached to a project of customer `c-2`
- **THEN** the response is 403 with a TMF `Error` body and no document metadata or content is disclosed

#### Scenario: Unassigned customer's note is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` lists the notes of a site belonging to a project of customer `c-2`
- **THEN** the response is 403 with a TMF `Error` body and no note data is disclosed

#### Scenario: Policy decision unavailable fails closed

- **GIVEN** the platform policy service is unavailable
- **WHEN** `pm-1` uploads a document to a project of an assigned customer
- **THEN** the request is refused with a forbidden response and nothing is stored