"""The TMF701 read surface — served from the plan tables and the
order-status roll-up only, never by querying durable executions (D10).

``GET /processFlow`` (+ ``/{id}`` with the embedded ``job[]`` graph and
``/{id}/job``), ``GET /job`` (+ ``/{id}``), ``GET /falloutTask`` (+ ``/{id}``)
and ``GET /orderStatus/{orderId}``: TMF630 paging (``offset``/``limit``,
``X-Total-Count``/``X-Result-Count``), ``fields=`` allow-lists as
post-query projection, UUID-validated ``{id}``. Implemented in task 4.2.
"""
