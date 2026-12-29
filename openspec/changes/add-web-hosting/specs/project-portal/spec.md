# Spec Delta

## ADDED Requirements

### Requirement: The Project Portal is served at a public address
The Project Portal SHALL be available at a public address over an encrypted connection only. Every screen SHALL open directly from its own address. The address SHALL also serve the interfaces The Project Portal calls, which SHALL keep refusing requests without a valid sign-in.

#### Scenario: A screen opens from its own address
- **WHEN** someone opens the address of a screen inside The Project Portal directly
- **THEN** The Project Portal loads

#### Scenario: Data still needs a sign-in
- **WHEN** a request for data reaches the public address without a sign-in token
- **THEN** it is refused as unauthorized, with the interface's own error response

#### Scenario: Unencrypted requests are redirected
- **WHEN** someone opens the address without encryption
- **THEN** they are sent to the encrypted address

### Requirement: The Project Portal sign-in returns to the hosted app
The Project Portal SHALL send people to the Galaxy sign-in page and SHALL bring them back to its own public address signed in. The app SHALL hold no secret, and the browser SHALL refuse to run scripts from other sites or to show the app inside another site's page.

#### Scenario: Sign-in returns to the app
- **WHEN** a person signs in from The Project Portal's public address
- **THEN** they return to that address signed in

#### Scenario: Another site cannot embed the app
- **WHEN** another site tries to show The Project Portal inside its own page
- **THEN** the browser refuses

### Requirement: Documents transfer from the hosted portal
The browser SHALL be able to upload and download a project document from the portal's public address, and only from that address.

#### Scenario: Upload is allowed from the portal
- **WHEN** the portal's address asks to upload a document with a valid upload link
- **THEN** the document store accepts the request from that address

#### Scenario: Upload is refused from another site
- **WHEN** a page on another site tries the same from a browser
- **THEN** the browser blocks it
