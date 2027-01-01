import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import * as ssm from 'aws-cdk-lib/aws-ssm';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';
import { PORTAL_ORIGIN, webOrigins } from './web-origins';

/**
 * The project-management stack (add-project-management-core task 7.2; design ›
 * Deployment view + §7/§8): the customer-project core — `Galaxy-dev-
 * ProjectManagement`. Two `GalaxyPythonFunction`s — the API router (handler-
 * side auth, design › §4) and the SQS event-fed consumer (the projection,
 * design › §3) — behind one HTTP API (authorizer seam **unset**, route
 * `ANY /tmf-api/projectManagement/v5/{proxy+}`), the delivery queue + DLQ,
 * the DSQL-migration and deploy-time hub-listener-registration custom
 * resources, and the additive Cedar policies in the **existing** Verified
 * Permissions store (design › §5 — the four named policies PLUS the
 * `registerHub` grant the deploy-time registration needs, the
 * serviceOrderingRegisterHub precedent).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * **ProjectManagement**. The M2M publisher client is CONSUMED from
 * ComponentIdentities (ADR-0004), never provisioned here; the
 * product-ordering API endpoint feeds PRODUCT_ORDERING_BASE_URL (fixed — no
 * SSRF surface, design › §6/§7).
 *
 * **T11 (per-function least-privilege IAM, design › §7):** the router role
 * carries DSQL connect + `verifiedpermissions:IsAuthorized` + the five
 * idempotency verbs + the scoped M2M-secret read; the consumer role carries
 * DSQL connect + the event-dedupe GetItem/PutItem + the scoped secret read +
 * the queue/DLQ consume verbs and NO `IsAuthorized` (the queue policy is the
 * authorization boundary — the delivered AR-1 pattern).
 *
 * **T8 (publish spoofing):** the `name/projectManagementPublishBinding`
 * policy pins the project-management M2M client to
 * `sourceComponent == "project-management"`; the delivered
 * `adminFullAccess` blanket requires `principal is User` and never covers
 * M2M, so no other Client principal can publish as this component.
 *
 * **Consumer env split (design › §8):** the consumer env is the API env
 * MINUS the JWT/Cedar/idempotency vars, PLUS `EVENT_DEDUPE_TABLE_NAME` (the
 * dedupe-before-any-side-effect step, design › §3); it RETAINS the hub
 * publish URL, the order base URL and the M2M vars (the projection reads the
 * current order with the component's own M2M token and publishes post-
 * commit).
 *
 * **add-project-reporting-and-appointments (task 7.1) — additive:** the
 * command queue + DLQ + ESM (D6 — the async command channel, R1 producer
 * trust: NO `sqs:SendMessage` grant, the party-account T-12 pattern), the
 * command consumer Lambda (`project_management.command_consumer.handler` —
 * the same Cedar decision + IdempotencyGateway on every message, no S3
 * grant), the documents bucket (D5 — report PDFs under `project-reports/`,
 * the router role's ONLY new grant is PutObject/GetObject on that prefix)
 * and the router env additions (`DOCUMENTS_BUCKET_NAME`,
 * `REPORT_DOWNLOAD_TTL_SECONDS`). No new stack, no new secret.
 *
 * **add-appointment-flowback (task 8.4) — additive:** the pre-provisioned
 * flowback queue + DLQ (`galaxy-eventhub-project-management-flowback`,
 * maxReceiveCount 5, NO `owner=event-hub` tag), the flowback consumer Lambda
 * (`project_management.flowback_consumer.handler` — least privilege per the
 * design list: DSQL connect, the dedupe table's FIVE verbs (m-0928), the
 * flowback queue + DLQ consume verbs, the PM publisher-secret scope, NO
 * Cedar/VP grant — D11), the ESM (batch 10, ReportBatchItemFailures) and the
 * SECOND deploy-time hub-registration CR (`sqs:project-management-flowback`
 * / `component=integration-hub`, reusing the delivered registration function
 * + provider; the delivered product-ordering registration is untouched — D5).
 * No new stack, no new secret, no new Cedar policy.
 *
 * **add-project-documents-and-notes (task 7.1) — additive:** the documents
 * bucket gains ONE lifecycle rule expiring `project-documents-staging/`
 * after 1 day (the orphan backstop; the `project-documents/` and
 * `project-reports/` prefixes are excluded), the router execution role's
 * documents-bucket grant is extended to the two NEW prefixes
 * (`project-documents/*` + `project-documents-staging/*`, design › IAM/CDK
 * deltas 1 — the delivered `project-reports/*` grant untouched) plus the
 * prefix-conditioned ListBucket, and ONE SSM parameter
 * `/galaxy/dev/project-management/document-policy` seeded ONCE by a custom
 * resource (create-only — RC-PD-1: a CDK-managed value would be drift-
 * corrected on every redeploy, reverting operator edits) + a read-only
 * `ssm:GetParameter` grant scoped to the exact ARN (design › Configuration /
 * D4 — ADR-0023). No new queue, bucket, table or hourly-charged service.
 *
 * **add-four-date-model (task 5.3) — additive:** the orchestration hub
 * consumer channel — `galaxy-eventhub-project-management-orch` + `-dlq`
 * (`maxReceiveCount` 5, standard, hub-derived name, NO `owner=event-hub`
 * tag), the delivered queue-policy pattern (events.amazonaws.com principal,
 * `aws:SourceAccount`, TLS-only allow + explicit TLS-only deny), a SECOND ESM
 * on the delivered consumer function (batch 10, ReportBatchItemFailures) and
 * a THIRD deploy-time hub-registration CR reusing the delivered registration
 * function + provider with `{callback: "sqs:project-management-orch", query:
 * "component=orchestration"}` (the existing `projectManagementRegisterHub`
 * Cedar grant covers it — no new Cedar policy); the scheduled derived-date
 * evaluator Lambda (`project_management.evaluator.handler`, Python 3.13
 * arm64, timeout 60 s, memory 512 MB) on a 5-minute EventBridge Scheduler
 * target with a least-privilege role (DSQL connect, scoped M2M secret read,
 * exact-ARN `ssm:GetParameter`, hub publish over HTTPS; NO VP, SQS,
 * idempotency table or dedupe grant); and exact-ARN `ssm:GetParameter` grants
 * + `SCHEDULING_DEFAULTS_PARAMETER` / `SCHEDULING_DEFAULTS_TTL_SECONDS` env
 * on the API function, consumer and evaluator (ADR-0039, ADR-0042). No new
 * stack, no new secret, no new Cedar policy, no hourly-charged resource.
 *
 * **add-project-hierarchy-model (task 7.1) — additive:** the three
 * release-driven-hierarchy Cedar policies in the EXISTING policy store — the
 * customer-scoped `manageRolloutGroup` / `manageRelease` permits (assigned
 * `customerProjectManager`; `context.assignedCustomers.contains(
 * context.targetCustomer)`; admin rides the delivered `adminFullAccess`
 * blanket) and the M2M-only `readProjectReleaseView` permit bound to
 * `context.sourceComponent == "product-ordering"` (the internal `releaseView`
 * read — never part of the PM user REST surface; pinned to the
 * product-ordering M2M client id when that id is wired). The product-ordering
 * M2M client id also joins the API's `GALAXY_AUTH_AUDIENCE` so the
 * `releaseView` read's bearer passes audience validation (the m-1252
 * per-caller-prop pattern; `productOrderingM2mClientId` prop). Reads of the
 * new resources reuse the delivered `readProjectData` / `manageProjectData`
 * scoping; every new command fails closed (an unavailable policy service is a
 * 503 `PolicyServiceUnavailable`, never access). No new stack, queue, table,
 * secret or hourly-charged service.
 */
export interface ProjectManagementStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME` (API function only). */
  readonly idempotencyTableName: string;
  /** The shared event-dedupe table name (EventHub) — `EVENT_DEDUPE_TABLE_NAME` (consumer function only). */
  readonly dedupeTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the stack's Cedar policies are added to it, additively (design › §5). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a hand-built ARN string). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL` (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /** The hub HTTP API endpoint (EventHub) — the deploy-time listener registration's target. */
  readonly hubApiUrl: string;
  /**
   * The product-ordering API endpoint (ProductOrdering output) —
   * `PRODUCT_ORDERING_BASE_URL` (the order-context read base URL, design ›
   * §6/§8: fixed — no SSRF surface; the order-read client appends
   * `/productOrder/{id}`).
   */
  readonly productOrderingApiUrl: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The party-account API endpoint (PartyAccount output) —
   * `PARTY_ACCOUNT_BASE_URL` (design › §8, D12: the customer-reference
   * resolution base URL for `resolveReferenceByExternalId` — the client
   * appends `/galaxy/party-account/v1/reference/Customer/{externalId}`;
   * fixed — no SSRF surface; **consumer only**).
   */
  readonly partyAccountApiUrl: string;
  /**
   * The dedicated project-management M2M publisher client id — **consumed**
   * from the `ComponentIdentities` registry stack (ADR-0004), not provisioned
   * here. `GALAXY_M2M_CLIENT_ID` + the `projectManagementPublishBinding` /
   * `projectManagementRegisterHub` interpolations (T8).
   */
  readonly m2mClientId: string;
  /**
   * The notifications M2M client id (add-notification-service task 8.2;
   * ComponentIdentities PUBLISHER_REGISTRY, ADR-0004) — part of
   * `GALAXY_AUTH_AUDIENCE` so the notifications sweep's project-task READ
   * tokens (the deadline sweep's paged `GET /projectTask` reads; its own
   * dedicated M2M identity, the m-1252 pattern) pass audience validation. The
   * project-task/customerProject READ path is audience + Cedar
   * (`readProjectData`) — the notifications stack's `notificationsProjectRead`
   * named-Client permit is the Cedar half (board m-1143: it lives there, not
   * in Identity). Additive.
   */
  readonly notificationsM2mClientId: string;
  /**
   * The product-ordering M2M client id (add-project-hierarchy-model task 7.1;
   * ComponentIdentities PUBLISHER_REGISTRY, ADR-0004) — the product-ordering
   * component reads `GET /customerProject/{id}/releaseView` (ADR-0045) with its
   * OWN dedicated M2M token, so this id is needed on two additive surfaces:
   *  - `GALAXY_AUTH_AUDIENCE` on the API function (the read's bearer must pass
   *    audience validation — the m-1252 per-caller-prop pattern); and
   *  - the `name/projectManagementReadProjectReleaseView` Cedar permit pins
   *    `principal == Client::"<this id>"` to
   *    `context.sourceComponent == "product-ordering"` (M2M-only, named-Client
   *    — the delivered T8 pattern). When absent, the permit falls back to the
   *    M2M-only `principal is Client` + `sourceComponent` binding (still fail
   *    closed; a user token never matches) and the audience entry is omitted.
   * Additive (optional so the stack synthesizes before `bin/galaxy.ts` wires
   * it).
   */
  readonly productOrderingM2mClientId?: string;
}

