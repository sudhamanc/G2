# Build notes — add-py-common-library (backend-developer, batch A: groups 1–6)

## 1.2 Dependency audit (AGENTS.md §8.6)

- `uv lock` refreshed the workspace lock with the platform's first runtime
  dependencies (powertools 3.41.0, pydantic 2.14.4, aurora-dsql-python-connector
  0.2.7, psycopg 3.3.9, cloudevents 2.2.0, boto3 1.44.18 — 55 packages resolved).
- Audit command: `uv export --format requirements-txt --no-emit-project --no-dev`
  then `uvx pip-audit -r <export>`.
- Result: **No known vulnerabilities found** (pip-audit, 2026-12-04).
