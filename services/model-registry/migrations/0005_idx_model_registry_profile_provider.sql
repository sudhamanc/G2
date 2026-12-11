-- 0005 — async index on the profile provider filter (design §2).
CREATE INDEX ASYNC model_registry_profile_provider_idx ON model_registry_profile (provider);
