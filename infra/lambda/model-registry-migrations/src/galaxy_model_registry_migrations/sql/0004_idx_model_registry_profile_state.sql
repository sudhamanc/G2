-- 0004 — async index on the profile state filter (design §2).
CREATE INDEX ASYNC model_registry_profile_state_idx ON model_registry_profile (state);
