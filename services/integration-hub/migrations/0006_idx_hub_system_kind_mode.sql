-- 0006 — async index on the registry collection filters (design §2.1): the
-- kind/mode filters read it. CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC hub_system_kind_mode_idx ON hub_system (kind, mode);