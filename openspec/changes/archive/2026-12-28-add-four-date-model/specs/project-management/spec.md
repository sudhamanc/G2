# Spec Delta

## ADDED Requirements

### Requirement: Site services and milestones carry the four dates

Every project site, its services and its milestones SHALL expose the four dates — `requestedDate`, `committedDate` (FOC), `forecastDate` and `actualDate` — with the effective SLA basis date and its source (`committed` or `leadTimeFallback`). Requested and committed MUST come from the order and refresh when its date-change event is consumed, forecast MUST be computed or overridden, and actual MUST be recorded at completion.

#### Scenario: An accepted order populates the four dates on the site service and milestone

- **GIVEN** order `po-1` for customer `c-1` with site `site-a`, accepted on 2027-01-15, `requestedCompletionDate` 2027-03-31, no `expectedCompletionDate`, and the platform default lead time of 14 days
- **WHEN** the order's state-change event is consumed
- **THEN** the site service for `po-1` at `site-a` and the milestone of `po-1` report `requestedDate` 2027-03-31, `committedDate` null, `forecastDate` 2027-01-29, `actualDate` null, and SLA basis date 2027-01-29 with source `leadTimeFallback`

#### Scenario: A committed date on the order updates the site service and milestone

- **GIVEN** order `po-1` and its site service with `committedDate` null and fallback basis 2027-01-29
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on `po-1` and the resulting `ProductOrderAttributeValueChangeEvent` is consumed
- **THEN** the site service and the milestone report `committedDate` 2027-02-20 and SLA basis date 2027-02-20 with source `committed`

#### Scenario: Completion records the actual date

- **GIVEN** the site service of `po-1` at `site-a` is in progress with no actual date
- **WHEN** its underlying work completes at 2027-02-10T00:00:00Z and the milestone is achieved
- **THEN** the site service and the milestone report `actualDate` 2027-02-10T00:00:00Z and derived status `complete`

#### Scenario: Direct entry of requested, committed or actual dates is refused

- **WHEN** a caller submits an update setting `requestedDate`, `committedDate` or `actualDate` on a site service or milestone
- **THEN** the request is refused with a TMF-shaped error, the dates are unchanged and no event is published

### Requirement: Lead time is the SLA fallback and the site lead time respects dependencies

Until a committed date is set, a site service's SLA basis SHALL be the order acceptance date plus its product's lead time; a site's is the acceptance date plus the site lead time, and a milestone's the acceptance date plus the longest path across the order's products. Every product's lead time is the configurable platform default lead time (shipped at 14 days); site lead time MUST be the longest path sum over its products' lead times along `reliesOn`/`dependsOn` dependencies.

#### Scenario: Independent products use the platform default lead time

- **GIVEN** the platform default lead time is 14 days, and order `po-1` accepted on 2027-01-15 for site `site-a` carries independent products A and B with no committed date
- **WHEN** the site's dates are computed
- **THEN** the site lead time is 14 days and the site's SLA basis date is 2027-01-29 with source `leadTimeFallback`

#### Scenario: A dependent product extends the site lead time

- **GIVEN** the same order where product B declares an order item relationship `reliesOn` to product A
- **WHEN** the site's dates are computed
- **THEN** the site lead time is 28 days and the site's SLA basis date is 2027-02-12 with source `leadTimeFallback`

#### Scenario: A committed date replaces the fallback basis for the site

- **GIVEN** site `site-a` has a lead-time fallback SLA basis date of 2027-02-12
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on the order
- **THEN** the site's SLA basis date is 2027-02-20 with source `committed`

#### Scenario: A lead-time configuration change applies without deployment to new orders

- **GIVEN** order `po-1` accepted on 2027-01-15 with the 14-day default lead time
- **WHEN** the platform default lead time is changed to 21 days
- **THEN** the site of `po-1` keeps the 2027-01-29 fallback date and a site of an order accepted on 2027-01-20 computes an SLA basis date of 2027-02-10, with no deployment

### Requirement: Sites, services and milestones carry a derived status

Each site service and milestone SHALL carry a derived status in this precedence: `complete` when fulfilled; `cancelled` when its order is cancelled; `rejected` when its order is rejected or failed; `jeopardyHeld` when its order is held; `overdue` when its SLA basis date has passed and is incomplete; `atRisk` when its forecast is later than its SLA basis date, or within the configured at-risk window (default 0, disabled) before it; otherwise `onTrack`. Statuses MUST be derived, never entered.

#### Scenario: A forecast past the committed date shows At-Risk

- **GIVEN** milestone `ms-1` of `proj-1` with SLA basis date 2027-02-20 and effective forecast 2027-02-25
- **WHEN** the milestone is read
- **THEN** it reports derived status `atRisk`

