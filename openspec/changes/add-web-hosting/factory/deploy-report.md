# Deploy report — add-web-hosting (dev)

**Stage:** deploy · **Date:** 2026-12-29 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PASS**

This report was written by the reconciliation session, not by a factory run.

## Addresses

- Studio: https://d3ilccxboutahx.cloudfront.net
- Project Portal: https://d1c89ifg7dyng9.cloudfront.net

## Smoke results

The hosting checks in `scripts/smoke-test.mjs` passed on the release.

## Sign-in check (task 3.3)

The project owner signed in on 2026-12-29 (US Eastern) with the seeded `galaxy-admin` user:

| App | Page | Result |
|---|---|---|
| Studio | Orders | Order plans listed, with plan state, jeopardy and Open links |
| Studio | Reference data | Empty list. Dev holds no entries (`X-Total-Count` 0 for both catalogs), so this is correct |
| Project Portal | Unassigned queue | Customer projects listed |

Both apps show "Live updates are not configured" and poll every 30 seconds. That is
the accepted no-live setup (ADR-0047).

The Portal was opened with the admin's shared sign-in session. The `galaxy-pm`
user was not checked in the browser. Its API reads return the 3 `customer-a` projects.

## Open before archiving

This change has no independent code or security review on record, which
AGENTS.md §8.7 requires.

## Cost and cleanup

The web firewall costs about 8 USD a month (ADR-0048). Keep or tear down is the
project owner's decision.
