"""The six command handlers, shared by the router and the coordinator.

``POST /planBuildingTrigger`` (thin wrapper over the shared plan-building
module), amendment and cancellation (PONR-aware; control callbacks via
``lambda:SendDurableExecutionCallbackSuccess`` on the item's ``callback_id``
— the execution re-validates on receipt, TM-ORCH-02), hold/unhold and the
fallout actions (``retry``/``skip``/``compensate``/``cancel``). All commands
through the shared ``IdempotencyGateway``; all state changes in one
OCC-retried transaction with their outbox rows. Implemented in task 4.4.
"""