#### Scenario: A forecast on or before the basis is not At-Risk at the 0-day default

- **GIVEN** the at-risk window is at its 0-day default, and milestone `ms-2` has SLA basis date 2027-02-20 and effective forecast 2027-02-18
- **WHEN** the milestone is read
- **THEN** it reports derived status `onTrack`

#### Scenario: A configured at-risk window marks a forecast within it At-Risk

- **GIVEN** the at-risk window is configured to 10 days, and milestone `ms-2` has SLA basis date 2027-02-20 and effective forecast 2027-02-18
- **WHEN** the milestone is read
- **THEN** it reports derived status `atRisk`

#### Scenario: Setting the at-risk window to 0 restores the strict rule

- **GIVEN** the at-risk window is 10 days, milestone `ms-2` (basis 2027-02-20, forecast 2027-02-18) is `atRisk` and milestone `ms-1` (basis 2027-02-20, forecast 2027-02-25) is `atRisk`
- **WHEN** operations sets the at-risk window to 0 days and both milestones are read again
- **THEN** `ms-2` reports `onTrack` and `ms-1` still reports `atRisk`

#### Scenario: Past the SLA basis an incomplete milestone is Overdue, not At-Risk

- **GIVEN** milestone `ms-4` is incomplete with SLA basis date 2027-02-20 and effective forecast 2027-02-25
- **WHEN** the date is 2027-02-21
- **THEN** `ms-4` reports derived status `overdue` and its site service also reports `overdue`

#### Scenario: Completing clears Overdue

- **GIVEN** milestone `ms-4` is Overdue
- **WHEN** all its underlying work completes at 2027-02-22T00:00:00Z
- **THEN** `ms-4` reports derived status `complete` with `actualDate` 2027-02-22T00:00:00Z

#### Scenario: A held order shows Jeopardy (held)

- **GIVEN** order `po-1` of `proj-1` is on hold and its work is incomplete
- **WHEN** its site service and milestone are read
- **THEN** they report derived status `jeopardyHeld`

#### Scenario: A rejected or failed order shows Rejected

- **GIVEN** order `po-2` of `proj-1` is in state `rejected` or `failed`
- **WHEN** its site service and milestone are read
- **THEN** they report derived status `rejected`

#### Scenario: A cancelled order shows Cancelled and never derives Overdue or At-Risk

- **GIVEN** order `po-1` of `proj-1` was cancelled before fulfillment with site `site-a`, an incomplete site service and a milestone, SLA basis date 2027-02-20 and forecast 2027-02-25
- **WHEN** the date is 2027-03-01 and the site service and milestone are read
- **THEN** both report derived status `cancelled`, not `overdue` or `atRisk`, and no `SiteStateChangeEvent` or `MilestoneStateChangeEvent` has been published for the order since its cancellation

#### Scenario: Milestones can be filtered by derived status

- **GIVEN** `proj-1` has milestone `ms-1` at `atRisk` and milestone `ms-3` at `onTrack`
- **WHEN** a caller lists the milestones of `proj-1` filtered by derived status `atRisk`
- **THEN** the response returns only `ms-1` with `X-Total-Count` 1 and `X-Result-Count` 1

### Requirement: Forecasts are dependency-driven and recompute on slippage from events

A site service's effective forecast SHALL be its product's forecast — the later of the order acceptance date and the effective completion of each product it depends on (actual date when complete, else forecast), plus its resolved lead time — and a site's or milestone's forecast the latest effective completion of its services. Slippage MUST recompute downstream and dependent forecasts from events, with no manual curation; unchanged inputs change nothing.

#### Scenario: A dependent product forecasts after its prerequisite

- **GIVEN** order `po-1` accepted on 2027-01-15 for `site-a` with products A and B (platform default lead time 14 days) where B declares `reliesOn` to A
- **WHEN** the site forecast is computed
- **THEN** the site service of A forecasts 2027-01-29, the site service of B forecasts 2027-02-12, and the site and its milestone forecast 2027-02-12

#### Scenario: A late completion recomputes downstream forecasts

- **GIVEN** the same site with both services forecasting as above
- **WHEN** product A's underlying work completes at 2027-02-20T00:00:00Z and the completion event is consumed
- **THEN** the site service of A reports `actualDate` 2027-02-20T00:00:00Z, the site service of B forecasts 2027-03-06, and the site and milestone forecasts become 2027-03-06

#### Scenario: An unrelated product's forecast is unchanged by another's slippage

- **GIVEN** the same site also has independent product C
- **WHEN** product A completes at 2027-02-20T00:00:00Z
- **THEN** product C's forecast remains 2027-01-29

#### Scenario: An early completion recomputes downstream forecasts earlier

