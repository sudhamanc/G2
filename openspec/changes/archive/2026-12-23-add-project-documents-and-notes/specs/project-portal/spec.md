# Spec Delta

## ADDED Requirements

### Requirement: Documents are uploaded, typed and versioned in the portal

The portal SHALL let a project manager attach a document to a project, one of its sites or one of its orders by selecting the type and uploading a file, and SHALL list a project's documents with name, type, scope, current version, author and upload date, filterable by type and scope. When an upload is rejected, the portal SHALL show the reason (for example file too large or unsupported type) and SHALL NOT list the document.

#### Scenario: Project manager attaches a project document

- **WHEN** `pm-1` attaches a PDF named `SOW-2027` of type `sow` to project `proj-1` from the portal
- **THEN** the documents list shows `SOW-2027` with type `sow`, scope "project", version 1, and the list persists after a page reload

#### Scenario: Rejected upload shows the reason

- **GIVEN** the configured maximum file size is 25 MB
- **WHEN** `pm-1` uploads a 30 MB file to project `proj-1`
- **THEN** the portal shows an error stating the size limit, and no document appears in the list

#### Scenario: Documents are filtered by type

- **GIVEN** project `proj-1` has one `sow` and one `permit` document
- **WHEN** `pm-1` filters the documents list by type `permit`
- **THEN** only the `permit` document is listed

### Requirement: Document versions and downloads are visible in the portal

The portal SHALL show, for a document with multiple versions, its version history, and SHALL let a project manager download the current version and any previous version. A document belonging to another customer SHALL never be listed or reachable.

#### Scenario: Version history and previous-version download

- **GIVEN** document `SOW-2027` has versions 1 and 2
- **WHEN** `pm-1` opens the document and downloads version 1
- **THEN** the portal shows both versions with version 2 marked current, and the downloaded file contains version 1's content

#### Scenario: Another customer's document is unreachable

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` navigates directly to a document id belonging to a project of customer `c-2`
- **THEN** the portal shows an access-refused message and no document metadata or content is displayed

### Requirement: Required-document gaps are shown per project and site

Where product specifications of a project's orders configure required document types, the portal SHALL show, per project and per site, the required-document checklist status: each required type with a satisfied or missing indication, missing types clearly distinguished. The indication SHALL reflect the backend status without manual refresh beyond normal portal live updates.

#### Scenario: Missing required type is flagged

- **GIVEN** project `proj-1` delivers a product specification requiring types `sow` and `signedHandoffForm`, and only `sow` is attached
- **WHEN** `pm-1` opens the project's documents area
- **THEN** `sow` is shown as satisfied and `signedHandoffForm` as missing

#### Scenario: Per-site gap indicator

- **GIVEN** site `site-a` of project `proj-1` lacks a required `permit` document while `site-b` has one
- **WHEN** `pm-1` views the site list or site detail
- **THEN** `site-a` shows the missing `permit` and `site-b` shows all required types satisfied

### Requirement: Notes are addable and visible per project, site and order

The portal SHALL let a project manager add a free-text note to a project, one of its sites or one of its orders, and SHALL show existing notes for that target newest first with author and timestamp. A note added in the portal SHALL be visible to other authorized viewers without a manual page reload, within a few seconds.

#### Scenario: Note is added and persists

- **WHEN** `pm-1` adds the note "permit inspection moved to Tuesday" to site `site-a` of project `proj-1`
- **THEN** the note appears in the site's notes list with `pm-1` as author and a timestamp, and persists after a page reload

#### Scenario: Note appears live to another viewer

- **GIVEN** a second authorized viewer has the notes view of `site-a` open
- **WHEN** `pm-1` adds a note to `site-a`
- **THEN** the note appears in the second viewer's view within a few seconds without a page reload