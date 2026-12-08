"""Event publication: EventSpec construction and the outbox → publish
ordering (design §7, D9 — task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per profile or
binding mutation. The outbox row is written **inside the same DSQL
transaction** as the mutation (:class:`~galaxy_common.events.OutboxWriter`,
``assert_no_secrets`` guarding the full envelope **before** the row is
written — fail closed, T-6), then published right after commit through the
hub publish boundary (ADR-0001) with the dedicated M2M token
(:mod:`model_registry.m2m`). Publication is **at-least-once**: on
``HubPublishError`` the mutation is unaffected (already committed), a
``PublishFailures`` metric is recorded, and the hub sweeper republishes the
row. Envelope invariants: ``source = urn:galaxy:model-registry``, **no
``orderid``** (non-order), ``correlationid`` = the mutation's correlation id
(T-11), ``data.eventId`` == envelope ``id`` == outbox row id.
"""
