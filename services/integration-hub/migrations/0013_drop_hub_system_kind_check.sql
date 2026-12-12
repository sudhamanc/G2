-- 0013 — drop the hub_system.kind CHECK before widening it (design ›
-- Configuration; task 5.2; ADR-0018 §5). The kind enum gains ``agreement``
-- (the agreement path reads TMF651 Agreements at order intake). DSQL has no
-- CREATE TYPE and CHECK constraints cannot be altered in place, so the enum
-- is widened by dropping the original inline CHECK (auto-named
-- ``hub_system_kind_check`` for the ``kind`` column) and re-adding it in
-- 0014 (NOT VALID) + 0015 (async validate) — the DSQL ADD CONSTRAINT … NOT
-- VALID + ALTER TABLE ASYNC VALIDATE CONSTRAINT pattern. One DDL statement
-- per file (the delivered runner applies one per transaction).
ALTER TABLE hub_system DROP CONSTRAINT hub_system_kind_check;