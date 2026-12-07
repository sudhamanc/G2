"""Completion delivery + the delivery sweeper (design §4.4/§4.5; ADR-0012).

Fast path from the receiver: signed ``POST {callback_url}`` with
``{externalRef, confirmationId, result}`` (``X-Galaxy-Signature`` over
``"<timestamp>.<raw body>"`` with the caller's receiver secret). The
sweeper retries undelivered completions with bounded backoff (60 s
initial, coefficient 2, cap 30 min, max 10 attempts), then
``HubDeliveryExhausted`` metric + audit. The durable completion
primitive (``send_durable_execution_callback_success/failure`` with
``{kind: "result", …}``) runs only for ``hub_caller.mode='durable'``
rows (F-06) — inert until change 6 seeds one.
"""
