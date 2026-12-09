-- 0001 — model_registry_profile (design §2). The named runtime model
-- configuration record. ``name`` is the natural key (unique — D4) and the
-- resolution key; ``secret_reference`` is NOT NULL (every profile carries a
-- secret reference — no auth-free type in this change); ``fallback_profile_name``
-- references ``model_registry_profile.name`` (self-reference, validated in the
-- application — D6; no DB foreign key, so the 409/400 can name the referencing
-- records and the cycle check is explicit). Enums are ``text`` + CHECK (DSQL
-- has no CREATE TYPE); every filtered/sorted column is typed.
CREATE TABLE model_registry_profile (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name                  text NOT NULL,
  provider              text NOT NULL,
  base_url              text NOT NULL,
  model_id              text NOT NULL,
  auth_type             text NOT NULL,
  secret_reference      text NOT NULL,
  timeout_seconds       integer NOT NULL,
  max_tokens            integer NOT NULL,
  fallback_profile_name text,
  state                 text NOT NULL DEFAULT 'active',
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_model_registry_profile_name UNIQUE (name),
  CONSTRAINT ck_model_registry_profile_auth CHECK (auth_type IN ('apiKey', 'oauth2ClientCredentials')),
  CONSTRAINT ck_model_registry_profile_state CHECK (state IN ('active', 'inactive')),
  CONSTRAINT ck_model_registry_profile_timeout CHECK (timeout_seconds > 0),
  CONSTRAINT ck_model_registry_profile_tokens CHECK (max_tokens > 0)
);
