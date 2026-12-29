# Proposal

## Why

Galaxy Studio and the Project Portal are built, but only run on a developer's machine. Nobody can open them, sign in, or see an order move through dev. The project owner approved hosting, including the web firewall's monthly charge, on 2026-12-28.

## What Changes

- Serve Galaxy Studio and the Project Portal at public HTTPS addresses in dev.
- Let people sign in there with their Galaxy account and return to the app.
- Pass each app's API calls through its own address, so no API has to accept calls from other sites.
- Put one web firewall in front of both apps.
- Build and release the apps with the existing dev release command.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `studio`: the app is reachable at a public address with sign-in.
- `project-portal`: the app is reachable at a public address with sign-in, and documents upload from the browser.

## Impact

- **Components:** `apps/studio`, `apps/project-portal`, `infra`, and the sign-in client of `identity-access`.
- **TMF APIs:** none change. The apps keep calling TMF620, TMF622, TMF633 and TMF701 as they do now.
- **Contracts, events, data tables, agents, simulators:** none.
- **Cost:** about 8 USD a month for the web firewall (5 for the ACL, 3 for its rules). Storage and delivery are billed by use and stay near zero in dev.

### Out of scope

- A custom domain name.
- Live updates over a socket. The apps poll every 30 seconds until the live channel is deployed.
- Screens or behaviour inside the apps.

### Assumptions

- The showcase may be opened from any country. Data stays behind sign-in.
- The two apps share the existing sign-in client.

## Demo story

Open the Studio address, sign in as an order-operations user and open an order. Its plan appears with live data from dev. Open the Portal address as a project manager and see the same order's sites and milestones.
