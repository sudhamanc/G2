# Deploy report — add-vertical-slice-ui (dev)

**Stage:** deploy · **Date:** 2026-12-29 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PASS**

This report was written by the reconciliation session, not by a factory run. The
archive had stopped because dev had no hosting for the two apps. `add-web-hosting`
(ADR-0048) added it. The evidence receipts were issued on the feature branch before
the merge, so `evidence check` has nothing for `main`. Both reviews passed there.

## Sign-in check

The project owner signed in on 2026-12-29 (US Eastern) with the seeded `galaxy-admin` user:

| App | Page | Result |
|---|---|---|
| Studio | Orders | Order plans listed, with plan state, jeopardy and Open links |
| Studio | Reference data | Empty list. Dev holds no entries (`X-Total-Count` 0 for both catalogs), so this is correct |
| Project Portal | Unassigned queue | Customer projects listed |

Both apps show "Live updates are not configured" and poll every 30 seconds. That is
the accepted no-live setup (ADR-0047).

Not checked in the browser: the order detail page with its plan graph, the fallout
queue and the Portal's project status page. Automated tests cover them, and the APIs
behind the first two lists return 55 plans and 29 fallout tasks.

## Known gap found during the check

The product-order read API does not limit a project manager to assigned customers.
The Portal does not show those orders. The fix is
`scope-order-reads-to-assigned-customers` in
`docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md`.
