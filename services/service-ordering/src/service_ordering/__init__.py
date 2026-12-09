"""service_ordering — the TMF641 service-ordering component.

Rule-driven decomposition of accepted product orders into TMF641
``ServiceOrder`` resources (dual entry — sync REST command + the
hub-delivered ``ProductOrderCreateEvent`` — over **one** idempotent handler),
the TMF641 state machine, PONR-aware revision and cancellation propagation,
and transactional-outbox events. See the change's ``design.md`` for the
authoritative design and ``README.md`` for the operational surface.
"""
