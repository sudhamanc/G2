This is a maintainer migration of the protected Factory files. The shared task dispatcher cannot grant agents access to their own runtime or permission files. Keep this change out of automated build batches. Use the migration report and independent review for cutover.

## 1. Integrate the shared Factory

- [x] 1.1 [devops-engineer] Configure the isolated release, role profiles and reproducible generation — verify: generation and role checks
- [x] 1.2 [agent-developer] Preserve the existing plugin and support new assignments — verify: synthetic trace parsing and routing checks
- [x] 1.3 [tech-writer] Document cutover, recovery and the existing architecture — verify: links and guidance checks

## 2. Verify continuity

- [x] 2.1 [test-engineer] Check the roster, records, feature scope, telemetry and migration artifacts — verify: local regression checks
- [x] 2.2 [test-engineer] Validate OpenSpec and confirm operator cutover in an approved live session — verify: review operator sign-off before archiving (operator cutover confirmed 2026-12-25; shared factory in use)
