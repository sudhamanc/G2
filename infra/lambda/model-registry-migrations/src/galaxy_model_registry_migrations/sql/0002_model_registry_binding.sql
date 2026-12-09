-- 0002 — model_registry_binding (design §2). The agent name → profile name
-- mapping. ``agent`` is the unique natural key (D4/D5); ``profile_name``
-- references ``model_registry_profile.name`` (validated in the application —
-- D5; no DB foreign key, so the 400/409 can name the offender).
CREATE TABLE model_registry_binding (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  agent        text NOT NULL,
  profile_name text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_model_registry_binding_agent UNIQUE (agent)
);
