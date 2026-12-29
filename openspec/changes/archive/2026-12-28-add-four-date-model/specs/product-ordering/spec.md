# Spec Delta

## ADDED Requirements

### Requirement: The product order carries a settable expected completion date

A ProductOrder SHALL carry `expectedCompletionDate`, the committed (FOC) completion date set by order operations. The field MUST be accepted in a merge-patch while the order is `acknowledged` or `inProgress`, returned on every read, and refused with a TMF-shaped 400 when malformed; a final-state order MUST refuse the change with a TMF-shaped 409 and stay unchanged.

#### Scenario: The expected completion date is set on an in-progress order

- **GIVEN** order `po-1` in state `inProgress` with no `expectedCompletionDate`
- **WHEN** order operations sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 200 and the order reports `expectedCompletionDate` 2027-02-20 with every other field unchanged

#### Scenario: A malformed expected completion date is rejected

- **WHEN** a merge-patch sets `expectedCompletionDate` to `next week` on an `inProgress` order
- **THEN** the response is 400 with a TMF `Error` body, the order is unchanged and no event is published

#### Scenario: A final-state order refuses the date change

- **GIVEN** order `po-1` is in state `completed`
- **WHEN** a merge-patch sets `expectedCompletionDate` 2027-02-20
- **THEN** the response is 409 with a TMF `Error` body and the order is unchanged

### Requirement: Order date changes are announced as attribute-change events

A merge-patch that changes `expectedCompletionDate` or `requestedCompletionDate` SHALL publish exactly one `ProductOrderAttributeValueChangeEvent` — type `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`, subject the order id, extensions `orderid` and `correlationid` populated, payload carrying the changed dates — committed in the same transaction as the update. A patch that changes no date and a rejected patch MUST publish nothing.

#### Scenario: Setting the expected completion date publishes one event

- **GIVEN** order `po-1` in state `inProgress` with no `expectedCompletionDate`
- **WHEN** a merge-patch sets `expectedCompletionDate` 2027-02-20 with correlation id `corr-1`
- **THEN** exactly one `ProductOrderAttributeValueChangeEvent` is published with type `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`, subject `po-1`, extensions `orderid` `po-1` and `correlationid` `corr-1`, and a payload carrying `expectedCompletionDate` 2027-02-20

#### Scenario: Changing the requested completion date publishes one event

- **GIVEN** order `po-1` in state `inProgress` with `requestedCompletionDate` 2027-03-31
- **WHEN** a merge-patch sets `requestedCompletionDate` to 2027-04-15
- **THEN** exactly one `ProductOrderAttributeValueChangeEvent` is published for `po-1` carrying `requestedCompletionDate` 2027-04-15

#### Scenario: A replay under the same Idempotency-Key publishes no second event

- **GIVEN** a merge-patch with `Idempotency-Key` `k-1` returned 200 and published one `ProductOrderAttributeValueChangeEvent`
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the original result is returned and no second `ProductOrderAttributeValueChangeEvent` is published

#### Scenario: A patch that changes no date publishes nothing

- **GIVEN** order `po-1` in state `inProgress`
- **WHEN** a merge-patch changes only `description`
- **THEN** no `ProductOrderAttributeValueChangeEvent` is published

#### Scenario: A rejected patch publishes nothing

- **WHEN** a merge-patch setting `expectedCompletionDate` is rejected with 400 or 409
- **THEN** no `ProductOrderAttributeValueChangeEvent` is published

### Requirement: Order operations is authorized to set the expected completion date

Setting an order's `expectedCompletionDate` MUST be authorized for callers holding the `orderOperations` role and for administrators; an authenticated caller without that authorization MUST be refused with 403 and a request without a valid token with 401, each with a TMF-shaped error, no change and no event. The decision MUST be made by the platform policy service and fail closed.

#### Scenario: Order operations sets the committed date

- **GIVEN** an authenticated user holding the `orderOperations` role and order `po-1` in state `inProgress`
- **WHEN** the user sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 200, the date is set and one `ProductOrderAttributeValueChangeEvent` is published

#### Scenario: An administrator sets the committed date

- **GIVEN** an authenticated user holding the `admin` role and order `po-1` in state `inProgress`
- **WHEN** the user sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 200 and the date is set

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the `customerProjectManager` role
- **WHEN** the caller sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 403 with a TMF `Error` body, the order is unchanged and no event is published

#### Scenario: An unauthenticated request is refused

- **WHEN** a merge-patch setting `expectedCompletionDate` arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body, the order is unchanged and no event is published

#### Scenario: Policy service unavailability fails closed

- **GIVEN** the platform policy service is unavailable
- **WHEN** a user holding the `orderOperations` role sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 503 with a TMF `Error` body, the order is unchanged and no event is published
