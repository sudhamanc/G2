-- add-project-documents-and-notes (task 2.1; design › Data model): the
-- document **header** — the versioning identity (name_key, document_type, the
-- scope triple) plus the current_version counter (HLD D2). The unique identity
-- index (0061) is the versioning invariant; ``scope_key`` exists because unique
-- indexes treat NULLs as distinct, so the scope triple is folded into one
-- non-null key (CHECK-constrained so it cannot drift). ``description`` is the
-- contract's optional Document.description (the design DDL sketch omitted it;
-- the resource must carry it). Author/creator is the verified JWT sub, never
-- client input.
CREATE TABLE project_document (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name                text NOT NULL,
  name_key            text NOT NULL,
  description         text,
  document_type       text NOT NULL,
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  order_id            uuid,
  scope_key           text NOT NULL,
  current_version     integer NOT NULL DEFAULT 0 CHECK (current_version >= 0),
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  last_updated        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_document_scope
    CHECK (site_id IS NULL OR order_id IS NULL),
  CONSTRAINT ck_project_document_scope_key
    CHECK (scope_key = 'project'
        OR (site_id IS NOT NULL AND scope_key = 'site:' || site_id::text)
        OR (order_id IS NOT NULL AND scope_key = 'order:' || order_id::text))
);
