-- 0010 — async index for the per-system mapping listing (design §2.1):
-- mappings of a system by status. CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC hub_mapping_system_idx ON hub_mapping (system_id, status);