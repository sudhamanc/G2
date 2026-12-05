"""Demo consumer Lambda (task 5.2 — second build dispatch).

SQS event-source-mapping handler (``batchSize: 1``): parse the EventBridge
event JSON (``detail`` = envelope), dedupe claim via conditional ``PutItem``
on ``galaxy-event-dedupe``, fault check on ``galaxy-event-demo-faults``, and
``correlation_id``/``orderid`` on every processing log. Implemented in the
second build dispatch (tasks 3.5–5.2).
"""
