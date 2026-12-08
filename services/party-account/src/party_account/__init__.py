"""party-account — read-only TMF reference registry (add-party-account).

The component projects Customer (TMF629), PartyRole (TMF632) and Account
(TMF666) references from the registered party system of truth, serves them
with TMF630 conventions, resolves order party contexts, records party
interactions, and keeps the projection current with a scheduled sweep and an
on-demand refresh (one idempotent routine, sync-run records, failure
isolation). Galaxy does not own the sources of truth — sync is the only write
path to the projection (ADR-0010).
"""

__version__ = "0.1.0"
