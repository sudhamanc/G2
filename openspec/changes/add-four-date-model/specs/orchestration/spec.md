# Spec Delta

## ADDED Requirements

### Requirement: Plan items carry requested, committed, forecast and actual dates

Every plan item SHALL expose four dates: `requestedDate` (the order's requested completion date), `committedDate` (the firm order commitment, from the order's `expectedCompletionDate` when order operations sets it), `forecastDate` (computed) and `actualDate` (recorded at completion). Dates MUST follow the order the item fulfills and refresh when its date-change event is consumed; they MUST NOT be settable by any caller.

#### Scenario: Plan built with no committed date exposes requested and computed forecast

- **GIVEN** a plan built for an order accepted on 2027-01-15 with `requestedCompletionDate` 2027-03-31, no `expectedCompletionDate`, and the platform default lead time of 14 days
- **WHEN** a client reads plan item `pi-1`
- **THEN** `pi-1` reports `requestedDate` 2027-03-31, `committedDate` null, `forecastDate` 2027-01-29 and `actualDate` null

#### Scenario: A committed date set on the order flows to items without a rebuild

- **GIVEN** plan items of order `po-1` reporting `requestedDate` 2027-03-31 and `committedDate` null
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on order `po-1` and the resulting `ProductOrderAttributeValueChangeEvent` is consumed
- **THEN** every plan item of `po-1` reports `committedDate` 2027-02-20 and `requestedDate` 2027-03-31, and no second plan is built for the order

#### Scenario: A revision of the requested date updates the items

- **GIVEN** plan items of order `po-1` reporting `requestedDate` 2027-03-31
- **WHEN** a revision changes the order's `requestedCompletionDate` to 2027-04-15 and the resulting event is consumed
- **THEN** every plan item of `po-1` reports `requestedDate` 2027-04-15 and its computed `forecastDate` is unchanged

#### Scenario: Completion records the actual date

- **GIVEN** plan item `pi-1` in state `running` with no actual date
- **WHEN** `pi-1` completes at 2027-02-10T12:00:00Z
- **THEN** `pi-1` reports `actualDate` 2027-02-10T12:00:00Z and a `forecastDate` equal to `actualDate`

#### Scenario: Direct date entry is refused

- **WHEN** a caller submits a command setting `actualDate` or `forecastDate` on plan item `pi-1`
- **THEN** the request is refused with a TMF-shaped error, the item's dates are unchanged, and no event is published

### Requirement: The SLA basis is the committed date with lead time as the fallback

For every plan item the platform SHALL expose an SLA basis date and its source: the committed date when set, otherwise the lead-time fallback — the order acceptance date plus the product's resolved lead time. Until catalog lead-time declarations exist every product's lead time is the configurable platform default lead time (shipped at 14 days, changeable without deployment); the requested date MUST NOT be the SLA basis.

#### Scenario: Fallback applies until a committed date is set

- **GIVEN** order `po-1` accepted on 2027-01-15 with no `expectedCompletionDate` and the platform default lead time of 14 days
- **WHEN** a client reads plan item `pi-1` of `po-1`
- **THEN** `pi-1` reports SLA basis date 2027-01-29 with source `leadTimeFallback`

#### Scenario: A committed date replaces the fallback

- **GIVEN** order `po-1` and plan item `pi-1` with SLA basis 2027-01-29, source `leadTimeFallback`
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on `po-1` and the resulting `ProductOrderAttributeValueChangeEvent` is consumed
- **THEN** `pi-1` reports SLA basis date 2027-02-20 with source `committed`

#### Scenario: The configured default lead time applies to every product

- **GIVEN** the platform default lead time is configured to 21 days
- **WHEN** a plan is built for an order accepted on 2027-01-15 with no committed date
- **THEN** each plan item of the order reports SLA basis date 2027-02-05 with source `leadTimeFallback`

#### Scenario: A lead-time configuration change does not alter an in-flight plan

- **GIVEN** plan `plan-1` built with the 14-day default lead time
- **WHEN** the platform default lead time is changed to 21 days
- **THEN** the items of `plan-1` keep the 2027-01-29 fallback date, and a plan built afterwards for an order accepted on 2027-01-20 uses 2027-02-10, with no deployment

### Requirement: Forecast is computed from lead time and dependencies and recomputes on slippage

