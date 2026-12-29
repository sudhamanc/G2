# Spec Delta

## ADDED Requirements

### Requirement: Galaxy Studio is served at a public address
Galaxy Studio SHALL be available at a public address over an encrypted connection only. Every screen SHALL open directly from its own address. The address SHALL also serve the interfaces Galaxy Studio calls, which SHALL keep refusing requests without a valid sign-in.

#### Scenario: A screen opens from its own address
- **WHEN** someone opens the address of a screen inside Galaxy Studio directly
- **THEN** Galaxy Studio loads

#### Scenario: Data still needs a sign-in
- **WHEN** a request for data reaches the public address without a sign-in token
- **THEN** it is refused as unauthorized, with the interface's own error response

#### Scenario: Unencrypted requests are redirected
- **WHEN** someone opens the address without encryption
- **THEN** they are sent to the encrypted address

### Requirement: Galaxy Studio sign-in returns to the hosted app
Galaxy Studio SHALL send people to the Galaxy sign-in page and SHALL bring them back to its own public address signed in. The app SHALL hold no secret, and the browser SHALL refuse to run scripts from other sites or to show the app inside another site's page.

#### Scenario: Sign-in returns to the app
- **WHEN** a person signs in from Galaxy Studio's public address
- **THEN** they return to that address signed in

#### Scenario: Another site cannot embed the app
- **WHEN** another site tries to show Galaxy Studio inside its own page
- **THEN** the browser refuses
