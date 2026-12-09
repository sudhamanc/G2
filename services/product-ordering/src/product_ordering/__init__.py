"""Product ordering — TMF622 order intake (add-product-ordering).

One service, one HTTP API (``/tmf-api/productOrderingManagement/v5``), two
entry Lambdas over one accept module (design D1/D3):

- :mod:`product_ordering.router` — the HTTP API Lambda entry point
  (``product_ordering.router.handler``), dispatching the 11 contract
  operations to per-route ``tmf_handler`` handlers;
- :mod:`product_ordering.consumer` — the SQS event-source entry
  (``product_ordering.consumer.handler``) running the **same**
  :mod:`product_ordering.accept` module (no idempotency gateway — the
  ``UNIQUE(external_id)`` natural-key guard is the complete redelivery guard
  on the queue path, TM-PO-02).

Pure domain logic lives in :mod:`product_ordering.domain`; SQL in
:mod:`product_ordering.repository`; events in :mod:`product_ordering.events`.
"""
