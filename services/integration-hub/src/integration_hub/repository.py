"""DSQL work functions (design §2.1/§2.4).

Parameterized SQL for ``db.transaction``: registry create/patch/delete
(entry-row update + version-row insert in one OCC transaction — D6),
mapping CRUD + the activation transaction (retire previous active +
activate target in one transaction), openapi metadata insert with
per-system version assignment, the ``hub_caller`` point read by
``client_id`` (``enabled=true``), the health due-query and the
single-row health-status update.
"""
