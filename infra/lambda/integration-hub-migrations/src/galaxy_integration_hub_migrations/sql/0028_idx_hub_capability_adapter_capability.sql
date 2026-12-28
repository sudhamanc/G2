-- 0028 — async index for the adapter collection filter by capability
-- (add-capability-registry, design §3.1): serves GET /capabilityAdapter
-- filtered on the typed capability_name column. CREATE INDEX ASYNC per DSQL
-- rule 6 (the migration runner waits for the job before returning). One DDL
-- statement per file.
CREATE INDEX ASYNC hub_capability_adapter_capability_idx
ON hub_capability_adapter (capability_name);