/** The contract base path (contracts/openapi/project-management.yaml). */
const API_BASE = '/tmf-api/projectManagement/v5';
/** The product-ordering API base path (the order-read client appends `/productOrder/{id}`). */
const PRODUCT_ORDERING_API_BASE = '/tmf-api/productOrderingManagement/v5';
/** The dedicated M2M client secret path (Secrets Manager only; the
 * least-privilege scope for BOTH functions' `GetSecretValue` — design › §7).
 * The client itself is provisioned by the ComponentIdentities registry
 * (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/project-management/m2m-client-secret';
/** The delivery queue + DLQ naming: the hub's derived delivery-queue name for
 * the `sqs:project-management` registration callback (`galaxy-eventhub-
 * <consumerId>`); the queue carries NO `owner=event-hub` tag so the hub never
 * deletes it on unregister. */
const DELIVERY_QUEUE_NAME = 'galaxy-eventhub-project-management';
/** The deploy-time hub listener registration (design › §3, Migration Plan 4):
 * the consumer receives ALL product-ordering events (the hub's pinned
 * `component=` filter — the m-0082 caveat); the consumer branches on
 * `detail.type`. */
const HUB_CALLBACK = 'sqs:project-management';
const HUB_QUERY = 'component=product-ordering';
/** The flowback listener registration (add-appointment-flowback task 8.4;
 * design › Integration › deploy-time listener registration — the delivered #6
 * pattern, a SECOND CR instance beside the delivered one): the queue name is
 * the hub's derived `galaxy-eventhub-<consumerId>` for the registration
 * callback `sqs:project-management-flowback`; the query `component=
 * integration-hub` derives the bus rule's source-prefix pattern
 * (`urn:galaxy:integration-hub` — the hub's boundary-enforced publish source,
 * D3). The queue carries NO `owner=event-hub` tag, so the hub never deletes
 * it on unregister. The delivered registration (component=product-ordering),
 * its queue and its rule are UNTOUCHED (D5 — parallel-wave safety + failure
 * isolation). */
const FLOWBACK_QUEUE_NAME = 'galaxy-eventhub-project-management-flowback';
const HUB_CALLBACK_FLOWBACK = 'sqs:project-management-flowback';
const HUB_QUERY_FLOWBACK = 'component=integration-hub';
/** The orchestration listener registration (add-four-date-model task 5.3;
 * design › Integration › deploy-time listener registration): a THIRD CR
 * reusing the delivered registration function/provider with the queue name
 * the hub derives from the callback (`galaxy-eventhub-<consumerId>`), query
 * `component=orchestration` (bus rule source prefix `urn:galaxy:orchestration`).
 * The queue carries NO `owner=event-hub` tag. */
const ORCH_QUEUE_NAME = 'galaxy-eventhub-project-management-orch';
const HUB_CALLBACK_ORCH = 'sqs:project-management-orch';
const HUB_QUERY_ORCH = 'component=orchestration';
/** The platform scheduling-defaults SSM parameter (add-four-date-model task
 * 5.3; ADR-0039, design › Configuration): one platform-level JSON parameter
 * per environment, seeded create-once by the orchestration stack. SSM
 * parameter ARNs carry no random suffix, so the grants are exact ARN strings
 * — never a wildcard. */
const SCHEDULING_DEFAULTS_PARAMETER = '/galaxy/dev/platform/scheduling-defaults';
/** The in-memory scheduling-defaults cache TTL env (ADR-0039: ≤ 30 s). */
const SCHEDULING_DEFAULTS_TTL_SECONDS = '30';
/** The async command channel (add-project-reporting-and-appointments D6):
 * the standard queue carrying the closed command envelopes
 * (`command`/`payload`/`idempotencyKey`/`correlationId`/`principal`) to the
 * command consumer. Producer trust is the R1 boundary — see the queue-policy
 * comment at `ProjectCommandQueue`. */
const COMMANDS_QUEUE_NAME = 'project-management-commands';
/** The documents bucket (add-project-reporting-and-appointments D5/§8): the
 * platform documents bucket — status-report PDFs live under the
 * server-generated `project-reports/` prefix. No prior change provisioned a
 * documents bucket, so this stack creates it (design › §8: "this stack
 * (documents bucket output)"); later components consume it via the
 * `DocumentsBucketName` output. */
export const DOCUMENTS_BUCKET = 'galaxy-dev-project-management-documents';
/** The presigned-URL TTL default (design › §8, threat-model R5): 15 minutes. */
const REPORT_DOWNLOAD_TTL_SECONDS = '900';
/** The deploy-free upload policy parameter (add-project-documents-and-notes
 * design › Configuration / D4 — ADR-0023): ONE SSM JSON parameter seeded ONCE
 * by the DocumentPolicySeed custom resource (RC-PD-1 — create-only, so an
 * operator's in-place edit survives every redeploy); operations edit it in
 * place or via CLI — no deployment (the spec's configuration-change scenario).
 * The backend reader's default name matches this exactly (the
 * `DOCUMENT_POLICY_PARAMETER` env override is optional — no env var is set). */
const DOCUMENT_POLICY_PARAMETER = '/galaxy/dev/project-management/document-policy';
/** The upload policy defaults (design › Configuration — the closed JSON
 * schema): a 25 MB cap, the common office/image/PDF/text MIME set and NO
 * custom document types seeded (the known set — sow/bom/msa/handoffForm/
 * permit — is code-level, not configuration). */
const DEFAULT_DOCUMENT_POLICY = {
  maxFileSizeBytes: 26214400,
  allowedMimeTypes: [
    'application/pdf',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'image/png',
    'image/jpeg',
    'text/plain',
    'text/csv',
  ],
  customDocumentTypes: [],
} as const;

