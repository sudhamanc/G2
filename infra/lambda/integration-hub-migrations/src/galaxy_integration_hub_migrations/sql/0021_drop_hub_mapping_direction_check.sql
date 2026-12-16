-- 0021 — drop the hub_mapping.direction CHECK before widening it
-- (add-appointment-flowback, design › Data model › 1; D2). The direction enum
-- gains ``notification`` (the inbound appointment notifications). DSQL has no
-- CREATE TYPE and CHECK constraints cannot be altered in place, so the enum is
-- widened by dropping the original inline CHECK (auto-named
-- ``hub_mapping_direction_check`` for the ``direction`` column) and re-adding
-- it in 0022 (NOT VALID) + 0023 (async validate) — the delivered 0013–0015
-- drop/recreate/async-validate precedent. One DDL statement per file.
ALTER TABLE hub_mapping DROP CONSTRAINT hub_mapping_direction_check;