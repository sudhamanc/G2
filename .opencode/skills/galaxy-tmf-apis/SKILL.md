---
name: Galaxy TMF Open APIs
description: TM Forum Open API conventions for Galaxy. Covers the API map per component, TMF630 REST rules, resource fields, ProductOrder/ServiceOrder state machines, TMF688 events and the error model. Load before writing specs, contracts or code for any TMF resource or event.
---

# TMF Open APIs in Galaxy

## API map

| TMF API | Name | Galaxy component | Galaxy role |
|---|---|---|---|
| TMF620 | Product Catalog Management | product-catalog | Owner (product specs; offerings stay in CPQ) |
| TMF633 | Service Catalog Management | service-catalog | Owner (CFS/RFS specs + fulfillment patterns) |
| TMF622 | Product Ordering | product-ordering | Owner (CPQ → Galaxy) |
| TMF679 | Product Offering Qualification | product-ordering | Optional pre-order checks |
| TMF641 | Service Ordering | service-ordering | Owner |
| TMF652 | Resource Ordering | integration-hub | Southbound, where a system supports it |
| TMF640 | Service Activation & Configuration | integration-hub | Southbound, where a system supports it |
| TMF701 | Process Flow | orchestration, project-management | Process/task-flow view of plans |
| TMF637 / TMF638 / TMF639 | Product / Service / Resource Inventory | inventory-sync | Updates sources of truth (simulated) |
| TMF629 / TMF632 / TMF666 | Customer / Party / Account | party-account | References to sources of truth |
| TMF678 | Customer Bill | billing-bridge | Shape reference for NRM integration |
| TMF697 / TMF646 | Work Order / Appointment | project-management | Field work and site visits |
| TMF673 / TMF674 | Geographic Address / Site | party-account | Customer sites |
| TMF672 | User Roles & Permissions | identity-access | Roles and permissions |
| TMF688 | Event Management | event-hub | Hub/listener and event bus |

Use **v5** resource shapes where TM Forum has published them, otherwise v4. Official specifications are published by TM Forum (the `tmforum-apis` GitHub organization hosts many of them). Derive contracts from them rather than inventing fields, and record the version in each contract's `info`.

## TMF630 REST conventions (mandatory)

- **Resources:** every resource has `id`, `href`, `@type`, and `@baseType` / `@schemaLocation` when polymorphic. Use the camelCase resource names from the spec (`productOrder`, `serviceOrder`, `productSpecification`).
- **Base path:** `/tmf-api/<apiName>/v<major>/<resource>`, for example `/tmf-api/productOrderingManagement/v5/productOrder`.
- **Create:** `POST` returns `201 Created` with the resource and a `Location` header. For async acceptance, return `201` with `state: acknowledged`, and drive the rest through events.
- **Read:** `GET /{id}` and `GET` collection with filtering by attribute (`?state=inProgress`), `fields=` attribute selection, `offset`/`limit` paging, and the `X-Total-Count` / `X-Result-Count` headers. Return `206` for partial results where the spec says to.
- **Update:** `PATCH` with `application/merge-patch+json` (optionally `application/json-patch+json`). Only fields the spec marks patchable can change.
- **Delete:** `DELETE` only where the spec allows it. Orders are cancelled through the dedicated cancel resources (`cancelProductOrder`, `cancelServiceOrder`), never deleted.
- **Errors:** the TMF `Error` schema: `code` (required), `reason` (required), `message`, `status`, `referenceError`, `@type`. Map validation failures to 400, authentication to 401, authorization to 403, missing resources to 404, state conflicts to 409 and downstream unavailability to 503.
- **Galaxy extensions:**
  - `Idempotency-Key` header on all commands;
  - `X-Correlation-Id` on every request and response;
  - `externalId` (the CPQ order id) is unique per order and acts as the natural idempotency key.

## Key resource notes

- **ProductOrder** (TMF622):
  - `productOrderItem[]` with `action`: `add | modify | delete | noChange`;
  - `product` with `productSpecification` ref and `productCharacteristic[]`;
  - `place[]` (site);
  - `relatedParty[]` (customer, account manager, CPM);
  - `billingAccount`, `requestedStartDate` / `requestedCompletionDate`;
  - item relationships (`productOrderItemRelationship`: reliesOn, bundles).
- **Characteristics:** keep characteristic values opaque (`jsonb` in storage) but validate them against the product spec's `productSpecCharacteristic` definitions (valueType, cardinality, allowed values) at order acceptance.
- **ServiceOrder** (TMF641): one or more per product order. `serviceOrderItem.service.serviceSpecification` refs CFS/RFS specs from TMF633.

## State machines

**ProductOrder** and **ServiceOrder** (and their items):

```
acknowledged → inProgress → completed
acknowledged → rejected
inProgress  → pending (waiting on customer/info) → inProgress
inProgress  → held (manual hold) → inProgress
inProgress  → failed | partial
any non-final → assessingCancellation → pendingCancellation → cancelled
```

Final states are `completed`, `failed`, `partial`, `cancelled` and `rejected`. Galaxy rolls the order state up from plan-item states (see `galaxy-orchestration`).

## Events (TMF688 + Galaxy envelope)

- **Event names** follow TMF:
  - `ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`, `ProductOrderAttributeValueChangeEvent`, `ProductOrderInformationRequiredEvent`, `ProductOrderDeleteEvent`;
  - `CancelProductOrderCreateEvent`, `CancelProductOrderStateChangeEvent`;
  - and the same pattern for ServiceOrder, ProductSpecification and so on.
- **Payload:** `{ "eventId", "eventTime", "eventType", "correlationId", "event": { "<resourceName>": { ...resource or changed fields } } }`.
- **Envelope:** wrapped in CloudEvents 1.0, with `type = galaxy.<component>.<EventType>`, `source = urn:galaxy:<component>`, `subject = <resource id>`, `datacontenttype = application/json`, plus the extensions `correlationid` and `orderid`.
- **Hub:**
  - `POST /hub` with `{ "callback": "<url>", "query": "eventType=ProductOrderStateChangeEvent" }` returns `201` with the subscription `id`;
  - `DELETE /hub/{id}` unsubscribes;
  - listeners receive `POST /listener/<eventNameCamelCase>`.

  Galaxy implements the hub on top of the EventBridge bus, and external subscribers get HTTP delivery with retries.

## Contract checklist (designer and reviewer)

1. Paths, resource names and fields match the TMF spec version you named.
2. Every operation has examples, security, and `400/401/403/404/409/500` responses using `Error`.
3. Commands declare `Idempotency-Key`, and every operation declares `X-Correlation-Id`.
4. Each AsyncAPI channel lists its event names and links payload schemas to the OpenAPI resource schemas.
5. `npx --yes @redocly/cli lint <file>` is clean.
