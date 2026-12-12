"""The ``orchestration.sweeper`` Lambda — EventBridge Scheduler
reconciliation (rate 5 min, D6).

Raises jeopardy for items past the risk threshold without a step timer
(``GALAXY_JEOPARDY_RISK_THRESHOLD``), clears jeopardy whose due date has
passed or on recovery, and re-invokes unconfirmed starts (the D3 safety
net; execution name + state guard make the re-invoke safe). Every
raise/clear commits with its outbox row. Implemented in task 6.8.
"""