The forecast date of a plan item SHALL be computed, never entered: the latest of its product's forecast (the later of the order acceptance date and the effective completion of every product it depends on — actual date when complete, else forecast — plus the product's resolved lead time) and the effective completion of every plan item it depends on. A completed item's forecast equals its actual date; slippage MUST recompute dependent items; unchanged inputs change nothing.

#### Scenario: An independent item forecasts acceptance plus lead time

- **GIVEN** order accepted on 2027-01-15, platform default lead time 14 days, and plan item `pi-a` with no dependencies
- **WHEN** the plan is built
- **THEN** `pi-a` reports `forecastDate` 2027-01-29

#### Scenario: A late completion recomputes every downstream forecast

- **GIVEN** plan items `pi-a`, `pi-b` (depends on `pi-a`) and `pi-c` (depends on `pi-b`) of a product accepted on 2027-01-15 with the 14-day default lead time, all forecasting 2027-01-29
- **WHEN** `pi-a` completes at 2027-02-20T00:00:00Z
- **THEN** `pi-a` reports `actualDate` 2027-02-20T00:00:00Z, `pi-b` and `pi-c` report `forecastDate` 2027-02-20T00:00:00Z, and an item `pi-d` not depending on `pi-a` keeps `forecastDate` 2027-01-29

#### Scenario: An early completion does not move the forecast before the expected delivery date

- **GIVEN** the same plan with all items forecasting 2027-01-29
- **WHEN** `pi-a` completes at 2027-01-20T00:00:00Z
- **THEN** `pi-b` keeps `forecastDate` 2027-01-29

#### Scenario: A dependent product's forecast starts after its prerequisite

- **GIVEN** order accepted on 2027-01-15 with products A and B (platform default lead time 14 days) where B declares an order item relationship `reliesOn` to A
- **WHEN** the plan is built with item `pi-a1` of A and item `pi-b1` of B
- **THEN** `pi-a1` reports `forecastDate` 2027-01-29 and `pi-b1` reports `forecastDate` 2027-02-12

### Requirement: At-Risk is derived from the forecast against the SLA basis and announced as events

A plan item SHALL be At-Risk when its forecast date is later than its SLA basis date while incomplete and not Overdue. A configurable at-risk window (default 0, disabled) MAY also mark an item At-Risk when its forecast lies within that many days before the SLA basis date. Entering At-Risk MUST publish exactly one `PlanItemAtRiskRaisedEvent` and leaving it exactly one `PlanItemAtRiskClearedEvent`, committed with the change.

#### Scenario: A forecast past the committed date raises At-Risk

- **GIVEN** plan item `pi-1` of order `po-1` with `committedDate` 2027-02-20 as its SLA basis and a forecast computed to 2027-02-25
- **WHEN** the derived status is evaluated
- **THEN** `pi-1` reports `atRisk` true and exactly one `PlanItemAtRiskRaisedEvent` is published with type `galaxy.orchestration.PlanItemAtRiskRaisedEvent`, subject `pi-1`, and extensions `orderid` `po-1` and `correlationid` populated

#### Scenario: A forecast on or before the basis is not At-Risk at the 0-day default

- **GIVEN** the at-risk window is at its 0-day default, and item `pi-2` has SLA basis 2027-02-20 and forecast 2027-02-18
- **WHEN** the derived status is evaluated
- **THEN** `pi-2` reports `atRisk` false and no `PlanItemAtRiskRaisedEvent` is published

#### Scenario: A configured at-risk window treats forecasts within it as At-Risk

- **GIVEN** the at-risk window is configured to 10 days, and item `pi-2` has SLA basis 2027-02-20 and forecast 2027-02-18
- **WHEN** the derived status is evaluated
- **THEN** `pi-2` reports `atRisk` true and exactly one `PlanItemAtRiskRaisedEvent` is published for `pi-2`

#### Scenario: Extending the committed date clears At-Risk

- **GIVEN** `pi-1` is At-Risk with SLA basis 2027-02-20 and forecast 2027-02-25
- **WHEN** order operations sets `expectedCompletionDate` to 2027-03-10 on the order of `pi-1` and the resulting event is consumed
- **THEN** `pi-1` reports `atRisk` false and exactly one `PlanItemAtRiskClearedEvent` is published with subject `pi-1` and extensions `orderid` and `correlationid` populated

#### Scenario: Repeated evaluation does not republish an already-raised At-Risk

