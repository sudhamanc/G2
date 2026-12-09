"""Stub order-intake receiver (tests/stubs/order-intake).

A minimal, deployable stand-in for the product-ordering intake edge
(design section 7, HLD D6): sync ``POST /tmf-api/productOrderingManagement/v5/productOrder``
(idempotent accept on ``Idempotency-Key`` + ``externalId``, minimal validation
with TMF-shaped 400, 201 ``acknowledged``), ``POST .../cancelProductOrder``
(accepts any order reference — stub scope) and an SQS async recorder consumer
running the same idempotent handler. Test infrastructure: retired when
change 4 (product-ordering) lands.
"""
