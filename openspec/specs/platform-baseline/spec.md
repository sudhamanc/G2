# platform-baseline Specification

## Purpose

Defines the observable behavior of the Galaxy dev-environment baseline: how the platform deploys as a unit, what every deployed resource must carry, the compliance gate that must pass before deploy, the health-check endpoint that proves the pipeline works, the cost-minimal idle footprint, and the repository tooling contract that lets every later change build and test in one command.

## Requirements

### Requirement: Single-step deployment to the dev environment

The platform SHALL be deployable to the dev environment in one deployment step, and the deployment SHALL report the health endpoint's address as output when it completes.

#### Scenario: First deployment succeeds

- **WHEN** the baseline deployment is run against the dev environment for the first time
- **THEN** the deployment completes successfully and prints the address of the deployed health endpoint

#### Scenario: Deployment is blocked when the compliance gate fails

- **WHEN** the infrastructure definition contains a pattern that the automated compliance scan flags
- **THEN** the compliance scan fails with a non-zero exit code, names the flagged pattern and its location, and no resources are created

### Requirement: Region confinement

Every resource created by the platform MUST be created in the platform's designated region; the deployment SHALL fail before creating any resource if the definition targets any other region.

#### Scenario: Definition confined to the designated region

- **WHEN** the deployment definition is validated
- **THEN** every resource in it targets the designated region and validation passes

#### Scenario: Out-of-region resource is rejected

- **WHEN** the deployment definition is changed so that one resource targets a region other than the designated region
- **THEN** deployment validation fails before any resource is created, and the failure names the offending resource and its region

### Requirement: Idempotent re-deployment

Re-running the deployment with no change to the infrastructure definition MUST NOT create, modify or delete any resource, and SHALL report that no changes are required.

#### Scenario: Re-deploy with no changes

- **GIVEN** the baseline is deployed and the infrastructure definition is unchanged
- **WHEN** the deployment is run again
- **THEN** it reports that no changes are required and the set of deployed resources is identical before and after

### Requirement: Environment tagging

Every taggable resource deployed by the platform MUST carry the tags `project=galaxy`, `env=dev` and `component=<component-group>`, where the component-group value identifies the group the resource belongs to.

#### Scenario: Baseline resources are tagged

- **WHEN** the baseline deployment completes
- **THEN** every taggable deployed resource reports the tags `project=galaxy`, `env=dev` and a `component` value identifying its component group

#### Scenario: Missing tag fails the check

- **GIVEN** a deployed resource that lacks one of the required tags
- **WHEN** the tagging check runs
- **THEN** it fails and names the resource and the missing tag

### Requirement: Compliance scan with zero findings

The infrastructure definition MUST pass an automated compliance scan with zero findings, and the scan SHALL be runnable as a single command from the repository root.

#### Scenario: Clean scan on the baseline

- **WHEN** the compliance scan is run against the baseline infrastructure definition
- **THEN** it reports zero findings and exits with code 0

### Requirement: Health endpoint reports platform liveness

The baseline SHALL expose a health-check endpoint over HTTP that, on success, returns status 200 with a JSON body containing `status` equal to `"ok"` and a non-empty `version` string identifying the deployed build.

#### Scenario: Successful health check

- **WHEN** a client sends `GET` to the health endpoint
- **THEN** the response has status 200 and a JSON body whose `status` is `"ok"` and whose `version` is a non-empty string

#### Scenario: Health check reports internal failure

- **GIVEN** the health check's internal self-test is made to fail
- **WHEN** a client sends `GET` to the health endpoint
- **THEN** the response has status 500 and a JSON body containing the non-empty fields `code` and `reason` describing the failure

### Requirement: Post-deploy smoke test

After a deployment the platform SHALL provide a smoke-test command that requests the health endpoint repeatedly until it answers with status 200 or a timeout expires; it SHALL exit 0 on success and non-zero on timeout.

#### Scenario: Smoke test passes after deployment

- **GIVEN** the baseline has just been deployed
- **WHEN** the smoke-test command is run against the reported health endpoint address
- **THEN** it receives status 200 and exits with code 0

#### Scenario: Smoke test fails on an unreachable endpoint

- **GIVEN** the health endpoint address does not answer
- **WHEN** the smoke-test command is run
- **THEN** it exits with a non-zero code after the timeout and reports that the endpoint did not become healthy

### Requirement: Cost-minimal idle footprint

The baseline SHALL contain no always-on or hourly-charged resources; while idle, the deployed inventory MUST consist only of resources billed per request or per event.

#### Scenario: Idle inventory after deployment

- **WHEN** the baseline is deployed and left idle
- **THEN** the deployed resource inventory contains no always-on compute and no resource with an hourly charge

### Requirement: Component-group isolation

The deployment SHALL be organized as independently deployable units, one per component group; deploying the baseline SHALL create only baseline resources and SHALL NOT create resources belonging to any other component group.

#### Scenario: Baseline deploys only its own unit

- **WHEN** the baseline deployment completes
- **THEN** the deployed resource inventory contains only resources belonging to the baseline component group

### Requirement: One-command repository tooling

The repository SHALL provide a single root command that runs linting, type checking and unit tests across every Python and TypeScript workspace, and SHALL exit non-zero if any workspace fails.

#### Scenario: Clean checkout passes

- **GIVEN** a fresh checkout of the repository with the baseline tooling in place
- **WHEN** the root tooling command is run
- **THEN** every workspace passes linting, type checking and tests, and the command exits with code 0

#### Scenario: Failing workspace is named

- **GIVEN** one workspace contains a failing unit test
- **WHEN** the root tooling command is run
- **THEN** it exits non-zero and its output identifies the failing workspace and the failing test

### Requirement: New workspaces are picked up automatically

A new component folder created under the standard repository layout MUST be included by the root tooling command without any change to the tooling configuration.

#### Scenario: New service folder is included

- **GIVEN** a new component folder with a Python package and one passing test is added under the standard services layout
- **WHEN** the root tooling command is run
- **THEN** the new package's lint, type check and test are executed as part of the run, with no configuration change