- **GIVEN** the `PlanItemAtRiskRaisedEvent` for `pi-1` has been published
- **WHEN** the derived status is evaluated again with unchanged dates
- **THEN** `pi-1` remains At-Risk and no second `PlanItemAtRiskRaisedEvent` is published

### Requirement: Overdue is derived and never entered

A plan item SHALL be Overdue when its SLA basis date has passed, the evaluation time is later than that date, and the item is not in a final state; Overdue MUST be derived from dates and states and MUST NOT be enterable by a caller. An Overdue item MUST NOT be At-Risk, and Overdue MUST clear when the item completes or its SLA basis date moves into the future.

#### Scenario: Passing the SLA basis date makes an incomplete item Overdue

- **GIVEN** plan item `pi-1` is At-Risk with SLA basis 2027-02-20 and incomplete, and its forecast is 2027-02-25
- **WHEN** the evaluation time passes 2027-02-20
- **THEN** `pi-1` reports `overdue` true and `atRisk` false, and exactly one `PlanItemAtRiskClearedEvent` is published for `pi-1`

#### Scenario: Completing an Overdue item clears Overdue

- **GIVEN** `pi-1` is Overdue with SLA basis 2027-02-20
- **WHEN** `pi-1` completes at 2027-02-22T00:00:00Z
- **THEN** `pi-1` reports `overdue` false, `actualDate` 2027-02-22T00:00:00Z and derived status `complete`

#### Scenario: Extending the committed date clears Overdue

- **GIVEN** `pi-1` is Overdue with SLA basis 2027-02-20, forecast 2027-02-25 and incomplete
- **WHEN** order operations sets `expectedCompletionDate` to 2027-03-10 on the order of `pi-1`
- **THEN** `pi-1` reports `overdue` false and derived status `onTrack`

#### Scenario: Overdue cannot be entered

- **WHEN** a caller submits a command setting an overdue flag or overdue date on plan item `pi-1`
- **THEN** the request is refused with a TMF-shaped error and `pi-1` is unchanged

#### Scenario: Cancelled and skipped items are never Overdue

- **GIVEN** plan item `pi-1` is cancelled after its SLA basis date 2027-02-20 has passed
- **WHEN** the item is read
- **THEN** `pi-1` reports `overdue` false and derived status `notApplicable`

### Requirement: Jeopardy is raised on forecast slippage, holds and failures

Beyond its step timers, a plan item SHALL be in jeopardy when its forecast date is later than its SLA basis date while not yet Overdue, when its order is held, or when the item is in fallout. Jeopardy MUST clear when the condition ends — forecast on or before the basis, the SLA basis date arriving (the item becomes Overdue), hold released, or the item recovered or completed — announced through the existing jeopardy events, at most one per transition.

#### Scenario: Forecast slippage raises jeopardy

- **GIVEN** plan item `pi-1` of order `po-1` with SLA basis 2027-02-20, no step jeopardy timer, and forecast 2027-02-14
- **WHEN** `pi-1`'s forecast recomputes to 2027-02-25
- **THEN** `pi-1` reports `jeopardy` true and exactly one `PlanJeopardyRaisedEvent` is published with subject `pi-1` and extensions `orderid` `po-1` and `correlationid` populated

#### Scenario: A timer-raised item does not get a second jeopardy event

- **GIVEN** `pi-1` is already in jeopardy from its step timer
- **WHEN** its forecast recomputes to later than its SLA basis date
- **THEN** `pi-1` remains in jeopardy and no second `PlanJeopardyRaisedEvent` is published

#### Scenario: Recovery clears slippage jeopardy

- **GIVEN** `pi-1` is in jeopardy because its forecast is 2027-02-25 against SLA basis 2027-02-20
- **WHEN** order operations sets `expectedCompletionDate` to 2027-03-10 on the order of `pi-1`
- **THEN** `pi-1` reports `jeopardy` false and exactly one `PlanJeopardyClearedEvent` is published with subject `pi-1`

#### Scenario: An Overdue item clears slippage jeopardy

- **GIVEN** `pi-1` is in jeopardy because its forecast is 2027-02-25 against SLA basis 2027-02-20
- **WHEN** the evaluation time passes 2027-02-20
- **THEN** `pi-1` reports `overdue` true and `jeopardy` false, and exactly one `PlanJeopardyClearedEvent` is published with subject `pi-1`

#### Scenario: A held order puts its items in jeopardy

