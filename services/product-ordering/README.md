# product-ordering

TMF622 v5 order-intake component (skeleton — full README lands with task 9.1).

- HTTP API Lambda: `product_ordering.router.handler`
- Async consumer Lambda: `product_ordering.consumer.handler`
- Base path: `/tmf-api/productOrderingManagement/v5`

## Commands

```bash
uv sync
uv run ruff check services/product-ordering
uv run ruff format --check services/product-ordering
uv run mypy --strict services/product-ordering/src/product_ordering
uv run pytest services/product-ordering/tests -q
```