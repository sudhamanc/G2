# Spec Delta

## ADDED Requirements

### Requirement: Invoke path-parameter substitution makes read-by-id operations expressible

The hub SHALL let a registered operation declare path parameters mapping each `{name}` placeholder in the operation's path to a payload field name. At invoke time the hub MUST resolve each placeholder from the payload, URL-encode the value and substitute it into the path before the SSRF guard validates the resulting URL; the target host is always the registry entry's base endpoint. The invoke wire shape, authentication and idempotency are unchanged.

#### Scenario: A read-by-id operation is invoked with the payload value substituted into the path

- **GIVEN** a registered system whose base endpoint is an https URL and whose operation declares method `GET`, path `/tmf-api/agreementManagement/v5/agreement/{id}`, completion mode `sync`, and path parameters mapping `id` to the payload field `agreementId`
- **WHEN** a component invokes that operation with payload `{ "agreementId": "agr-1" }`
- **THEN** the hub sends `GET <base endpoint>/tmf-api/agreementManagement/v5/agreement/agr-1` and returns the system's response with status `completed`

#### Scenario: A substituted value is URL-encoded

- **GIVEN** a registered operation whose path contains `{id}` mapped to payload field `agreementId`
- **WHEN** the operation is invoked with payload `{ "agreementId": "agr 1" }`
- **THEN** the request path carries the encoded value `agr%201` in the substituted segment

#### Scenario: Operations without path parameters are unchanged

- **GIVEN** a registered operation with no path parameters and a path containing no placeholders
- **WHEN** a component invokes it
- **THEN** the target URL is the entry's base endpoint followed by the operation path verbatim, exactly as before this behavior existed

#### Scenario: An invalid path-parameter declaration is rejected at save time

- **WHEN** a registry save declares an operation whose path contains a `{name}` placeholder with no matching path-parameters entry, or whose path-parameters value is not a non-empty payload field name
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending operation, and no entry is created or changed

#### Scenario: A missing or empty payload value fails the invoke without calling the target

- **GIVEN** a registered operation whose path contains `{id}` mapped to payload field `agreementId`
- **WHEN** the operation is invoked with a payload that omits `agreementId` or carries it as an empty value
- **THEN** the invoke result has status `failed` with a non-retryable error naming the missing field, and no request is sent to the target system

#### Scenario: Substitution cannot redirect the call to another host

- **GIVEN** a registered operation whose path contains `{id}` mapped to payload field `agreementId`
- **WHEN** the operation is invoked with a payload value that looks like a URL or host, such as `//evil.example.com/x`
- **THEN** the value is substituted as an encoded path segment only, the call is still made to the registry entry's registered base endpoint, and the SSRF guard validates the fully-substituted URL

## MODIFIED Requirements

### Requirement: Registry entries declare endpoint, authentication, operations and policies

Each registry entry SHALL declare a unique id, kind (fulfillment, billing, inventory, party, cpq, agreement), mode (`simulator` or `live`), base endpoint URL, authentication type (none, API key, basic, OAuth2 client credentials) with a secret reference, callback verification config, timeouts, retry policy, rate limit, health check and named operations. Each operation declares method, path, completion mode (`callback`, `sync` or `poll`), mapping refs and an external-ref path.

#### Scenario: A complete entry is created and readable

- **WHEN** an integration engineer creates an entry with kind `fulfillment`, mode `simulator`, an https endpoint, OAuth2 auth with a secret reference, and one operation with completion mode `callback`
- **THEN** the response has status 201 and a subsequent read returns every declared field, including the secret reference identifier and the operation's completion mode and mapping references, with no secret value anywhere

#### Scenario: An entry with an invalid enum is rejected

- **WHEN** a registration request declares kind `telepathy` or an operation with completion mode `teleport`
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending field, and no entry is created

#### Scenario: An entry carrying a raw secret value is rejected

- **WHEN** a registration request supplies an authentication secret value inline instead of a secret reference
- **THEN** the response has status 400 with a TMF-shaped error body, and no secret value is stored, logged or echoed

#### Scenario: An agreement-kind entry is created and filterable

- **GIVEN** a registry containing an agreement system entry with kind `agreement` alongside entries of other kinds
- **WHEN** an integration engineer creates the entry with kind `agreement` and then filters the collection by `kind=agreement`
- **THEN** the entry is created with status 201 and the filtered collection returns only agreement-kind entries