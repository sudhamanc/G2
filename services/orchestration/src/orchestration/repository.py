"""Parameterized SQL work functions for ``galaxy_common.db.transaction()``
(task 2.3).

Whole-transaction OCC retry on ``40001``/``OC000`` (jittered backoff, ≤ 5
attempts): plan/item/fallout/revision/order-status writes, the conditional
item start (``WHERE state='pending'`` rowcount guard), the ready-item load,
terminal-state updates with the monotonic ``past_ponr`` true-only guard,
separate small transactions for plan-row roll-ups (the OCC hot spot) and
the conditional outbox publish update. Every filter/``fields=``/paging/
``{id}`` value is a bound parameter, never interpolated (TM-ORCH-09).
"""