export class ProjectManagementStack extends cdk.Stack {
  /**
   * The project-management HTTP API endpoint (add-notification-service task
   * 8.2: the Notifications stack's `GALAXY_PROJECT_MANAGEMENT_API_URL` base —
   * the deadline sweep's paged project-task reads + the projectId enrichment
   * read here; fixed — no SSRF surface).
   */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: ProjectManagementStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'project-management');

    const region = this.region;
    const account = this.account;

    // The deterministic scheduling-defaults parameter ARN (add-four-date-model
    // task 5.3; ADR-0039). SSM parameter ARNs carry no random suffix, so every
    // grant below is an EXACT ARN string — never a wildcard. The parameter is
    // seeded by the orchestration stack; this stack's execution roles hold
    // read-only ssm:GetParameter on it.
    const schedulingDefaultsParameterArn = `arn:aws:ssm:${region}:${account}:parameter${SCHEDULING_DEFAULTS_PARAMETER}`;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §5; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). The four named policies of design › §5 PLUS the
    // `projectManagementRegisterHub` grant the deploy-time hub registration
    // needs (Migration Plan 4 — the serviceOrderingRegisterHub precedent), the
    // three additive hierarchy permits, the six additive pm-assignment permits
    // of task 11.2 (design › Security and IAM › Cedar; ADR-0024), the
    // role-free own-follow-ups permit of task 11.8 (m-3426 (b) / decision
    // m-3527) and the five additive group-queue/assignment-target permits of
    // task 6.2 (assign-projects-through-user-groups; design › Security and IAM
    // › Cedar reference schema and policies) — twenty policies in total, all
    // additive.
    // All interpolate the CONSUMED ComponentIdentities client-id token
    // (deploy-time tokens; CloudFormation resolves them at deploy — the
    // delivered serviceOrderingPublishBinding precedent).
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — task 8.2, real
    // Cedar): an assigned PM is allowed to read/write the customer's
    // projects; an unassigned PM is denied 403 with NO item data; a non-
    // order-operations caller writing is denied; the project-management M2M
    // client is allowed to publish; ANY OTHER Client principal is denied
    // (T8 — the named-Client permit, never a blanket `principal is Client`).
    // Cedar syntax (the 017cdd3 lesson, party-account): a bare type name is
    // NOT valid in the resource slot — the type constraint lives in the when
    // clause (`resource is <Type>`). VP matches the request entityType string
    // literally and py-common authorize() sends BARE entityTypes
    // (ProjectCollection / ProjectRecord — the shared convention), so the
    // is-checks use the bare type names.
    // add-pm-assignment-and-checklists (task 11.2; design › Security and IAM ›
    // Cedar; ADR-0024): the three delivered PM/order-operations permits gain
    // `programManager` in their ROLE LISTS only — additive; the
    // `assignedCustomers.contains(targetCustomer)` condition stays, and a
    // program manager inherits its customer scope through the decision-time
    // assignedCustomers union of its supervised PMs (ADR-0024 decision 3).
    const readCollectionStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { principal is User && resource is ProjectCollection ' +
      '&& (principal.roles.contains("customerProjectManager") ' +
      '|| principal.roles.contains("programManager")) };';

    const readAssignedRecordStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { principal is User && resource is ProjectRecord ' +
      '&& (principal.roles.contains("customerProjectManager") ' +
      '|| principal.roles.contains("programManager")) ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    const manageRecordStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectData", resource) ' +
      'when { principal is User && resource is ProjectRecord ' +
      '&& (principal.roles.contains("customerProjectManager") ' +
      '|| principal.roles.contains("orderOperations") ' +
      '|| principal.roles.contains("programManager")) ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    // ---- pm-assignment additions (task 11.2; ADR-0024 decisions 4-6) ----
    //
    // DENY-BY-ABSENCE INVARIANT (code-review checklist): `internalReadOnly` is
    // never listed on a mutation permit (`manageProjectData`,
    // `manageProjectAssignment` or any FUTURE command action). Its read-only
    // posture is fail-closed default-deny, which fails safe ONLY while every
    // mutation permit keeps the role out — the infra unit test
    // "DENY-BY-ABSENCE" enforces it for this policy set.

    // ProjectRecord manageProjectAssignment — the owning PM (current owner ==
    // caller subject AND the customer is in assignedCustomers) OR the
    // supervising PGM (the current owner is one of the caller's supervised
    // PMs). Admin rides the delivered adminFullAccess blanket (no explicit
    // admin role here). The handler passes the loaded row's CURRENT owner as
    // context.targetOwner, so the previous owner loses modify rights on its
    // very next decision (ADR-0024 decision 4). The `context has targetOwner`
    // guard (task 6.2) makes a group-owned project (where the handler omits the
    // key) an implicit deny instead of a Cedar evaluation error.
    const manageAssignmentRecordStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { principal is User && resource is ProjectRecord && context has targetOwner ' +
      '&& ((principal.roles.contains("customerProjectManager") ' +
      '&& context.targetOwner == principal.sub ' +
      '&& context.assignedCustomers.contains(context.targetCustomer)) ' +
      '|| (principal.roles.contains("programManager") ' +
      '&& context.supervisedPMs.contains(context.targetOwner))) };';

    // UnassignedQueue — the shared claim pool (ADR-0024 decision 5): role set
    // customerProjectManager / programManager / admin ONLY and deliberately
    // not customer-scoped. Two actions authorize against it: `readProjectData`
    // for the queue read (listUnassignedQueue) and `manageProjectAssignment`
    // for claim and the first assign of an unassigned project (assignment.py
    // picks UnassignedQueue from the loaded row's owner). internalReadOnly and
    // orderOperations are denied fail-closed.
    const unassignedQueueAccessStatement =
      'permit(principal, action in [\n' +
      '    GalaxyIdentity::Action::"readProjectData",\n' +
      '    GalaxyIdentity::Action::"manageProjectAssignment"\n' +
      '  ], resource) ' +
      'when { principal is User && resource is UnassignedQueue ' +
      '&& (principal.roles.contains("customerProjectManager") ' +
      '|| principal.roles.contains("programManager") ' +
      '|| principal.roles.contains("admin")) };';

    // ProjectAssignmentRule WRITE — TM-3 / m-1655 both-leg scoping: a program
    // manager may create/update/delete rules only when the customer is covered
    // by its supervised PMs (assignedCustomers union) AND the target user is
    // one of its supervised PMs (the handler passes the rule row's
    // customer_external_id as targetCustomer and targetUserId as context). An
    // out-of-scope PGM rule CRUD is denied 403 before any write; admin rides
    // the delivered adminFullAccess blanket. The `context has targetUserId`
    // guard (task 6.2) makes a group-target rule (which passes no targetUserId)
    // match no program-manager permit → PGM 403; admin rides the blanket.
    const assignmentRuleScopeStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { principal is User && resource is ProjectAssignmentRule ' +
      '&& principal.roles.contains("programManager") ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) ' +
      '&& context has targetUserId ' +
      '&& context.supervisedPMs.contains(context.targetUserId) };';

    // ProjectAssignmentRule READ (collection-level decision, accepted residual
    // in threat-model §7): PGM rule reads stay unscoped configuration
    // metadata; admin rides the delivered blanket as well and is listed for
    // the role vocabulary. Reads call with NO target context, so the two
    // has-guards keep the WRITE shape (which always carries targetCustomer and
    // targetUserId) from matching this permit — an out-of-scope PGM write
    // matches neither permit and denies 403.
    const assignmentRuleReadStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { principal is User && resource is ProjectAssignmentRule ' +
      '&& (principal.roles.contains("programManager") ' +
      '|| principal.roles.contains("admin")) ' +
      '&& !(context has targetCustomer) ' +
      '&& !(context has targetUserId) };';

    // ProjectChecklistTemplate — template CRUD (create/list/get/patch/delete)
    // for admin + programManager ONLY. Not oversight-scoped (accepted
    // residual: templates are global gate configuration, audited per TM-5 and
    // bounded by the closure invariant); customerProjectManager and
    // internalReadOnly are denied fail-closed.
    const checklistTemplateManageStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { principal is User && resource is ProjectChecklistTemplate ' +
      '&& (principal.roles.contains("admin") ' +
      '|| principal.roles.contains("programManager")) };';

    // internalReadOnly — the read-any permit (ADR-0024 decision 6): the
    // delivered readProjectData action across the project collection and
    // record for ANY customer (no assignedCustomers / targetCustomer
    // condition — the role has no assignments of its own; the revised
    // read-all overdue scope and the checklist/acceptance reads ride this same
    // readProjectData resource pair). Read never implies write: no mutation
    // permit lists the role (deny-by-absence, fail-closed) and the queue
    // permit excludes it.
    const internalReadOnlyReadStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { principal is User ' +
      '&& (resource is ProjectCollection || resource is ProjectRecord) ' +
      '&& principal.roles.contains("internalReadOnly") };';

    // Own follow-ups (add-pm-assignment-and-checklists task 11.8; design ›
    // Security and IAM › Cedar — Own follow-ups MyFollowUps resource type;
    // m-3426 (b) / decision m-3527): the role-free readProjectData permit on
    // the new MyFollowUps resource. No role condition and no customer
    // condition — every signed-in User (any role or none, including
    // orderOperations / integrationEngineer / internalReadOnly) reads their
    // own aggregate because the handler query is pinned to caller.subject.
    // M2M Client principals are excluded by `principal is User`. The permit
    // opens no other data: the ProjectCollection/ProjectRecord permits, the
    // UnassignedQueue permit and every mutation permit are unchanged, and
    // internalReadOnly stays absent from every mutation permit
    // (deny-by-absence invariant).
    const ownFollowUpsReadStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { principal is User && resource is MyFollowUps };';

    // ---- assign-projects-through-user-groups additions (task 6.2; design ›
    // Security and IAM › Cedar reference schema and policies) ----
    //
    // Five additive permits in the EXISTING policy store for the GroupQueue and
    // AssignmentTarget resource types. Every new permit carries
    // `principal is User` (M2M Client tokens get no group context and are
    // denied on every user-only route), and `GroupTarget` appears in NO policy
    // text — only the delivered adminFullAccess blanket permits a group target,
    // so a program manager or group admin naming a group is implicit deny 403.
    // internalReadOnly stays absent from every mutation permit and from the
    // GroupQueue read permits (deny-by-absence invariant). Claim/assignment
    // permit separation (m-5834): the claim call passes memberGroups only (no
    // targetUserGroups, no administeredGroups), while a group-owned
    // assign/transfer always passes targetUserGroups present-even-empty (and
    // administeredGroups via group_authority_scope) — so the claim permit
    // carries `!(context has targetUserGroups)` and a plain member's
    // assign/transfer cannot match it (design › Security and IAM ›
    // Claim/assignment permit separation).

    // GroupQueue — a group admin assigns a queued project to a member of that
    // same group: the caller administers the owning group AND the target user
    // is in that group.
    const groupQueueAssignStatement =
      'permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { resource is GroupQueue ' +
      '&& context has targetGroup ' +
      '&& context has administeredGroups ' +
      '&& context has targetUserGroups ' +
      '&& context.administeredGroups.contains(context.targetGroup) ' +
      '&& context.targetUserGroups.contains(context.targetGroup) };';

    // GroupQueue — a member of the owning group claims a project waiting in
    // that group's queue (the caller claims for themselves; ISS-1: a
    // non-member who covers the customer is denied by absence; m-5834: the
    // `!(context has targetUserGroups)` guard keeps a group-owned
    // assign/transfer call off this permit, so a plain member cannot assign
    // or transfer the project).
    const groupQueueClaimStatement =
      'permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { resource is GroupQueue ' +
      '&& context has targetGroup ' +
      '&& context has memberGroups ' +
      '&& !(context has targetUserGroups) ' +
      '&& context.memberGroups.contains(context.targetGroup) };';

    // GroupQueue — a member or an admin of the named group reads that group's
    // queue (the named-group form; `context has targetGroup` selects it).
    const groupQueueReadGroupStatement =
      'permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { resource is GroupQueue ' +
      '&& context has targetGroup ' +
      '&& ((context has administeredGroups && context.administeredGroups.contains(context.targetGroup)) ' +
      '|| (context has memberGroups && context.memberGroups.contains(context.targetGroup))) };';

    // GroupQueue — a caller with at least one membership or administration
    // reads the collection when no group is named.
    //
    // `!set.isEmpty()` is Cedar 4.5 (the delivered user-group permits already
    // use the guarded form). If the deployed Verified Permissions engine
    // rejects `.isEmpty()`, the recorded fallback is the policy-text-only
    // substitution `context.administeredGroups.containsAny(
    // context.administeredGroups)` / `context.memberGroups.containsAny(
    // context.memberGroups)` — no policy-shape or spec change.
    const groupQueueReadCollectionStatement =
      'permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { resource is GroupQueue ' +
      '&& !(context has targetGroup) ' +
      '&& ((context has administeredGroups && !context.administeredGroups.isEmpty()) ' +
      '|| (context has memberGroups && !context.memberGroups.isEmpty())) };';

    // AssignmentTarget — a group admin of the owning group lists the eligible
    // members of that group (the group-owned project read; `kind=group` on
    // GroupTarget is admin-only and has no permit here).
    const readAssignmentTargetStatement =
      'permit(principal is User, action == GalaxyIdentity::Action::"readAssignmentTarget", resource) ' +
      'when { resource is AssignmentTarget ' +
      '&& context has targetGroup ' +
      '&& context has administeredGroups ' +
      '&& context.administeredGroups.contains(context.targetGroup) };';

    // Migration Plan 4: the deploy-time hub registration runs with the
    // component's OWN M2M client, granted the already-registered
    // `registerHub` action (the serviceOrderingRegisterHub precedent).
    const registerHubStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"registerHub", resource);';

    // T8: the publish binding — pins the project-management publisher client
    // to `sourceComponent == "project-management"` (the delivered
    // serviceOrderingPublishBinding pattern). Without it the hub denies
    // `publishEvent` for this component and the event leg fails; with it, no
    // OTHER Client principal can publish as this component (the delivered
    // `adminFullAccess` blanket requires `principal is User` and never
    // covers M2M).
    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "project-management" };';

    // add-project-hierarchy-model task 7.1 (design › Security and IAM;
    // threat-model S2/I1/E1/E2): the rollout-group command permit —
    // `manageRolloutGroup` (group create, rename, assignManager, assignSite,
    // removeSite) for an assigned customerProjectManager, customer-scoped via
    // the delivered context.assignedCustomers.contains(context.targetCustomer)
    // check (the projectManagementManageRecord shape). Admin rides the
    // delivered adminFullAccess blanket; orderOperations is deliberately NOT
    // granted the new command actions, and no Client is (implicit deny → 403;
    // a VP outage → 503 PolicyServiceUnavailable, never access). Same ICA-08
    // principal-type guard as the other role-keyed policies.
    const manageRolloutGroupStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageRolloutGroup", resource) ' +
      'when { principal is User && principal.roles.contains("customerProjectManager") ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    const manageReleaseStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageRelease", resource) ' +
      'when { principal is User && principal.roles.contains("customerProjectManager") ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    // add-project-hierarchy-model task 7.1 (design › Security and IAM;
    // threat-model S2/I3): the internal releaseView read — M2M-only and bound
    // to product-ordering's sourceComponent (never a PM user read). With the
    // product-ordering M2M client id wired it pins the named Client (the
    // delivered T8 pattern — never a blanket `principal is Client`); without
    // it the M2M-only sourceComponent binding still denies every user token
    // (fail closed).
    const readProjectReleaseViewStatement = props.productOrderingM2mClientId
      ? `permit(principal == Client::"${props.productOrderingM2mClientId}", ` +
        'action == GalaxyIdentity::Action::"readProjectReleaseView", resource) ' +
        'when { context.sourceComponent == "product-ordering" };'
      : 'permit(principal, action == GalaxyIdentity::Action::"readProjectReleaseView", resource) ' +
        'when { principal is Client && context.sourceComponent == "product-ordering" };';

    const cedarPolicies: Record<string, string> = {
      ProjectManagementReadCollection: readCollectionStatement,
      ProjectManagementReadAssignedRecord: readAssignedRecordStatement,
      ProjectManagementManageRecord: manageRecordStatement,
      ProjectManagementUnassignedQueueAccess: unassignedQueueAccessStatement,
      ProjectManagementManageAssignmentRecord: manageAssignmentRecordStatement,
      ProjectManagementAssignmentRuleScope: assignmentRuleScopeStatement,
      ProjectManagementAssignmentRuleRead: assignmentRuleReadStatement,
      ProjectManagementChecklistTemplateManage: checklistTemplateManageStatement,
      ProjectManagementInternalReadOnlyRead: internalReadOnlyReadStatement,
      ProjectManagementOwnFollowUpsRead: ownFollowUpsReadStatement,
      ProjectManagementGroupQueueAssign: groupQueueAssignStatement,
      ProjectManagementGroupQueueClaim: groupQueueClaimStatement,
      ProjectManagementGroupQueueReadGroup: groupQueueReadGroupStatement,
      ProjectManagementGroupQueueReadCollection: groupQueueReadCollectionStatement,
      ProjectManagementReadAssignmentTarget: readAssignmentTargetStatement,
      ProjectManagementManageRolloutGroup: manageRolloutGroupStatement,
      ProjectManagementManageRelease: manageReleaseStatement,
      ProjectManagementReadProjectReleaseView: readProjectReleaseViewStatement,
      ProjectManagementRegisterHub: registerHubStatement,
      ProjectManagementPublishBinding: publishBindingStatement,
    };
    for (const [name, statement] of Object.entries(cedarPolicies)) {
      new verifiedpermissions.CfnPolicy(this, name, {
        policyStoreId: props.policyStoreId,
        // The Verified Permissions API requires the `name/` prefix (ICA fix).
        name: `name/${name.charAt(0).toLowerCase()}${name.slice(1)}`,
        definition: { static: { statement } },
      });
    }

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled project-management migrations (project_customer_
    // project, project_site, project_order, project_order_site,
    // project_order_item, project_milestone, project_ra_item, project_task +
    // their async indexes, and the project_outbox table derived from py-
    // common's OUTBOX_DDL) — byte-identical copies of
    // `services/project-management/migrations/` +
    // `services/project-management/outbox/`, proven by the lambda's parity
    // test. Idempotent (`schema_migrations` ledger; async-index jobs waited
    // on). The stack has no seed custom resource (no role rows).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', 'lambda', 'project-management-migrations'),
      handler: 'galaxy_project_management_migrations.handler.lambda_handler',
      description: 'Galaxy project-management DSQL migration custom resource (add-project-management-core)',
      // 10 minutes, not 5: the runner waits on every async DDL job
      // (CREATE INDEX ASYNC / ALTER TABLE ASYNC VALIDATE) via sys.wait_for_job,
      // and DSQL async jobs have been observed at 10-45 s each. A large batch
      // (e.g. the 40-migration add-project-documents-and-notes set, ~15 async
      // jobs) cumulatively exceeds 300 s even though each statement is fast —
      // the 2026-12-23 deploy timed out at 0071 after applying 0029-0070.
      // The runner is resumable (ledger-guarded), so a timeout only wastes the
      // attempt; the headroom makes a single invocation finish the batch.
      timeout: Duration.minutes(10),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §7 — no SQS, no VP,
        // no DynamoDB, no Secrets Manager).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const migrationProvider = new cr.Provider(this, 'MigrationProvider', {
      onEventHandler: migrationFunction,
    });
    new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyProjectManagementMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // -------------------------------------------- hub listener registration (CR)
    // The deploy-time TMF688 listener registration (design › §3, Migration
    // Plan 4): a small Lambda calling `POST {hubApiUrl}/tmf-api/event/v4/hub`
    // with `{callback: "sqs:project-management", query:
    // "component=product-ordering"}` using the component's OWN M2M token
    // (granted `registerHub` by the additive Cedar policy above). Ensure-
    // idempotent: 201 → done; 409 AlreadyRegistered → done (log + success);
    // any other error → fail the deploy. The hub verifies the pre-provisioned
    // queue's dead-letter policy (maxReceiveCount 5) and never mutates a
    // queue it does not own (the queue carries no `owner=event-hub` tag).
    const hubRegistrationFunction = new GalaxyPythonFunction(this, 'HubRegistrationFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', 'lambda', 'project-management-hub-registration'),
      handler: 'galaxy_project_management_hub_registration.handler.lambda_handler',
      description:
        'Galaxy project-management deploy-time hub listener registration custom resource (add-project-management-core)',
      timeout: Duration.minutes(2),
      environment: {
        GALAXY_HUB_API_URL: props.hubApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
      },
      policyStatements: [
        // Hub-registration function: the M2M secret read ONLY (design › §7 —
        // it calls the hub's HTTPS endpoint; no DSQL, no SQS, no VP, no
        // DynamoDB). The wildcard is confined to the project-management
        // secret path (Secrets Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });
    const hubRegistrationProvider = new cr.Provider(this, 'HubRegistrationProvider', {
      onEventHandler: hubRegistrationFunction,
    });
    new cdk.CustomResource(this, 'HubRegistration', {
      serviceToken: hubRegistrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyProjectManagementHubRegistration',
      // The registration parameters ride as resource properties (deploy-time
      // visibility in CFN events; the handler prefers them over env defaults).
      properties: {
        Callback: HUB_CALLBACK,
        Query: HUB_QUERY,
      },
    });

    // --------------------------------- flowback hub listener registration (CR)
    // add-appointment-flowback task 8.4 (design › Integration › deploy-time
    // listener registration — the delivered #6 pattern): the SECOND
    // registration CR, reusing the delivered `HubRegistrationFunction` +
    // provider (the design's "same function with a second CR instance"
    // option). It registers the flowback consumer as a TMF688 listener with
    // `{callback: "sqs:project-management-flowback", query:
    // "component=integration-hub"}` — the hub derives the queue name
    // (`galaxy-eventhub-project-management-flowback`, pre-provisioned below)
    // and the bus rule's source-prefix pattern (`urn:galaxy:integration-hub`
    // — the hub's boundary-enforced publish source, D3). Same M2M client +
    // secret scope; the `projectManagementRegisterHub` Cedar grant already
    // covers `registerHub` for this client — NO new Cedar policy. The handler
    // derives a per-callback Idempotency-Key (the delivered fixed key would
    // make the hub's idempotency gateway replay the FIRST registration's
    // stored result for the second — same handler + principal). Ensure-
    // idempotent (201 / 409 AlreadyRegistered → success). The delivered
    // registration above (component=product-ordering), its queue and its rule
    // are UNTOUCHED (D5). The CR is ordered AFTER the pre-provisioned flowback
    // queue below (the hub verifies the queue's dead-letter policy at
    // registration time; an explicit dependency makes the ordering a
    // guarantee, not the delivered de-facto one — the provider framework
    // Lambda takes minutes to create, the queue seconds).
    const hubRegistrationFlowbackResource = new cdk.CustomResource(this, 'HubRegistrationFlowback', {
      serviceToken: hubRegistrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyProjectManagementHubRegistration',
      properties: {
        Callback: HUB_CALLBACK_FLOWBACK,
        Query: HUB_QUERY_FLOWBACK,
      },
    });

    // ------------------- orchestration hub listener registration (CR, 5.3)
    // add-four-date-model task 5.3 (design › Integration › deploy-time
    // listener registration): the THIRD registration CR, reusing the delivered
    // `HubRegistrationFunction` + provider. It registers the orchestration
    // consumer channel with `{callback: "sqs:project-management-orch", query:
    // "component=orchestration"}` — the hub derives the queue name
    // (`galaxy-eventhub-project-management-orch`, pre-provisioned below) and
    // the bus rule's source-prefix pattern (`urn:galaxy:orchestration`). No
    // new Cedar policy: the delivered `projectManagementRegisterHub` grant
    // already covers `registerHub` for this client; the handler derives a
    // per-callback Idempotency-Key (the flowback CR precedent). The delivered
    // product-ordering and integration-hub registrations are UNTOUCHED. The
    // CR is ordered AFTER the pre-provisioned orchestration queue below (the
    // hub verifies the queue's dead-letter policy at registration time).
    const hubRegistrationOrchResource = new cdk.CustomResource(this, 'HubRegistrationOrch', {
      serviceToken: hubRegistrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyProjectManagementHubRegistration',
      properties: {
        Callback: HUB_CALLBACK_ORCH,
        Query: HUB_QUERY_ORCH,
      },
    });

    // ------------------------------------------------- documents bucket (D5)
    // The platform documents bucket (add-project-reporting-and-appointments
    // D5/§8): status-report PDFs under the server-generated
    // `project-reports/{projectId}/{reportId}.pdf` prefix. SSE (AWS-managed
    // key), public access blocked, versioning OFF (report keys are immutable
    // per export). The router Lambda's execution role is the ONLY writer/
    // reader, and only on the `project-reports/*` prefix (design › §7).
    const documentsBucket = new s3.Bucket(this, 'DocumentsBucket', {
      bucketName: DOCUMENTS_BUCKET,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      versioned: false,
      // The portal uploads and downloads from the browser with presigned requests.
      cors: webOrigins(PORTAL_ORIGIN).map((origin) => ({
        allowedOrigins: [origin],
        allowedMethods: [s3.HttpMethods.GET, s3.HttpMethods.PUT],
        allowedHeaders: ['*'],
        maxAge: 3600,
      })),
      removalPolicy: RemovalPolicy.DESTROY,
      // Dev: destroy on stack delete (galaxy-aws-deploy skill).
      autoDeleteObjects: true,
    });

    // SSL-only enforcement (AwsSolutions-S10 remediated, matching the
    // integration-hub OpenAPI bucket): deny any non-TLS request. The router
    // Lambda reads/writes over HTTPS, so this never blocks a legitimate call.
    documentsBucket.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['s3:*'],
        resources: [documentsBucket.bucketArn, `${documentsBucket.bucketArn}/*`],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // add-project-documents-and-notes (design › IAM/CDK deltas 2): the orphan
    // backstop — ONE lifecycle rule expiring the staging prefix after 1 day.
    // The rule's `prefix` scopes it to `project-documents-staging/` ONLY:
    // the `project-documents/` (immutable finals) and `project-reports/`
    // prefixes are excluded (a prefix-scoped rule never matches other keys).
    documentsBucket.addLifecycleRule({
      id: 'ExpireStagingUploads',
      prefix: 'project-documents-staging/',
      expiration: Duration.days(1),
    });

    // ------------------------------------------------- document policy (D4)
    // The deploy-free upload policy (add-project-documents-and-notes design ›
    // Configuration / D4 — ADR-0023): one SSM String parameter seeded with
    // the design's defaults. Operations edit it in place or via CLI — no
    // deployment. The router role's read-only grant is scoped to the EXACT
    // parameter ARN below (no wildcard).
    //
    // RC-PD-1 (code review): the parameter is seeded ONCE via a custom
    // resource — NOT as a CDK-managed `ssm.StringParameter`. A template-
    // managed value would be drift-corrected on every `cdk deploy`, silently
    // reverting any operator edit back to the declared defaults and breaking
    // the design's "edit in place, no deployment" promise. The seed CR's
    // handler creates the parameter only when absent (put WITHOUT overwrite)
    // and is a no-op on Update; Delete removes it with the stack. The exact
    // parameter ARN is deterministic (SSM parameter ARNs carry no random
    // suffix), so both grants below are ARN strings — still no wildcard.
    const documentPolicyParameterArn = `arn:aws:ssm:${region}:${account}:parameter${DOCUMENT_POLICY_PARAMETER}`;
    const documentPolicySeedFunction = new GalaxyPythonFunction(this, 'DocumentPolicySeedFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', 'lambda', 'project-management-document-policy-seed'),
      handler: 'galaxy_project_management_document_policy_seed.handler.lambda_handler',
      description:
        'Galaxy project-management document-policy SSM seed-once custom resource (RC-PD-1)',
      timeout: Duration.minutes(2),
      environment: {
        DOCUMENT_POLICY_PARAMETER: DOCUMENT_POLICY_PARAMETER,
        DOCUMENT_POLICY_DEFAULT: JSON.stringify(DEFAULT_DOCUMENT_POLICY),
      },
      policyStatements: [
        // Seed function: the THREE parameter verbs on the EXACT parameter ARN
        // (Get = the existence check, Put = the create-only seed, Delete =
        // stack-lifecycle cleanup). No wildcard, no other SSM surface.
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter', 'ssm:PutParameter', 'ssm:DeleteParameter'],
          resources: [documentPolicyParameterArn],
        }),
      ],
    });
    const documentPolicySeedProvider = new cr.Provider(this, 'DocumentPolicySeedProvider', {
      onEventHandler: documentPolicySeedFunction,
    });
    new cdk.CustomResource(this, 'DocumentPolicySeed', {
      serviceToken: documentPolicySeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyProjectManagementDocumentPolicySeed',
      // The seed parameters ride as resource properties (deploy-time
      // visibility in CFN events; the handler prefers them over env defaults)
      // + a contentHash property (board m-2078) so a bundled-handler change
      // re-fires the custom resource — but note the handler's Update branch
      // is a deliberate no-op (seed-once), so a re-fire only re-runs the
      // existence check; it never re-asserts or overwrites the value (board
      // m-2580: the comment used to overstate this as "re-invokes the seed").
      properties: {
        contentHash: bundledContentHash(documentPolicySeedFunction.entry),
        ParameterName: DOCUMENT_POLICY_PARAMETER,
        DefaultPolicy: JSON.stringify(DEFAULT_DOCUMENT_POLICY),
      },
    });

    // --------------------------------------------------------- project API (§4)
    // The authorizer seam is deliberately UNSET (design › §4: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is the
    // GalaxyHttpApi default (rateLimit 100 / burstLimit 50).
    const projectApi = new GalaxyHttpApi(this, 'ProjectManagementApi', {
      component: 'project-management',
      apiName: 'galaxy-dev-project-management',
      description: 'Galaxy project-management API (custom customerProject core + RAID/tasks)',
    });

    // The router Lambda (design › §4 — `project_management.router.handler`
    // dispatches the 16 contracted operations by path to the per-route
    // tmf_handler handlers; every operation traverses the Cedar gate fail
    // closed — T1/T2).
    const apiFunction = new GalaxyPythonFunction(this, 'ProjectManagementApiFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.router.handler',
      description: 'Galaxy project-management handlers (add-project-management-core)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id (human users) + the
        // project-management M2M client id (design › §8 — the two accepted
        // caller kinds; both are Identity/ComponentIdentities tokens resolved
        // at deploy) + the notifications M2M client id (add-notification-service
        // task 8.2) + — when wired — the product-ordering M2M client id
        // (add-project-hierarchy-model task 7.1: the internal releaseView read
        // bearer).
        GALAXY_AUTH_AUDIENCE: [
          props.webClientClientId,
          props.m2mClientId,
          props.notificationsM2mClientId,
          ...(props.productOrderingM2mClientId ? [props.productOrderingM2mClientId] : []),
        ].join(','),
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The order-context read base URL (fixed — no SSRF surface, design ›
        // §6/§7; the order-read client appends `/productOrder/{id}`). Reads
        // carry the component's OWN M2M token (ADR-0015).
        PRODUCT_ORDERING_BASE_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        // The dedicated M2M publisher client (ADR-0003/0004 — consumed from
        // ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // add-project-reporting-and-appointments (design › §8): the documents
        // bucket for the status-report PDFs + the presigned-URL TTL (default
        // 900 s = 15 min, threat-model R5). The presigned GET is signed with
        // the router role's credentials (the role needs GetObject on the
        // object or the URL 403s — design › §7).
        DOCUMENTS_BUCKET_NAME: DOCUMENTS_BUCKET,
        REPORT_DOWNLOAD_TTL_SECONDS: REPORT_DOWNLOAD_TTL_SECONDS,
        // Platform scheduling defaults (add-four-date-model 5.3; ADR-0039):
        // the cached SSM read (≤ 30 s TTL) for the live at-risk window on
        // reads and overrides; read-only on the exact parameter ARN.
        SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
        SCHEDULING_DEFAULTS_TTL_SECONDS: SCHEDULING_DEFAULTS_TTL_SECONDS,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §7 — T11). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per gated operation
        // (readProjectData / manageProjectData). The resource is the policy
        // store's ACTUAL ARN (passed from the identity stack), not a
        // hand-built string — the VP IAM check uses the store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a
        // missing verb 500s with AccessDenied at deploy smoke; GetItem read,
        // PutItem in-progress, UpdateItem success/failure, ConditionCheckItem
        // conditional writes, DeleteItem cleanup). The six commands run the
        // delivered IdempotencyGateway (design › §4).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [
            `arn:aws:dynamodb:${region}:${account}:table/${props.idempotencyTableName}`,
          ],
        }),
        // The dedicated M2M client secret (read at run time by m2m.py from
        // API AND consumer — design › §7). The wildcard is confined to the
        // project-management secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // add-project-reporting-and-appointments (design › §7, threat-model
        // R5): the documents bucket's `project-reports/*` prefix ONLY —
        // PutObject (the rendered PDF) + GetObject (the presigned GET is
        // signed with this role's credentials). No other bucket or prefix is
        // granted; everything else on the router role is #6's, unchanged.
        new iam.PolicyStatement({
          actions: ['s3:PutObject', 's3:GetObject'],
          resources: [`${documentsBucket.bucketArn}/project-reports/*`],
        }),
        // add-project-documents-and-notes (design › IAM/CDK deltas 1): the
        // TWO NEW document prefixes on the SAME documents bucket — the
        // delivered `project-reports/*` grant above is untouched.
        // `project-documents/*` — the immutable final keys: GetObject (the
        // presigned GET + the HEAD existence check), PutObject (confirm
        // copies the staged object here) and DeleteObject (the non-author
        // delete guard). The staging→final CopyObject is authorized by
        // GetObject on the SOURCE prefix + PutObject on the DESTINATION
        // prefix — AWS docs: a CopyObject requires s3:GetObject on the source
        // and s3:PutObject on the destination; there is NO `s3:CopyObject`
        // IAM action. Both prefixes carry Get+Put, so "copy source+
        // destination" is covered (board challenge m-2333).
        new iam.PolicyStatement({
          actions: ['s3:GetObject', 's3:PutObject', 's3:DeleteObject'],
          resources: [`${documentsBucket.bucketArn}/project-documents/*`],
        }),
        // `project-documents-staging/*` — the upload staging area: GetObject
        // (the HEAD staging check + the copy SOURCE), PutObject (the
        // presigned PUT lands here) and DeleteObject (the best-effort staging
        // cleanup; the 1-day lifecycle rule is the orphan backstop).
        new iam.PolicyStatement({
          actions: ['s3:GetObject', 's3:PutObject', 's3:DeleteObject'],
          resources: [`${documentsBucket.bucketArn}/project-documents-staging/*`],
        }),
        // ListBucket on the bucket ARN ONLY with the staging-prefix condition
        // (design › IAM/CDK deltas 1 — the prefix condition; never a bare
        // bucket-wide list).
        new iam.PolicyStatement({
          actions: ['s3:ListBucket'],
          resources: [documentsBucket.bucketArn],
          conditions: {
            StringLike: { 's3:prefix': 'project-documents-staging/*' },
          },
        }),
        // The deploy-free upload policy (design › Configuration): read-only,
        // scoped to the EXACT parameter ARN (no wildcard). RC-PD-1: the
        // parameter is seeded once by the DocumentPolicySeed CR above — the
        // ARN is deterministic (SSM parameter ARNs carry no random suffix),
        // so this is an exact ARN string, never a wildcard.
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [documentPolicyParameterArn],
        }),
        // Platform scheduling defaults (add-four-date-model 5.3; ADR-0039):
        // read-only on the EXACT parameter ARN (no wildcard, no write/delete
        // verb — all writes are operator IAM / the seed CR only, advisory A-2).
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [schedulingDefaultsParameterArn],
        }),
        // NO SQS grant (design › §7 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/project-management.yaml —
    // base path /tmf-api/projectManagement/v5) to the router Lambda: one
    // proxy route covering every method + sub-resource (the router
    // dispatches).
    const integration = new HttpLambdaIntegration('ProjectManagementIntegration', apiFunction);
    projectApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- delivery queue + DLQ + ESM (§3)
    // The async entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // event-fed projection (design › §3). The queue name is the hub's derived
    // delivery-queue name for the `sqs:project-management` registration
    // callback (`galaxy-eventhub-<consumerId>`); it carries NO
    // `owner=event-hub` tag, so the hub never deletes it on unregister.
    const deliveryDlq = new sqs.Queue(this, 'ProjectDeliveryDlq', {
      queueName: `${DELIVERY_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const deliveryQueue = new sqs.Queue(this, 'ProjectDeliveryQueue', {
      queueName: DELIVERY_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (order reads bounded, DSQL
      // transactions) and a redelivered in-flight message is safe — the
      // dedupe-on-eventId step is the complete redelivery guard (design › §3).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: deliveryDlq, maxReceiveCount: 5 },
    });

    // Queue policy (the delivered service-ordering delivery-queue pattern):
    // `SendMessage` ONLY from EventBridge (the hub's bus rule target; the hub
    // creates the rule at registration time) from this account over TLS —
    // plus the SSL-only enforcement (AwsSolutions-SQS4: an explicit Deny of
    // non-TLS requests). The queue policy is the authorization boundary for
    // the async entry (AR-1 — the consumer runs no Cedar step).
    deliveryQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [deliveryQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // EventBridge delivery and the ESM both use HTTPS, so this never blocks a
    // legitimate caller.
    deliveryQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [deliveryQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The consumer Lambda (design › §3/§8 — `project_management.consumer.
    // handler`, the SQS event-source entry). Env: the API function's env
    // MINUS ONLY the JWT/Cedar/idempotency vars, PLUS `EVENT_DEDUPE_TABLE_
    // NAME` — it RETAINS GALAXY_HUB_PUBLISH_URL, PRODUCT_ORDERING_BASE_URL,
    // GALAXY_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT, because the
    // projection reads the current order with the component's own M2M token
    // and publishes post-commit on the queue path too. No JWT/Cedar step on
    // the queue path — the queue policy is the authorization boundary (AR-1).
    const consumerFunction = new GalaxyPythonFunction(this, 'ProjectManagementConsumerFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.consumer.handler',
      description: 'Galaxy project-management event-fed consumer (add-project-management-core)',
      // Batch 10 × per-message work (order reads bounded, DSQL
      // transactions): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (design › §8): the projection's post-commit hub publish +
        // the order-context read need the M2M identity on the queue path too.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        PRODUCT_ORDERING_BASE_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // D12 (design › §6/§8): the customer-reference resolution base URL —
        // the consumer resolves the order's relatedParty customer through
        // party-account `resolveReferenceByExternalId` (the client appends
        // `/galaxy/party-account/v1/reference/Customer/{externalId}`). Fixed
        // — no SSRF surface; CONSUMER ONLY (the API function never resolves
        // customer references).
        PARTY_ACCOUNT_BASE_URL: props.partyAccountApiUrl,
        // The shared event-dedupe table (dedupe on detail.data.eventId
        // BEFORE any side effect — design › §3).
        EVENT_DEDUPE_TABLE_NAME: props.dedupeTableName,
        // Platform scheduling defaults (add-four-date-model 5.3; ADR-0039):
        // the cached SSM read for the live at-risk window on recomputation;
        // read-only on the exact parameter ARN.
        SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
        SCHEDULING_DEFAULTS_TTL_SECONDS: SCHEDULING_DEFAULTS_TTL_SECONDS,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer
        // runs the projection's transactions — design › §7).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The shared event-dedupe table: duplicate check (GetItem) + mark
        // (PutItem) — the two verbs the consumer's dedupe uses (design › §3;
        // TTL expires the marks). NO VP grant (AR-1 — the consumer makes no
        // Cedar call; the queue policy is the authorization boundary), NO
        // idempotency table (no gateway on the queue path). SQS consume is
        // granted below via grantConsumeMessages (queue + DLQ).
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [`arn:aws:dynamodb:${region}:${account}:table/${props.dedupeTableName}`],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the API
        // function (design › §7): the projection reads the M2M secret for the
        // order read and hub publish on the queue path too.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // Platform scheduling defaults (add-four-date-model 5.3; ADR-0039):
        // read-only on the EXACT parameter ARN (no wildcard, no write/delete
        // verb — all writes are operator IAM / the seed CR only, advisory A-2).
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [schedulingDefaultsParameterArn],
        }),
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the delivery
    // queue + DLQ ONLY (design › §7 — T11). grantConsumeMessages grants
    // exactly those two verbs per queue.
    deliveryQueue.grantConsumeMessages(consumerFunction);
    deliveryDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §3: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'ProjectManagementConsumerEsm', {
      eventSourceArn: deliveryQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ------------------------- command queue + DLQ + ESM (add-project-reporting-and-appointments D6)
    // The async command channel: a standard SQS queue (+ DLQ, maxReceiveCount
    // 5 — AGENTS.md §2.4) carrying the closed command envelopes
    // (`command`/`payload`/`idempotencyKey`/`correlationId`/`principal`) to
    // the command consumer, which runs the SAME command handlers the REST
    // router uses (one domain service, one result).
    const commandDlq = new sqs.Queue(this, 'ProjectCommandDlq', {
      queueName: `${COMMANDS_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const commandQueue = new sqs.Queue(this, 'ProjectCommandQueue', {
      queueName: COMMANDS_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the command consumer's 60 s timeout = 600 s
      // ceiling; 300 s covers the realistic case (the shared handlers are
      // bounded) and a redelivered in-flight message is safe — the shared
      // IdempotencyGateway is the complete redelivery guard (design › D6,
      // threat-model R12).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: commandDlq, maxReceiveCount: 5 },
    });

    // Queue policy (R1 — threat-model; closes the CDK side of board challenge
    // m-0919, the party-account T-12 precedent): NO `sqs:SendMessage` grant
    // is made here — the queue is IAM-only and SendMessage is granted ONLY
    // from scoped grants (never wildcarded), so no user-facing or
    // cross-service principal can produce. No in-stack sender exists today:
    // the trusted internal producers (product-ordering / order-operations
    // backends) add their scoped grants when they land; the deploy/test
    // tooling uses the deployer's credentials. The envelope `principal` is an
    // assertion by a TRUSTED PRODUCER — this restriction is the CDK half of
    // that trust invariant (the consumer half — fail-closed envelope parsing
    // + the same Cedar decision on every message — is task 6.1). The queue
    // policy (below) is the authorization boundary for the async entry.
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request.
    commandQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [commandQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The command consumer Lambda (design › D6/§7 —
    // `project_management.command_consumer.handler`, the SQS event-source
    // entry over the command queue). Env: the router's configuration MINUS
    // the JWT vars (the queue path verifies no JWT — the acting context is
    // rebuilt from the envelope's `principal` by a trusted producer), PLUS
    // `COMMAND_QUEUE_URL` (design › §8). It RETAINS the DSQL/VP/idempotency
    // vars (the same Cedar decision + the shared IdempotencyGateway run on
    // every message) and the hub publish URL + M2M identity (post-commit
    // publish of the appointment events, design › D8). No S3 grant (report
    // GENERATION is sync-only, D9 — the async commands are the appointment
    // commands + generateStatusReport, none of which touch the documents
    // bucket).
    const commandConsumerFunction = new GalaxyPythonFunction(this, 'ProjectCommandConsumerFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.command_consumer.handler',
      description: 'Galaxy project-management async command consumer (add-project-reporting-and-appointments)',
      // Batch 10 × per-message work (the shared handlers are bounded, DSQL
      // transactions): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // The SAME Cedar decision as the REST path runs on every message
        // (design › D6, threat-model R9 — no internal-command shortcut).
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        // The shared principal-scoped IdempotencyGateway (design › D6, R12 —
        // a redelivered or duplicated command returns the original result).
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // RETAINED (design › D8): the command handlers publish the appointment
        // events post-commit through the hub publish boundary with the
        // component's own M2M identity.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // The command queue's own URL (design › §8 — the ESM source).
        COMMAND_QUEUE_URL: commandQueue.queueUrl,
        // DROPPED (the queue path verifies no JWT): GALAXY_AUTH_ISSUER,
        // GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE. No S3 vars (D9 —
        // generation/export stay sync). GALAXY_POLICY_FORCE_FAIL is NEVER
        // set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §7 — the delivered ICA-12 pattern): the same cluster
        // grants as the router (the command handlers run the projection's
        // transactions).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // `ExecuteAPI:GalaxyIdentity` (design › §7): the SAME fail-closed
        // Cedar decision the router makes (the resource is the policy store's
        // ACTUAL ARN, never a hand-built string).
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency on the shared `galaxy-idempotency` table:
        // ALL FIVE verbs (the m-0015 lesson — a missing verb 500s with
        // AccessDenied at deploy smoke; the shared IdempotencyGateway uses
        // ConditionCheckItem + DeleteItem too). Design › §7 lists three verbs;
        // the five-verb grant is the delivered router pattern the shared
        // gateway requires (board challenge m-0928 — minor, posted).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [
            `arn:aws:dynamodb:${region}:${account}:table/${props.idempotencyTableName}`,
          ],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the
        // router (design › §7): post-commit publish reads the M2M secret on
        // the queue path too. The wildcard is confined to the
        // project-management secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO S3 grant (D9 — the async commands never touch the documents
        // bucket) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM. SQS
        // consume is granted below via grantConsumeMessages (queue + DLQ:
        // ReceiveMessage/DeleteMessage/GetQueueAttributes/
        // ChangeMessageVisibility — design › §7).
      ],
    });

    // The command consumer's ESM grants: the consume verbs on the command
    // queue + DLQ ONLY (design › §7 — least privilege).
    commandQueue.grantConsumeMessages(commandConsumerFunction);
    commandDlq.grantConsumeMessages(commandConsumerFunction);

    // The event source mapping (design › D6: batch size 10,
    // ReportBatchItemFailures — a permanent reject must not redeliver the
    // whole batch; transient failures raise → redelivery → DLQ after 5).
    new lambda.EventSourceMapping(this, 'ProjectCommandConsumerEsm', {
      eventSourceArn: commandQueue.queueArn,
      target: commandConsumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ------------------------- flowback queue + DLQ + ESM (add-appointment-flowback 8.4)
    // The pre-provisioned flowback channel (design › LLD Entry 2 /
    // Integration › deploy-time listener registration): the hub's bus rule
    // (registered by the `HubRegistrationFlowback` CR above with
    // `component=integration-hub`) delivers the hub's appointment events to
    // this queue. The name is the hub's derived `galaxy-eventhub-<consumerId>`
    // for the callback `sqs:project-management-flowback`; the queue carries NO
    // `owner=event-hub` tag, so the hub never deletes it on unregister (the
    // delivered convention). Standard queue (not FIFO — no per-order ordering
    // requirement; AGENTS.md §2.4).
    const flowbackDlq = new sqs.Queue(this, 'ProjectFlowbackDlq', {
      queueName: `${FLOWBACK_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const flowbackQueue = new sqs.Queue(this, 'ProjectFlowbackQueue', {
      queueName: FLOWBACK_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (the ingestion transactions are
      // bounded) and a redelivered in-flight message is safe — the
      // dedupe-on-eventId claim is the complete redelivery guard (design ›
      // LLD Entry 2 step 2; the claim is RELEASED on a transient failure
      // before raising, so a post-fix redrive reprocesses).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: flowbackDlq, maxReceiveCount: 5 },
    });

    // Order the flowback registration CR AFTER the pre-provisioned queue (the
    // CR's comment above carries the rationale): the hub verifies the queue's
    // dead-letter policy at registration time, and a hub-created queue (the
    // race loser) would collide with the CDK-managed one.
    hubRegistrationFlowbackResource.node.addDependency(flowbackQueue);

    // Queue policy (the delivered delivery-queue pattern): `SendMessage` ONLY
    // from EventBridge (the hub's bus rule target; the hub creates the rule at
    // registration time) from this account over TLS — plus the SSL-only
    // enforcement (AwsSolutions-SQS4). The queue policy is the authorization
    // boundary for the async entry (the consumer runs no Cedar step — D11).
    flowbackQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [flowbackQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // EventBridge delivery and the ESM both use HTTPS, so this never blocks a
    // legitimate caller.
    flowbackQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [flowbackQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The flowback consumer Lambda (design › LLD Entry 2 —
    // `project_management.flowback_consumer.handler`, the SQS event-source
    // entry). Env (design › Configuration): the delivered DSQL connection env
    // + `EVENT_DEDUPE_TABLE_NAME` (the fail-fast dedupe env) + the delivered
    // PM publisher identity (GALAXY_HUB_PUBLISH_URL / GALAXY_M2M_CLIENT_ID /
    // GALAXY_AUTH_TOKEN_ENDPOINT / GALAXY_M2M_SECRET_NAME — the announcements
    // reuse the delivered publisher identity). NO JWT/Cedar/idempotency vars
    // (the queue path makes no user-level decision — D11; the queue policy is
    // the authorization boundary).
    const flowbackConsumerFunction = new GalaxyPythonFunction(this, 'ProjectFlowbackConsumerFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.flowback_consumer.handler',
      description: 'Galaxy project-management flowback consumer (add-appointment-flowback)',
      // Batch 10 × per-message work (the ingestion transactions are bounded,
      // DSQL OCC-retried): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // The shared event-dedupe table (the consumer's claim/release dedupe
        // on `detail.data.eventId` BEFORE any side effect — design › LLD
        // Entry 2 step 2; the module fails fast at load without it).
        EVENT_DEDUPE_TABLE_NAME: props.dedupeTableName,
        // The delivered PM publisher identity (reused — the announcements
        // publish through the hub publish boundary with the component's own
        // M2M token; the client SECRET stays in Secrets Manager, read at run
        // time by m2m.py, never an env var).
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME. No order/party
        // base URLs (the flowback ingestion resolves projectRef against
        // `project_customer_project` in the SAME cluster — no cross-service
        // read). GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL connect on the shared cluster (the delivered PM-function grant
        // pattern — design › Security and IAM; the ingestion transactions run
        // against `project_appointment` / `project_customer_project` /
        // `project_flowback_rejection` / `project_outbox`). ICA-12: the
        // `admin` role requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The shared event-dedupe table: ALL FIVE verbs (the m-0928 lesson —
        // design › Security and IAM pins the five-verb grant for this
        // consumer: GetItem read, PutItem claim, UpdateItem, ConditionCheckItem
        // conditional writes, DeleteItem claim-release on a transient failure).
        // NO VP grant (D11 — ingestion is system-initiated and makes no
        // user-level decision; the queue policy is the authorization
        // boundary), NO idempotency table (no gateway on the queue path). SQS
        // consume is granted below via grantConsumeMessages (queue + DLQ).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [`arn:aws:dynamodb:${region}:${account}:table/${props.dedupeTableName}`],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the API +
        // delivery-consumer roles (design › Security and IAM): the
        // announcements reuse the delivered publisher identity. The wildcard
        // is confined to the project-management secret path (Secrets Manager
        // ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO S3 grant, NO events:PutEvents grant (publication goes through the
        // hub's HTTP publish boundary — ADR-0001), NO VP grant (D11).
      ],
    });

    // The flowback consumer's ESM grants: the consume verbs on the flowback
    // queue + DLQ ONLY (design › Security and IAM — least privilege:
    // ReceiveMessage/DeleteMessage/GetQueueAttributes/ChangeMessageVisibility).
    flowbackQueue.grantConsumeMessages(flowbackConsumerFunction);
    flowbackDlq.grantConsumeMessages(flowbackConsumerFunction);

    // The event source mapping (design › LLD Entry 2: batch size 10,
    // ReportBatchItemFailures — permanent outcomes ack; transient failures
    // release the dedupe claim + report the batch-item failure → SQS
    // redelivery → DLQ after 5).
    new lambda.EventSourceMapping(this, 'ProjectFlowbackConsumerEsm', {
      eventSourceArn: flowbackQueue.queueArn,
      target: flowbackConsumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // --------------- orchestration queue + DLQ + ESM (add-four-date-model 5.3)
    // The orchestration consumer channel (design › Workflows ›
    // Project-management consumer; Integration › hub registrations): the hub's
    // bus rule (registered by the `HubRegistrationOrch` CR above with
    // `component=orchestration`) delivers the orchestration events
    // (`PlanItemDateChangeEvent`, `PlanItemAtRisk*`, `PlanItemJeopardy*`, state
    // and fallout events) to this queue. The name is the hub's derived
    // `galaxy-eventhub-<consumerId>` for the callback
    // `sqs:project-management-orch`; the queue carries NO `owner=event-hub`
    // tag, so the hub never deletes it on unregister. Standard queue (not
    // FIFO — no per-order ordering requirement; AGENTS.md §2.4).
    const orchDlq = new sqs.Queue(this, 'ProjectOrchDlq', {
      queueName: `${ORCH_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const orchQueue = new sqs.Queue(this, 'ProjectOrchQueue', {
      queueName: ORCH_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (the orchestration branch recomputes
      // bounded order rows) and a redelivered in-flight message is safe — the
      // dedupe-on-eventId step is the complete redelivery guard (design › §3).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: orchDlq, maxReceiveCount: 5 },
    });

    // Order the orchestration registration CR AFTER the pre-provisioned queue
    // (the CR's comment above carries the rationale): the hub verifies the
    // queue's dead-letter policy at registration time, and a hub-created queue
    // (the race loser) would collide with the CDK-managed one.
    hubRegistrationOrchResource.node.addDependency(orchQueue);

    // Queue policy (the delivered delivery-queue pattern; advisory A-4 asks
    // for these CDK assertions): `SendMessage` ONLY from EventBridge (the
    // hub's bus rule target; the hub creates the rule at registration time)
    // from this account over TLS — plus the SSL-only enforcement
    // (AwsSolutions-SQS4: an explicit Deny of any non-TLS request). The queue
    // policy is the authorization boundary for the async entry (the consumer
    // runs no Cedar step — AR-1).
    orchQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [orchQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // EventBridge delivery and the ESM both use HTTPS, so this never blocks a
    // legitimate caller.
    orchQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [orchQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The consumer's ESM grants on the orchestration queue + DLQ ONLY
    // (design › Security and IAM: new queue + DLQ policy allows EventBridge
    // sqs:SendMessage and grantConsumeMessages to the consumer).
    orchQueue.grantConsumeMessages(consumerFunction);
    orchDlq.grantConsumeMessages(consumerFunction);

    // The second event source mapping on the delivered consumer function
    // (design › Workflows › Project-management consumer: two ESMs, existing
    // batch 10, ReportBatchItemFailures; the branch is selected by the
    // consuming queue's component). A transient failure raises a batch item
    // failure → SQS redelivery → DLQ after 5.
    new lambda.EventSourceMapping(this, 'ProjectManagementOrchConsumerEsm', {
      eventSourceArn: orchQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // -------------------- scheduled derived-date evaluator (5.3, ADR-0042)
    // The new scheduled evaluator Lambda (design › Workflows › Project-management
    // evaluator; ADR-0042): EventBridge Scheduler rate(5 min) invokes
    // `project_management.evaluator.handler` (timeout 60 s, memory 512 MB).
    // It ignores the scheduler payload, reads the scheduling defaults through
    // the cached shared reader (TTL ≤ 30 s), walks the non-final `project_order`
    // rows and evaluates each in one order-scoped transaction (diff/persist +
    // outbox events, published post-commit). Least-privilege role: DSQL
    // connect, the scoped M2M publisher secret read, exact-ARN
    // `ssm:GetParameter`, hub publish over HTTPS (no VP, no SQS, no
    // idempotency/dedupe table, no direct events, no S3).
    const evaluatorFunction = new GalaxyPythonFunction(this, 'ProjectManagementEvaluatorFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.evaluator.handler',
      description: 'Galaxy project-management scheduled derived-date evaluator (add-four-date-model)',
      timeout: Duration.seconds(60),
      memorySize: 512,
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // The delivered PM publisher identity (reused — announcements publish
        // through the hub publish boundary with the component's own M2M token;
        // the client SECRET stays in Secrets Manager, read at run time by
        // m2m.py, never an env var).
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // Platform scheduling defaults (add-four-date-model 5.3; ADR-0039):
        // the snapshot lead time for lazy backfill + the live at-risk window;
        // read-only on the exact parameter ARN.
        SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
        SCHEDULING_DEFAULTS_TTL_SECONDS: SCHEDULING_DEFAULTS_TTL_SECONDS,
        // DROPPED (the schedule path has no JWT/Cedar/idempotency/dedupe step
        // — design › Security and IAM: the evaluator role gets no VP, SQS or
        // idempotency-table grant): GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL,
        // GALAXY_AUTH_AUDIENCE, GALAXY_VP_POLICY_STORE_ID,
        // IDEMPOTENCY_TABLE_NAME, EVENT_DEDUPE_TABLE_NAME.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL connect on the shared cluster (the delivered PM-function grant
        // pattern — design › Security and IAM). ICA-12: the `admin` role
        // requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the API +
        // consumer roles (design › Security and IAM: evaluator gets the M2M
        // secret read for its publisher). The wildcard is confined to the
        // project-management secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // Platform scheduling defaults (add-four-date-model 5.3; ADR-0039):
        // read-only on the EXACT parameter ARN (no wildcard, no write/delete
        // verb — all writes are operator IAM / the seed CR only, advisory A-2).
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [schedulingDefaultsParameterArn],
        }),
        // NO VP grant, NO SQS grant, NO idempotency/dedupe-table grant, NO S3
        // grant and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // The 5-minute EventBridge Scheduler target: Scheduler is the ONLY
    // invoker; its target role grants lambda:InvokeFunction on the evaluator.
    const evaluatorTarget = new LambdaInvoke(evaluatorFunction);
    new scheduler.Schedule(this, 'ProjectEvaluatorSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(5)),
      target: evaluatorTarget,
    });

    // -------------------------------------- ProjectClient SSM config seam (7.2)
    // add-project-hierarchy-model task 7.2 (design › Configuration › SSM
    // parameter; Security and IAM › SSM config seam; board m-4084; ADR-0045
    // revision): the component-neutral SSM configuration seam for the
    // product-ordering ProjectClient. THIS stack is the SOLE WRITER of the
    // parameter, written from its OWN `ApiEndpoint` output — so
    // product-ordering learns the base URL at invocation from the parameter
    // NAME only, with NO stack-level PO → PM reference (breaks the CDK
    // DependencyCycle while keeping the delivered deploy order
    // ProductOrdering → ProjectManagement). Free-tier standard parameter;
    // infrastructure-written configuration, never request- or event-derived
    // (no SSRF surface).
    const ssmEnv = this.node.tryGetContext('env') ?? 'dev';
    new ssm.StringParameter(this, 'ProjectManagementApiEndpointParameter', {
      parameterName: `/galaxy/${ssmEnv}/project-management/api-endpoint`,
      stringValue: projectApi.api.apiEndpoint,
      tier: ssm.ParameterTier.STANDARD,
      description:
        'Galaxy project-management HTTP API endpoint (the product-ordering ProjectClient base URL; SSM config seam, board m-4084)',
    });

    // ---------------------------------------------------------------- outputs
    this.apiEndpoint = projectApi.api.apiEndpoint;
    new CfnOutput(this, 'ApiEndpoint', {
      value: projectApi.api.apiEndpoint,
      description: 'Project-management HTTP API endpoint',
    });
    new CfnOutput(this, 'DeliveryQueueUrl', {
      value: deliveryQueue.queueUrl,
      description: 'Project-management delivery queue URL (the hub bus-rule target)',
    });
    // add-project-reporting-and-appointments (design › §8, Migration Plan 4):
    // the async command channel + the documents bucket (the deploy-stage
    // smoke test 9.1 asserts both outputs).
    new CfnOutput(this, 'CommandQueueUrl', {
      value: commandQueue.queueUrl,
      description: 'Project-management command queue URL (the async command channel, D6)',
    });
    // add-appointment-flowback task 8.4 (design › LLD Entry 2): the flowback
    // queue URL (the hub bus-rule target; the deploy smoke asserts it).
    new CfnOutput(this, 'FlowbackQueueUrl', {
      value: flowbackQueue.queueUrl,
      description: 'Project-management flowback queue URL (the hub bus-rule target, component=integration-hub)',
    });
    new CfnOutput(this, 'DocumentsBucketName', {
      value: documentsBucket.bucketName,
      description: 'Galaxy documents bucket (status-report PDFs under project-reports/)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // service-ordering / party-account stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › §4). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst) and are rejected with a TMF 401.
    Validations.of(projectApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › §4); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the consumer's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the delivery queue (the surface
    // EventBridge writes to).
    Validations.of(deliveryDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the delivery ' +
        'queue, the surface EventBridge writes to (design › §3/§7).',
    });

    // SQS4 — the command DLQ is internal too: only SQS's own redrive writes to
    // it and only the command consumer's ESM reads from it; there is no
    // external principal. SSL-only enforcement is applied to the command
    // queue (the surface trusted producers write to).
    Validations.of(commandDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The command DLQ is internal (only SQS redrive writes to it; no external principal ' +
        'can reach it); SSL-only enforcement (aws:SecureTransport) is applied to the command ' +
        'queue, the surface producers write to (add-project-reporting-and-appointments D6).',
    });

    // SQS4 — the flowback DLQ is internal too: only SQS's own redrive writes
    // to it and only the flowback consumer's ESM reads from it; there is no
    // external principal. SSL-only enforcement is applied to the flowback
    // queue (the surface EventBridge writes to).
    Validations.of(flowbackDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The flowback DLQ is internal (only SQS redrive writes to it; no external principal ' +
        'can reach it); SSL-only enforcement (aws:SecureTransport) is applied to the flowback ' +
        'queue, the surface EventBridge writes to (add-appointment-flowback design › LLD Entry 2).',
    });

    // SQS4 — the orchestration DLQ is internal too: only SQS's own redrive
    // writes to it and only the consumer's ESM reads from it; there is no
    // external principal. SSL-only enforcement is applied to the orchestration
    // queue (the surface EventBridge writes to).
    Validations.of(orchDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The orchestration DLQ is internal (only SQS redrive writes to it; no external principal ' +
        'can reach it); SSL-only enforcement (aws:SecureTransport) is applied to the orchestration ' +
        'queue, the surface EventBridge writes to (add-four-date-model 5.3).',
    });

    // S1 — server access logs are off on the documents bucket. It holds
    // status-report PDFs for a dev showcase; the design (add-project-
    // reporting-and-appointments §7/§8) does not require access logs, and S3
    // access logs must target a SEPARATE bucket, which would itself trip S1
    // (a log bucket cannot log to itself) — so a second bucket + a suppression
    // would be needed for no showcase value. SSL-only enforcement (S10) IS
    // remediated above; public access is blocked (BLOCK_ALL).
    Validations.of(documentsBucket).acknowledge({
      id: 'AwsSolutions-S1',
      reason:
        'The documents bucket holds status-report PDFs for a dev showcase; the design does ' +
        'not require server access logs. S3 access logs must target a separate bucket, which ' +
        'would itself trip S1 (a log bucket cannot log to itself), so enabling them would add ' +
        'a second bucket + a suppression for no showcase value. SSL-only enforcement ' +
        '(AwsSolutions-S10) is remediated via a deny policy; public access is blocked.',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution roles carry the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (design › §7 — T11).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §7).';
    // IAM5 — the API + consumer + command-consumer + hub-registration roles'
    // secret grants use a trailing wildcard (Secrets Manager ARNs carry a
    // random suffix), confined to the project-management secret path; the API
    // role's documents-bucket grant uses the `project-reports/*` prefix
    // wildcard (design › §7 — both confined, never account-wide).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard confined to the galaxy/dev/project-management secret path, ' +
      'and the documents-bucket grant uses the project-reports/* prefix wildcard ' +
      '(add-project-reporting-and-appointments design › §7); neither is account-wide. ' +
      'add-project-documents-and-notes (design › IAM/CDK deltas 4) extends the SAME ' +
      'acknowledgement verbatim to the two new document prefixes ' +
      '(project-documents/* and project-documents-staging/*) — same rationale: ' +
      'prefix-scoped wildcard grants on the documents bucket, never account-wide.';

    for (const fn of [
      migrationFunction,
      hubRegistrationFunction,
      apiFunction,
      consumerFunction,
      commandConsumerFunction,
      flowbackConsumerFunction,
      documentPolicySeedFunction,
      evaluatorFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API + consumer +
    // command-consumer + flowback-consumer + evaluator + hub-registration
    // secret grants; the API role's project-reports/* prefix grant).
    for (const fn of [
      apiFunction,
      consumerFunction,
      commandConsumerFunction,
      flowbackConsumerFunction,
      evaluatorFunction,
      hubRegistrationFunction,
    ]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The EventBridge Scheduler target role (SchedulerRoleForTarget-<hash>)
    // grants lambda:InvokeFunction on the evaluator function ARN with a
    // version/alias suffix (:<name>:*) — the trailing wildcard is how Scheduler
    // targets a function version, not an over-broad grant (aws-cdk-lib
    // aws-scheduler-targets LambdaInvoke internal role).
    for (const child of this.node.children) {
      const leaf = child.node.path.split('/').pop() ?? '';
      if (leaf.startsWith('SchedulerRoleForTarget')) {
        Validations.of(child).acknowledge({
          id: 'AwsSolutions-IAM5',
          reason:
            'EventBridge Scheduler invokes the evaluator via lambda:InvokeFunction on the ' +
            'function ARN with the version/alias suffix (:<name>:*); the trailing wildcard ' +
            'is how Scheduler targets a function version, not an over-broad grant ' +
            '(aws-cdk-lib aws-scheduler-targets LambdaInvoke internal role).',
        });
      }
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [migrationProvider, hubRegistrationProvider, documentPolicySeedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}