-- 0009 — async index for the active-version resolution (design §2.1/§3.6):
-- calls resolve the active version at call time (no invoke-path cache, D6).
-- CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC hub_mapping_active_idx ON hub_mapping (id, status);