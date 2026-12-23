# Proposal

## Why

Enterprise delivery runs on documents: signed SOWs, bills of materials, MSAs, site permits and handoff forms. Today the platform has no way to attach, version or enforce those documents, and no place for a PM to leave context notes on an order, site or project (OM-PM-11/12/13). Without required-document gating, the sales-to-operations handoff can pass while mandatory artifacts are missing, and without notes, the reason behind a decision is lost when the PM who made it moves on.

## What Changes

- Add a **Document** resource to project management, shaped on **TMF667** and REST-exposed under TMF630 conventions: typed (e.g. `sow`, `bom`, `msa`, `handoffForm`, `permit`, plus configured custom types), versioned (uploading a new version of the same name+type at the same scope increments its version), scoped to a customer project, optionally a site of that project, or a product order of the project, with the file content carried on the document.
- Enforce **file-type and size restrictions** at upload: an allow-list of MIME types and a maximum file size, both platform configuration with sensible defaults; violations are rejected with a TMF `Error` and nothing is stored.
- Add **required-document configuration**: operations can declare, per product specification (the product context of an order), which document types are required for a project/site delivering it. The component computes a **required-document checklist status** per project and per site: each configured required type, satisfied when a current-version document of that type is attached at the project level or the site's level. This status is a queryable gate that the handoff checklist (`add-pm-assignment-and-checklists`, roadmap #15) and the portal consume; this change does not modify checklist behavior itself.
- Add a generic **Note** resource (TMF630-style, custom entity per OM-PM-13's fallback): free-text notes attached to a project, a site or a product order, authored by the calling user with a creation timestamp, listable per entity and deletable by their author. One notes entity covers all three levels; no external notes service is integrated.
- Publish events for both resources (`DocumentCreateEvent`, `DocumentVersionCreateEvent`, `NoteCreateEvent`, `NoteDeleteEvent`) so the portal updates live and downstream consumers (checklist gating, notifications) can react.
- Extend the **Project Portal** (strictly additive): an upload/documents area with type filter, version history and download; a required-documents gap indicator per project and site; and a notes panel per project, site and order.
- All document and note access is scoped to the caller's assigned customers, reusing the existing fail-closed project scoping rules.

## Capabilities

### New Capabilities

None — both behaviors extend existing capabilities.

### Modified Capabilities

- `project-management`: ADDED requirements only — Document resource (TMF667-shaped, typed, versioned, scoped to project/site/order, file-type and size restrictions), required-document configuration and checklist-status computation, Note resource (generic notes on order, site, project), and events for both. No existing requirement is changed or removed.
- `project-portal`: ADDED requirements only — document upload/typed list/version/download in the portal, required-document gap indicator, notes panel. The existing "Documents are viewable and downloadable" requirement is left untouched.

## Impact

- **TMF APIs:** TMF667 (Document) — v4 resource shape as the basis, extended with type, scope references and version semantics; TMF630 REST conventions on both new resources; no other TMF API changes.
- **Contracts:** new OpenAPI 3.1 for the document and note resources under the project-management component; AsyncAPI 3.0 channels for the four new events.
- **Events:** `galaxy.project-management.DocumentCreateEvent`, `DocumentVersionCreateEvent`, `NoteCreateEvent`, `NoteDeleteEvent`, outbox-committed with the state change; consumed live by the portal and optionally by the notification service (roadmap #17).
- **Data:** new document (and document-version content reference), document-requirement configuration, and note records; document content stored outside the database with a reference kept on the resource.
- **UIs:** Project Portal documents area, required-document indicators and notes panel. No Studio changes (document-type vocabulary and restrictions are platform configuration; the required-types configuration is exposed via the project-management API — a Studio screen, if wanted, can follow separately).
- **Agents/MCP tools:** none new in this change (project-status agent may surface document gaps later; out of scope here).
- **Simulators:** none.

### Out of scope

- Handoff-checklist behavior changes (owned by `add-pm-assignment-and-checklists`, #15); this change only provides the queryable required-document gate.
- Archetype-keyed required-document types (archetype registry, roadmap #1 of the consolidation initiative) — required types ship keyed to product specifications.
- An enterprise document or notes service integration (OM-PM-13's "if available" branch) — the generic entity is the delivered behavior.
- Studio screens for required-document configuration; full-text search of document content; virus scanning; virus/DLP pipelines; OCR.
- Order-lifecycle semantics for documents/notes (cancelling an order does not delete its documents or notes).

### Assumptions

- Required document types are configuration keyed to product specifications; when the archetype registry lands, required types can be re-keyed to archetypes without a contract break (configuration data only).
- Document versioning is per name + type + scope: a new upload with the same document name, type and scope is a new version of the same document; a different name or type is a separate document.
- File-type allow-list and maximum size are platform configuration with defaults (allow-list covering common office, image and PDF types; 25 MB per file); operations can change them without a deploy.
- Notes are immutable after creation; the author (or an admin) can delete their own notes.
- Document upload and note creation are interactive, synchronous operations; OM-PM-11..13 do not require an async intake path, so no queue-based variant is specified.
- `add-pm-assignment-and-checklists` (#15) consumes the required-document status as-is; if it lands first, it integrates in its own change.

### Demo story

A PM signs into the Project Portal, attaches a versioned SOW at project level and a site permit at site level — the portal rejects a 40 MB file and an `.exe` with clear TMF error messages, then accepts the PDF. She uploads a revised SOW and the version badge on the document list goes 1 → 2 while version 1 stays downloadable. The site-level required-documents indicator shows `permit` satisfied but `siteSurveyReport` missing; she adds a note on the site explaining the delay, which appears instantly in her open view. An auditor view (API) shows the required-document checklist status listing the unsatisfied type — the exact gate the handoff checklist will consume.