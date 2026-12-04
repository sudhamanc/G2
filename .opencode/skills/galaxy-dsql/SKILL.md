---
name: Galaxy Aurora DSQL
description: Data-modeling and data-access rules for Aurora DSQL in Galaxy. Covers connections via IAM, OCC retries, supported types (jsonb not indexable), async indexes, sequences, DDL limits, migrations, local testing and the outbox pattern. Load before designing tables or writing data-access code.
---

# Aurora DSQL in Galaxy

Aurora DSQL is Galaxy's serverless, PostgreSQL-compatible system of record. It scales to zero, needs no VPC (IAM-authenticated public endpoint) and uses **optimistic concurrency control (OCC)**. It supports a **subset** of PostgreSQL. Design for that subset.

## Docs (check before relying on a feature)

- Supported data types: https://docs.aws.amazon.com/aurora-dsql/latest/userguide/working-with-postgresql-compatibility-supported-data-types.html
- SQLAlchemy dialect: https://docs.aws.amazon.com/aurora-dsql/latest/userguide/SECTION_program-with-dsql-dialect-for-sqlalchemy.html
- Foreign keys: https://docs.aws.amazon.com/aurora-dsql/latest/userguide/working-with-foreign-key-constraints.html
- Release notes (features keep landing): https://docs.aws.amazon.com/aurora-dsql/latest/userguide/release-notes.html

For anything not listed below (quotas such as rows per transaction or transaction duration, new SQL features), read the docs first. The `aws-database` skill, and the `aurora-dsql` skill when your environment provides one, have more detail.

## Rules

1. **Connections:** IAM auth tokens through the official DSQL connector/dialect (SQLAlchemy dialect or psycopg connector). Never store passwords. Lambdas connect without a VPC. Reuse connections across warm invocations.
2. **OCC:** on serialization conflicts (`SQLSTATE 40001`, DSQL code `OC000`), retry the **whole transaction** with jittered exponential backoff, at most 5 attempts. Put this in `galaxy_common.db.transaction()` and use it everywhere.
3. **Keep transactions small and short.** Hot rows (for example a plan row touched by every item completion) are OCC hot spots. Split them, or update item rows and derive aggregates.
4. **Keys:** UUID primary keys, server-generated with `gen_random_uuid()` or app-generated UUIDv7. Sequences and identity columns need `CACHE 1` or `CACHE` ≥ 65536 (the dialect adds 65536).
5. **Types:** `json` / `jsonb` columns are supported (up to 1 MiB) but **cannot be indexed**. Store TMF characteristic payloads as `jsonb`, and **promote every field you filter, join or sort on** to a typed column (`state`, `customer_id`, `external_id`, `site_id`, `due_date`, …). `text` holds up to 1 MiB. `interval` and `timetz` cannot be indexed.
6. **Indexes:** `CREATE INDEX ASYNC` / `CREATE UNIQUE INDEX ASYNC` (wait for the job to finish). Use unique indexes for natural idempotency keys (for example `product_order(external_id)`).
7. **Unsupported:**
   - `CREATE TYPE`: use `text` + `CHECK` constraints for enums;
   - `TRUNCATE`: use `DELETE`;
   - temporary tables: use CTEs;
   - extensions such as `pgvector`: none are assumed.
8. **Foreign keys are supported.** Their violations are non-retryable, and their OCC conflicts are retryable.
9. **DDL:** one DDL statement per transaction. Never mix DDL and DML in one transaction.
10. **SQL safety:** parameterized statements only. Never build SQL with f-strings or string concatenation. Whitelist caller-supplied sort columns. Tenant and customer ids come from the authenticated context, never from the request body.

## Migrations

- Versioned SQL files in `services/<component>/migrations/NNNN_<name>.sql`, one DDL statement per file section.
- Applied by a small runner in `galaxy_common.db.migrate`, which records versions in a `schema_migrations` table and waits for async index jobs.
- Run at deploy time (CDK custom resource or a deploy step) and in local test setup.
- Each component owns its tables, using a `<component>_` table prefix or a schema per component. Never read another component's tables. Use its API or events.

## Outbox pattern

In the same transaction as the state change, insert `outbox(id uuid, aggregate_id, event_type, payload jsonb, created_at, published_at null)`. After commit, publish to EventBridge and set `published_at`. A scheduled sweeper republishes rows that stay unpublished for more than 1 minute. Consumers deduplicate on the event id.

## Local testing

- **Unit tests:** repositories behind interfaces, using in-memory fakes.
- **Integration tests:** a local PostgreSQL container, restricted to the DSQL-supported subset above (no `CREATE TYPE`, no temp tables, async index statements adapted), plus a **dev DSQL cluster** for cloud integration runs. When local Postgres accepts something DSQL rejects, the DSQL run is the source of truth.
