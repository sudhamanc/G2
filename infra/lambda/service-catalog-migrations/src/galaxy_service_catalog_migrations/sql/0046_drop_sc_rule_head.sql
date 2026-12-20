-- 0046 — drop the old guard table (no FKs reference it; active_rule_id is a
-- plain uuid). One DDL statement per file (DSQL rule 9).
DROP TABLE service_catalog_rule_head;
