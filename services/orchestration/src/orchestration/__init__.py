"""orchestration — the catalog-driven orchestration component.

Turns catalog data into running fulfillment: decomposition + fulfillment
patterns build an **orchestration plan** (stored in Aurora DSQL), each
**plan item runs as its own Lambda Durable Functions execution** (weeks,
never years — one execution per item, never one per order), and the
**plan coordinator** is a plain event-driven Lambda that starts newly
eligible items and rolls order state up from committed rows. Handles
jeopardy, fallout (human actions), amendments (PONR-aware diffs) and
cancellation. See the change's ``design.md`` for the authoritative design
and ``README.md`` for the operational surface.
"""