- **GIVEN** the same site with services forecasting 2027-01-29 and 2027-02-12
- **WHEN** product A's underlying work completes at 2027-01-20T00:00:00Z
- **THEN** product B's forecast recomputes to 2027-02-03 and the site and milestone forecasts become 2027-02-03

#### Scenario: Redelivered events do not change or duplicate forecasts

- **GIVEN** product A's completion events have been consumed and forecasts recomputed
- **WHEN** the same events are delivered again
- **THEN** the site, service and milestone forecasts are unchanged and no duplicate event is published

### Requirement: A project manager may override a forecast date with a reason

An assigned project manager MAY override the effective forecast date of a site service or milestone with a mandatory reason. The override MUST record actor, time and reason, take precedence over recomputation until changed or cleared, and drive the derived status; clearing MUST restore the computed forecast. Override commands MUST require `Idempotency-Key` and fail closed for unauthorized callers.

#### Scenario: A PM overrides the forecast with a reason and the status updates

- **GIVEN** project manager `pm-1` assigned to the customer of `proj-1`, and milestone `ms-1` with SLA basis 2027-02-20 and computed forecast 2027-02-25 (At-Risk)
- **WHEN** `pm-1` submits a forecast override for `ms-1` with date 2027-02-05 and reason `vendor confirmed earlier delivery`
- **THEN** the response is 200, `ms-1` reports effective forecast 2027-02-05 and derived status `onTrack`, an audit entry records `pm-1`, the date change and the reason, and exactly one `MilestoneStateChangeEvent` is published

#### Scenario: The override survives a recomputation from upstream

- **GIVEN** `ms-1` has an active override of 2027-02-05
- **WHEN** an upstream completion causes its computed forecast to recompute to 2027-03-06
- **THEN** `ms-1`'s effective forecast remains 2027-02-05 and its derived status is unchanged

#### Scenario: Clearing the override restores the computed forecast

- **GIVEN** `ms-1` has an active override of 2027-02-05 and a computed forecast of 2027-03-06
- **WHEN** `pm-1` clears the override
- **THEN** `ms-1` reports effective forecast 2027-03-06, its derived status is recalculated against that forecast, and the clear is audited

#### Scenario: An override without a reason is rejected

- **WHEN** `pm-1` submits an override for `ms-1` with no reason
- **THEN** the response is 400 with a TMF `Error` body and no override is stored

#### Scenario: A duplicate override submission is idempotent

- **GIVEN** an override of `ms-1` was accepted under `Idempotency-Key` `k-1`
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the original result is returned, exactly one override exists and exactly one `MilestoneStateChangeEvent` was published

#### Scenario: An unassigned project manager is refused

- **GIVEN** project manager `pm-9` is not assigned to the customer of `proj-1`
- **WHEN** `pm-9` submits an override for `ms-1`
- **THEN** the response is 403 with a TMF `Error` body and no override is stored

#### Scenario: An unauthenticated override is refused

- **WHEN** an override request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no override is stored

### Requirement: Site and milestone date and status changes are announced as events

Site date or derived-status changes SHALL publish exactly one `SiteStateChangeEvent`, and milestone date or derived-status changes exactly one `MilestoneStateChangeEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the affected resource id as subject, a populated `correlationid`, and be committed in the same transaction as the change; rejected operations and unchanged recomputations MUST publish nothing.

#### Scenario: A site date change publishes a site state-change event

- **GIVEN** site `site-a` of `proj-1` has a site service forecasting 2027-02-25
- **WHEN** an upstream completion event is consumed and the site's forecast changes to 2027-03-06
- **THEN** exactly one `SiteStateChangeEvent` is published with type `galaxy.project-management.SiteStateChangeEvent`, subject the id of `site-a`, the new forecast and a populated `correlationid`

#### Scenario: A milestone date change publishes a milestone state-change event

- **GIVEN** milestone `ms-1` of `proj-1` has effective forecast 2027-02-25
- **WHEN** its effective forecast changes to 2027-03-06
- **THEN** exactly one `MilestoneStateChangeEvent` is published with subject `ms-1`, the new forecast and a populated `correlationid`

#### Scenario: A derived-status change is announced

- **GIVEN** milestone `ms-1` is `onTrack`
- **WHEN** `ms-1` becomes `atRisk`
- **THEN** exactly one `MilestoneStateChangeEvent` is published with subject `ms-1` reporting the new derived status

#### Scenario: A rejected operation publishes nothing

- **WHEN** an override on `ms-1` is rejected with 400
- **THEN** no `SiteStateChangeEvent` and no `MilestoneStateChangeEvent` is published

#### Scenario: A redelivered event does not duplicate announcements

- **GIVEN** the order's date-change event has been consumed and its site and milestone events published
- **WHEN** the same event is delivered again
- **THEN** no further `SiteStateChangeEvent` or `MilestoneStateChangeEvent` is published
