-- 0024 — hub_capability: the capability vocabulary registry
-- (add-capability-registry, design §3.1; ADR-0037). UUID PK, unique
-- lowerCamelCase name (format validated in Python/Pydantic), optional
-- description, actor and timestamps. The inline UNIQUE (name) is the race-safe
-- backstop for duplicate capability names (23505 -> 409). No FK references the
-- name — adapters and routes validate capability membership in Python at save
-- time. One DDL statement per file.
CREATE TABLE IF NOT EXISTS hub_capability (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL,
  description text,
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT hub_capability_name_uk UNIQUE (name),
  CONSTRAINT ck_hub_capability_name CHECK (name <> '')
);
