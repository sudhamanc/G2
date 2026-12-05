"""Dead-letter list/inspect/redrive domain (task 3.5 — second build dispatch).

Live DLQ view: receive-without-delete across active registrations' DLQs
(``consumerId`` filter, in-hub paging), single-message inspect, and redrive
(``MessageId`` matching, ``SendMessage`` of body + attributes back to the
source queue, ``DeleteMessage`` from the DLQ, ``event_redrive_audit`` insert
with ``outcome`` ``redriven``/``failed``, operator subject; unknown message id
→ ``404 NotFound`` with non-empty ``code``/``reason``, nothing touched; a
post-receive failure audits ``failed`` → ``503``, message stays in DLQ.

Implemented in the second build dispatch (tasks 3.5–5.2); the module exists
in this dispatch so the package skeleton matches the design (design ›
Handlers — service layout).
"""
