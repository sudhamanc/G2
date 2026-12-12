"""Pure domain logic — no I/O (tasks 3.1-3.3).

The plan/item state machines (``pending → running → waiting → completed``
with the ``fallout``/``skipped``/``compensating``/``cancelled``/
``rolled_over`` branches), the ready-item computation (hold freezes, skip
makes dependents eligible), the plan/order roll-up, the upstream report
signal mapping table, the PONR-fact computation (monotonic, ancestor-
propagating), the control-callback validation rule table (TM-ORCH-02) and
the amendment diff engine / cancellation plan.
"""
