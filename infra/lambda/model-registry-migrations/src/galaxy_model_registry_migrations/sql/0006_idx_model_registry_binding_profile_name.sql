-- 0006 — async index on the binding profile_name (the delete-protection
-- reference check — design §2).
CREATE INDEX ASYNC model_registry_binding_profile_name_idx ON model_registry_binding (profile_name);
