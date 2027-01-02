# Spec Delta

## ADDED Requirements

### Requirement: The hosted Studio serves the event hub interface on its own address

The hosted Studio's public address SHALL serve the event hub's interface — hub, publish, dead-letter resources and the dead-letter redrive command — by forwarding `/tmf-api/event/*` to the event hub, as it does for the interfaces the app already calls. The Studio runtime configuration MUST give the event hub base address as the Studio's own origin (`/`), so the browser reaches it only through that address and no cross-origin access is added. Requests without a valid token MUST still be refused.

#### Scenario: A dead-letter request from the hosted Studio is answered by the event hub

- **GIVEN** a signed-in user opens Galaxy Studio at its public address
- **WHEN** the browser requests `/tmf-api/event/v4/deadLetter` through the Studio's public address with the sign-in token
- **THEN** the request is forwarded to the event hub API and its status and body are returned unchanged, and the browser made no request to another origin

#### Scenario: The event hub address in the Studio's configuration is its own origin

- **WHEN** the hosted Studio loads and its runtime configuration is inspected
- **THEN** the event hub interface's base address is `/`, the Studio's own origin, and the configuration carries no secret

#### Scenario: The Studio address does not open the event hub without a sign-in

- **WHEN** a request for `/tmf-api/event/v4/deadLetter` reaches the Studio's public address without a valid sign-in token
- **THEN** it is refused as unauthorized with the event hub's own error response

#### Scenario: The event hub is not reachable from the Studio by another origin

- **GIVEN** the hosted Studio page is loaded at its public address
- **WHEN** the page's permitted connections are inspected
- **THEN** the event hub is reached only on the Studio's own origin and no event hub origin was added to the page's permissions

#### Scenario: A redrive command submitted through the Studio address reaches the event hub

- **GIVEN** a dead-lettered message exists and its identifier is known to a signed-in operator
- **WHEN** the operator submits `POST /tmf-api/event/v4/deadLetter/{id}/redrive` through the Studio's public address with an `Idempotency-Key`
- **THEN** the request is forwarded to the event hub API, the event hub's response is returned, and a repeated submission with the same key returns the original result