- **GIVEN** order `po-1` with running plan item `pi-1` and forecast on or before its SLA basis
- **WHEN** order operations places `po-1` on hold
- **THEN** `pi-1` reports `jeopardy` true and exactly one `PlanJeopardyRaisedEvent` is published for `pi-1`

#### Scenario: Releasing the hold clears jeopardy

- **GIVEN** order `po-1` is held and `pi-1` is in jeopardy because of the hold
- **WHEN** order operations releases the hold on `po-1`
- **THEN** `pi-1` reports `jeopardy` false and exactly one `PlanJeopardyClearedEvent` is published with subject `pi-1`

#### Scenario: A failed item in fallout is in jeopardy

- **GIVEN** plan item `pi-2` has exhausted its step retries and is in state `fallout`
- **WHEN** the fallout state is recorded
- **THEN** `pi-2` reports `jeopardy` true and exactly one `PlanJeopardyRaisedEvent` is published with subject `pi-2`

#### Scenario: Recovering a fallout item clears jeopardy

- **GIVEN** `pi-2` is in fallout and in jeopardy
- **WHEN** order operations retries `pi-2` and it completes within its SLA basis date
- **THEN** `pi-2` reports `jeopardy` false and exactly one `PlanJeopardyClearedEvent` is published with subject `pi-2`

### Requirement: Plan-item date changes are announced as events

A changed requested, committed, forecast or actual date on a plan item SHALL publish exactly one `PlanItemDateChangeEvent` with the item id as subject, extensions `orderid` and `correlationid` populated, and the changed dates in the payload, committed in the same transaction as the change. Unchanged recomputations and rejected commands MUST publish nothing.

#### Scenario: A recomputed forecast publishes a date-change event

- **GIVEN** plan item `pi-b` depends on `pi-a` and forecasts 2027-01-29
- **WHEN** `pi-a` completes at 2027-02-20T00:00:00Z and `pi-b`'s forecast recomputes to 2027-02-20T00:00:00Z
- **THEN** exactly one `PlanItemDateChangeEvent` is published with type `galaxy.orchestration.PlanItemDateChangeEvent`, subject `pi-b`, the new forecast date and a populated `correlationid`

#### Scenario: A committed-date change publishes one date-change event per affected item

- **GIVEN** order `po-1` has plan items `pi-1` and `pi-2` with no committed date
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on `po-1` and the resulting `ProductOrderAttributeValueChangeEvent` is consumed
- **THEN** one `PlanItemDateChangeEvent` is published for `pi-1` and one for `pi-2`, each reporting the committed date 2027-02-20

#### Scenario: A redelivered event publishes no date-change event

- **GIVEN** the completion of `pi-a` has been applied and its date-change events published
- **WHEN** the same completion event is delivered again
- **THEN** no `PlanItemDateChangeEvent` is published

#### Scenario: A rejected command publishes no date-change event

- **WHEN** a command to change a plan item's actual date is rejected with a TMF-shaped error
- **THEN** no `PlanItemDateChangeEvent` is published

### Requirement: Plan reads expose the four dates, SLA basis and derived status

Plan reads SHALL expose for each item the four dates, the SLA basis date with its source (`committed` or `leadTimeFallback`), the derived date status (`onTrack`, `atRisk`, `overdue`, `complete` or `notApplicable`) and the jeopardy flag, served from event-fed projections. Reads MUST require the orchestration read authorization and disclose nothing to an unauthorized caller.

#### Scenario: Reading a plan item returns dates, basis and derived status

- **GIVEN** `pi-1` with requested date 2027-03-31, committed date 2027-02-20, forecast 2027-02-25 and no actual date
- **WHEN** an authorized caller reads `pi-1`
- **THEN** the response reports the four dates, SLA basis date 2027-02-20 with source `committed`, derived date status `atRisk` and `jeopardy` true

#### Scenario: A caller without orchestration read authorization is refused

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller reads the plan item
- **THEN** the response is 403 with a TMF-shaped error body and no dates, basis or status are disclosed

#### Scenario: An unauthenticated plan read is refused

- **WHEN** a request for a plan item arrives without a valid access token
- **THEN** the response is 401 with a TMF-shaped error body and no item data is disclosed

#### Scenario: The plan graph reflects recomputed dates from the projection

- **GIVEN** a forecast recomputation has been applied to plan `plan-1`
- **WHEN** a client reads the plan
- **THEN** its embedded items carry the recomputed forecast dates and derived statuses from the projection, without querying any execution
