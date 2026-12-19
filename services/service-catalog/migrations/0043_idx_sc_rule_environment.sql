-- 0043 — async index on the rule collection's environment filter.
CREATE INDEX ASYNC idx_sc_rule_environment ON service_catalog_rule (environment);
