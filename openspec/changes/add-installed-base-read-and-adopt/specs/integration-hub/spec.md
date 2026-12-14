# Spec Delta

## ADDED Requirements

### Requirement: Invoke query-parameter substitution makes filtered collection reads expressible

The hub SHALL let a registered operation declare query parameters, each mapping a query-parameter name to a payload field name. At invoke time the hub MUST append each declared parameter, URL-encoded, only when its payload field is present and non-empty; absent or empty fields MUST be omitted, so one operation serves filtered and unfiltered reads. The SSRF guard MUST validate the fully-built URL before any request is sent.

#### Scenario: A filtered collection read is invoked with payload fields appended as query parameters

- **GIVEN** a registered inventory system whose operation declares method `GET`, path `/tmf-api/inventoryManagement/v5/serviceInventory`, and query parameters mapping `customerId` to payload field `customerId`, `siteId` to payload field `siteId`, `state` to payload field `state`, `offset` to payload field `offset` and `limit` to payload field `limit`
- **WHEN** a component invokes it with payload `{ "customerId": "cust-1", "siteId": "site-1", "state": "active", "offset": 0, "limit": 10 }`
- **THEN** the hub sends `GET <base endpoint>/tmf-api/inventoryManagement/v5/serviceInventory?customerId=cust-1&siteId=site-1&state=active&offset=0&limit=10` and returns the system's response with status `completed`

#### Scenario: An absent filter field omits its query parameter

- **GIVEN** the same operation as above
- **WHEN** a component invokes it with payload `{ "customerId": "cust-1", "offset": 0, "limit": 10 }` and no `siteId` or `state`
- **THEN** the hub sends the request without `siteId` or `state` query parameters and the call proceeds

#### Scenario: Query parameter values are URL-encoded

- **GIVEN** the same operation as above
- **WHEN** a component invokes it with payload `{ "customerId": "cust 1&x=2" }`
- **THEN** the request query carries the encoded value `customerId=cust%201%26x%3D2` and no additional parameter is injected

#### Scenario: The SSRF guard validates the fully-built URL

- **GIVEN** a registered system whose base endpoint is an https URL on a registered host
- **WHEN** a filtered collection read is invoked with query parameters
- **THEN** the SSRF guard validates the fully-built URL against the registry entry's base endpoint and a call to a non-registered host is impossible regardless of the query parameters

### Requirement: Query-parameter declarations are save-time validated and backward compatible

A registry save declaring a query parameter whose payload-field mapping is not a non-empty payload field name MUST be rejected with a TMF-shaped 400 and no entry created or changed. Operations without declared query parameters MUST behave exactly as before this capability existed.

#### Scenario: An invalid query-parameter declaration is rejected at save time

- **WHEN** a registry save declares a query parameter whose payload-field mapping is missing or empty
- **THEN** the response has status 400 with a TMF-shaped error body naming the invalid declaration, and no entry is created or changed

#### Scenario: Operations without query parameters are unchanged

- **GIVEN** a registered system whose operation declares no query parameters
- **WHEN** the operation is invoked
- **THEN** the target URL is the registry entry's base endpoint followed by the operation path verbatim (with any path-parameter substitution per the existing behavior), exactly as before this capability existed