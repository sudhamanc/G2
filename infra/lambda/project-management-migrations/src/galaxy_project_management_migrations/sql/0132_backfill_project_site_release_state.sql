-- 0132 — backfill (add-project-hierarchy-model, amended design › Data model,
-- blocker D1; ADR-0036; spec › Project sites registered before the release
-- lifecycle start released). Pre-existing sites were registered by the
-- delivered order-derived behaviour, which placed no release gate on them, so
-- they start released in no release. DML-only file (DSQL rule 9), idempotent (a
-- no-op once every row carries a value): it writes only project_site — no
-- outbox row and no audit entry (a data migration, not a state change;
-- threat-model T4/R2). Runs after the async CHECK validation (0130).
UPDATE project_site
  SET release_state = 'released'
  WHERE release_state IS NULL;
