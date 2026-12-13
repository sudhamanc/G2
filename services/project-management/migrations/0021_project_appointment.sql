-- 0021 — the appointment table (design §2, D1/D3). Every filter or sort
-- field is a typed column (DSQL rule 5): customer_project_id / site_id FKs,
-- status text + CHECK over the TMF646 enum, valid_for_start / valid_for_end
-- (the upcoming-appointment query sorts on valid_for_start, CHECK end >
-- start). The TMF646 opaque parts — related_party / related_place /
-- related_entity — and the append-only transitions log (#6 D9 pattern) are
-- jsonb, never filtered on. Transition timestamps are typed columns;
-- created_by comes from the verified JWT sub, never from client input (R3).
CREATE TABLE project_appointment (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  category            text,
  description         text,
  status              text NOT NULL DEFAULT 'initialized',
  valid_for_start     timestamptz NOT NULL,
  valid_for_end       timestamptz NOT NULL,
  related_party       jsonb NOT NULL DEFAULT '[]'::jsonb,
  related_place       jsonb NOT NULL DEFAULT '{}'::jsonb,
  related_entity      jsonb NOT NULL DEFAULT '[]'::jsonb,
  transitions         jsonb NOT NULL DEFAULT '[]'::jsonb,
  confirmed_at        timestamptz,
  completed_at        timestamptz,
  failed_at           timestamptz,
  cancelled_at        timestamptz,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_appointment_status
    CHECK (status IN ('initialized', 'confirmed', 'cancelled', 'completed', 'failed')),
  CONSTRAINT ck_project_appointment_window CHECK (valid_for_end > valid_for_start)
);
