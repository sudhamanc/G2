/**
 * AgentRuntimeStack — the agent runtime baseline (add-agent-runtime-and-mcp-gateway,
 * ADR-0054 D2/D3/D4/D8). Prop-driven: `infra/bin/galaxy.ts` passes the live
 * outputs in task 6.4; every test instantiates it with fixture props.
 *
 * Task 6.1 (this half) delivers:
 *  - one L1 `AWS::BedrockAgentCore::Gateway` (MCP protocol, inbound
 *    `CUSTOM_JWT` admitting the agent-runtime M2M client only — no
 *    `allowedAudience`, so a user token or any other component's M2M token is
 *    refused at the gateway edge, S-2);
 *  - one request+response interceptor configuration treating the
 *    gateway-guard Lambda as both interception points with
 *    `passRequestHeaders: true` (the caller token travels on
 *    `X-Galaxy-Caller-Token`, consumed by the guard and never propagated);
 *  - two L1 `AWS::BedrockAgentCore::GatewayTarget`s generated at synthesis from
 *    the consumed contracts plus the typed allowlists (product-catalog: three
 *    catalog tools; notifications: the closed five-input
 *    `list_my_notifications` read), with the two propagated request headers
 *    and **no** outbound credential provider — the guard injects the acting
 *    user's `Authorization` (T-4, E-4, E-1);
 *  - the gateway-guard Lambda (the same `agents/sample-agent` project, base
 *    dependency set only — no ADK/LiteLLM in the asset, VI-7), held to
 *    `AWSLambdaBasicExecutionRole` only and reachable only through the
 *    gateway service role (S-6, E-8, H-6);
 *  - the gateway service role: `lambda:InvokeFunction` on the guard function
 *    ARN only, trusted by `bedrock-agentcore.amazonaws.com` with the
 *    `aws:SourceAccount` / `aws:SourceArn` conditions (E-9);
 *  - the append-only `galaxy-agent-tool-audit` DynamoDB table (on-demand,
 *    SSE AWS-managed, TTL `expiresAt`, PITR off in dev, `DESTROY` — T-12,
 *    I-13);
 *  - the `GatewayUrl`, `GatewayId` and `AuditTableName` outputs.
 *
 * Task 6.2 (the runtime half) adds:
 *  - the `SampleAgentRuntime` L2 `Runtime` for the shared ADK sample agent
 *    (`sample_agent`, PUBLIC network with no VPC, CUSTOM_JWT for the web
 *    client user token, lifecycle 900/3600 s, `X-Correlation-Id` passed
 *    through, the non-secret environment map only, arm64 Docker asset built
 *    from `agents/sample-agent/Dockerfile`);
 *  - the `SampleAgentRuntimeExecutionRole` (trusted for `runtime/sample_agent*`)
 *    holding exactly the L2 runtime base permissions, the ECR pull grants from
 *    the image asset, `secretsmanager:GetSecretValue` on the three named
 *    secret scopes (the runtime client secret path named explicitly, SV-12),
 *    `verifiedpermissions:IsAuthorized` on the policy-store ARN and
 *    `dynamodb:PutItem` on the audit table ARN only (E-10);
 *  - the `AgentRuntimeArn` and `AgentRuntimeId` outputs and the written-reason
 *    `AwsSolutions-IAM5` acknowledgment on the runtime role.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as bedrockagentcore from 'aws-cdk-lib/aws-bedrockagentcore';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3deploy from 'aws-cdk-lib/aws-s3-deployment';
import { Platform } from 'aws-cdk-lib/aws-ecr-assets';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { DEFAULT_TARGET_ALLOWLISTS, type TargetAllowlist } from './agent-runtime/allowlists';
import {
  INLINE_PAYLOAD_LIMIT_BYTES,
  buildTargetSpecs,
  parseContractYaml,
  type OpenApiDocument,
  type TargetSpecInput,
} from './agent-runtime/gateway-spec';
import type { Construct } from 'constructs';

const REPO_ROOT = path.resolve(__dirname, '..', '..');

/** Gateway name: 1-48 chars, unique per account (design › AgentCore CDK shapes). */
const GATEWAY_NAME = 'galaxy-dev-agent-runtime-gateway';
/** MCP protocol version supported by the installed client (VI-3). */
const GATEWAY_SUPPORTED_MCP_VERSION = '2025-03-26';
/** The 10-character service suffix of an AgentCore gateway ARN (aws:SourceArn pattern). */
const GATEWAY_ARN_SUFFIX_PLACEHOLDERS = '??????????';
/** The guard Lambda entry point (one Lambda, both interception points). */
const GUARD_HANDLER = 'galaxy_sample_agent.gateway_guard.handler.lambda_handler';
/** The guard Lambda bundles only the base dependency set of this workspace member (VI-7). */
const GUARD_ENTRY = path.join(REPO_ROOT, 'agents', 'sample-agent');
/** Fixed by ADR-0054 D4 (design › Data model). */
const AUDIT_TABLE_NAME = 'galaxy-agent-tool-audit';
/** TTL attribute the runtime sets to `recordedAt + auditRetentionDays` (epoch seconds). */
const AUDIT_TTL_ATTRIBUTE = 'expiresAt';
/** The two headers the gateway forwards from the interceptor to the target (Authorization is not allowlistable). */
const ALLOWED_REQUEST_HEADERS = ['X-Correlation-Id', 'Idempotency-Key'];
/** The AgentCore runtime name (pattern `^[a-zA-Z][a-zA-Z0-9_]{0,47}$`, no hyphen). */
const RUNTIME_NAME = 'sample_agent';
/** Runtime description (design › AgentCore CDK shapes). */
const RUNTIME_DESCRIPTION =
  'Galaxy sample agent — shared ADK runtime baseline (profile resolution, gateway tools, ' +
  'permission/confirmation gate)';
/** The runtime image Dockerfile, relative to the repository-root build context. */
const RUNTIME_ARTIFACT_DOCKERFILE = 'agents/sample-agent/Dockerfile';
/**
 * Docker build-context exclusions. The repo root is the build context so the
 * workspace `pyproject.toml`/`uv.lock`, `packages/agent-tracing` and
 * `agents/sample-agent` are all present; everything the Dockerfile does not
 * copy (plus local dev caches and virtualenvs, never part of the image) is
 * excluded so the staged context stays small.
 */
const RUNTIME_ARTIFACT_EXCLUDES = [
  'apps',
  'simulators',
  'infra',
  'services',
  'tests',
  'docs',
  'node_modules',
  '.git',
  '.factory',
  '.opencode',
  'dist',
  'cdk.out',
  '.venv',
  '.agents',
  '.pytest_cache',
  '.ruff_cache',
  '.mypy_cache',
  '.coverage',
  '__pycache__',
];
/** The runtime M2M client secret path (name only — never a value, SV-12). */
const M2M_CLIENT_SECRET_NAME = 'galaxy/dev/agent-runtime/m2m-client-secret';
/** The runtime's tool allowlist (the three catalog tools). */
const RUNTIME_TOOL_ALLOWLIST =
  'listProductSpecification,getProductSpecification,updateProductSpecification';
/** Idle session timeout (seconds) — design § Runtime HTTP contract. */
const RUNTIME_IDLE_SESSION_TIMEOUT_SECONDS = 900;
/** Maximum runtime session lifetime (seconds) — design § Runtime HTTP contract. */
const RUNTIME_MAX_LIFETIME_SECONDS = 3600;
/** The one request header passed through to the runtime. */
const RUNTIME_ALLOWLISTED_HEADERS = ['X-Correlation-Id'];
/** Static tool → component map for the guard (design › Configuration › Guard environment). */
const GUARD_TOOL_COMPONENT_MAP: Readonly<Record<string, string>> = {
  listProductSpecification: 'product-catalog',
  getProductSpecification: 'product-catalog',
  updateProductSpecification: 'product-catalog',
  list_my_notifications: 'notifications',
};

export interface AgentRuntimeStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — issuer / JWKS / discovery URL derivation. */
  readonly userPoolId: string;
  /** The PKCE web client id (Identity) — the only audience the guard accepts for the caller token. */
  readonly webClientClientId: string;
  /** The client-credentials token endpoint (Identity). */
  readonly authTokenEndpoint: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — used by task 6.2's runtime env. */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the runtime role's `IsAuthorized` target (task 6.2). */
  readonly policyStoreArn: string;
  /** The agent-runtime M2M client id (ComponentIdentities `agentRuntimeClientId`) — the gateway's only allowed client. */
  readonly agentRuntimeClientId: string;
  /** The deployed product-catalog API endpoint (ProductCatalog output) — the product-catalog target `servers[0].url`. */
  readonly productCatalogApiEndpoint: string;
  /** The deployed notifications API endpoint (Notifications `ApiEndpoint` output) — the notifications target `servers[0].url`. */
  readonly notificationsApiEndpoint: string;
  /** The deployed model-registry API endpoint (ModelRegistry `ApiEndpoint` output) — the runtime env (task 6.2). */
  readonly modelRegistryApiEndpoint: string;
  /** Gateway target allowlists; defaults to `DEFAULT_TARGET_ALLOWLISTS` (two targets). */
  readonly targetAllowlists?: readonly TargetAllowlist[];
  /** TTL window of the audit table records in days; default 90 (7,776,000 s). */
  readonly auditRetentionDays?: number;
}

/** `product-catalog` → `ProductCatalogTarget`, `notifications` → `NotificationsTarget`. */
function targetConstructId(targetName: string): string {
  const pascal = targetName
    .split(/[^0-9a-zA-Z]+/)
    .filter((part) => part.length > 0)
    .map((part) => `${part.charAt(0).toUpperCase()}${part.slice(1)}`)
    .join('');
  return `${pascal}Target`;
}

export class AgentRuntimeStack extends cdk.Stack {
  /** The AgentCore Gateway (MCP endpoint; the runtime's `GALAXY_GATEWAY_URL` uses `gatewayUrl`). */
  public readonly gateway: bedrockagentcore.CfnGateway;
  /** The gateway's MCP endpoint URL (`AWS::BedrockAgentCore::Gateway` `GatewayUrl` attribute). */
  public readonly gatewayUrl: string;
  /** The append-only `galaxy-agent-tool-audit` table (`dynamodb:PutItem` only on the runtime role). */
  public readonly auditTable: dynamodb.Table;
  /** The gateway-guard interceptor Lambda. */
  public readonly guardFunction: GalaxyPythonFunction;

  constructor(scope: Construct, id: string, props: AgentRuntimeStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'agent-runtime');

    const region = this.region;
    const account = this.account;
    const targetAllowlists = props.targetAllowlists ?? DEFAULT_TARGET_ALLOWLISTS;
    const auditRetentionDays = props.auditRetentionDays ?? 90;

    // Derived Cognito endpoints (design › Configuration): one issuer, one
    // JWKS URL (the guard validates the caller token), one discovery URL (the
    // gateway's CUSTOM_JWT inbound authorizer).
    const issuer = `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`;
    const jwksUrl = `${issuer}/.well-known/jwks.json`;
    const discoveryUrl = `${issuer}/.well-known/openid-configuration`;

    // ------------------------------------------------------- audit table (D4)
    // Append-only refusal/outcome records keyed by correlation id (PK
    // `correlationId`, SK `recordedAtToolId`). On-demand (no standing charge),
    // SSE AWS-managed, TTL `expiresAt` (the runtime writes recordedAt + the
    // retention window), PITR off in dev (AwsSolutions-DDB3 acknowledged
    // below), DESTROY so teardown leaves nothing behind (threat-model T-12 /
    // I-13, design › Data model).
    const auditTable = new dynamodb.Table(this, 'AgentToolAuditTable', {
      tableName: AUDIT_TABLE_NAME,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'correlationId', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'recordedAtToolId', type: dynamodb.AttributeType.STRING },
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      timeToLiveAttribute: AUDIT_TTL_ATTRIBUTE,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: false },
      removalPolicy: RemovalPolicy.DESTROY,
    });
    this.auditTable = auditTable;

    // ----------------------------------------- gateway-guard Lambda (S-4/VI-1)
    // One Lambda for both interception points (`REQUEST` + `RESPONSE`). No
    // `policyStatements` on purpose: the CDK default execution role carries
    // only the AWS-managed AWSLambdaBasicExecutionRole (CloudWatch Logs write)
    // — no secrets, no Verified Permissions, no DynamoDB, no S3, no Events
    // (threat-model E-8/S-6). No Function URL is created: the gateway service
    // role is the only principal that invokes it (H-6). The environment holds
    // the auth settings and the static tool → component map only — never a
    // secret.
    const guardFunction = new GalaxyPythonFunction(this, 'GatewayGuardFunction', {
      component: 'agent-runtime',
      entry: GUARD_ENTRY,
      handler: GUARD_HANDLER,
      description:
        'Galaxy AgentCore Gateway interceptor — caller-token re-validation, ' +
        'Authorization override and error normalisation (add-agent-runtime-and-mcp-gateway)',
      environment: {
        GALAXY_AUTH_ISSUER: issuer,
        GALAXY_AUTH_JWKS_URL: jwksUrl,
        GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        GALAXY_GUARD_TOOL_COMPONENT_MAP: JSON.stringify(GUARD_TOOL_COMPONENT_MAP),
        POWERTOOLS_SERVICE_NAME: 'gateway-guard',
        POWERTOOLS_METRICS_NAMESPACE: 'Galaxy',
        POWERTOOLS_TRACE_DISABLED: 'true',
      },
    });
    this.guardFunction = guardFunction;

    // ------------------------------------------------ gateway service role (E-9)
    // Trusted by bedrock-agentcore.amazonaws.com only for gateways of this
    // account whose ARN matches this named gateway (`aws:SourceAccount` +
    // `aws:SourceArn` with the 10-character service suffix). The role invokes
    // the guard function ARN only — no other action, no component IAM.
    const gatewayRole = new iam.Role(this, 'GatewayServiceRole', {
      description:
        'Galaxy AgentCore Gateway service role - invokes the gateway-guard interceptor only',
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: {
            'aws:SourceArn':
              `arn:aws:bedrock-agentcore:${region}:${account}:gateway/` +
              `${GATEWAY_NAME}-${GATEWAY_ARN_SUFFIX_PLACEHOLDERS}`,
          },
        },
      }),
    });
    gatewayRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ['lambda:InvokeFunction'],
        resources: [guardFunction.functionArn],
      }),
    );

    // ------------------------------------- generated target documents (T-4/I-5)
    // Each target's OpenAPI document is regenerated at synthesis from the
    // consumed component contract plus the typed allowlist, and points at the
    // deployed component endpoint (`servers[0].url`). An allowlisted operation
    // missing from the contract throws here, before any resource is created.
    const endpointByComponent: Readonly<Record<string, string>> = {
      'product-catalog': props.productCatalogApiEndpoint,
      notifications: props.notificationsApiEndpoint,
    };
    const targetInputs: TargetSpecInput[] = targetAllowlists.map((allowlist) => {
      const endpoint = endpointByComponent[allowlist.component];
      if (endpoint === undefined) {
        throw new Error(
          `No component API endpoint configured for gateway target "${allowlist.targetName}" ` +
            `(component "${allowlist.component}")`,
        );
      }
      const contractFile = path.join(REPO_ROOT, allowlist.contractPath);
      const contract: OpenApiDocument = parseContractYaml(
        fs.readFileSync(contractFile, 'utf8'),
        allowlist.contractPath,
      );
      return { allowlist, contract, serversUrl: endpoint };
    });
    const targetSpecs = buildTargetSpecs(targetInputs);

    // ------------------------------------------------------------ gateway (S-2)
    // MCP protocol; inbound CUSTOM_JWT with `allowedClients` = the runtime M2M
    // client id only and **no** `allowedAudience` — a user token or another
    // component's M2M token is refused before any interceptor or target. One
    // interceptor configuration covers REQUEST and RESPONSE for the guard with
    // `passRequestHeaders: true` so `X-Galaxy-Caller-Token` reaches it (the
    // guard never logs it). No KMS key (AWS-managed), policy engine, domain
    // override or WAF.
    const gateway = new bedrockagentcore.CfnGateway(this, 'Gateway', {
      name: GATEWAY_NAME,
      description: 'Galaxy agent tool gateway — allowlisted component contracts as MCP tools',
      protocolType: 'MCP',
      protocolConfiguration: {
        mcp: {
          supportedVersions: [GATEWAY_SUPPORTED_MCP_VERSION],
          instructions:
            'Galaxy component APIs exposed as curated MCP tools. Authenticate with the ' +
            'agent-runtime M2M client; pass the acting user token on X-Galaxy-Caller-Token.',
        },
      },
      authorizerType: 'CUSTOM_JWT',
      authorizerConfiguration: {
        customJwtAuthorizer: {
          discoveryUrl,
          allowedClients: [props.agentRuntimeClientId],
        },
      },
      interceptorConfigurations: [
        {
          interceptor: { lambda: { arn: guardFunction.functionArn } },
          interceptionPoints: ['REQUEST', 'RESPONSE'],
          inputConfiguration: { passRequestHeaders: true },
        },
      ],
      roleArn: gatewayRole.roleArn,
    });
    this.gateway = gateway;
    this.gatewayUrl = gateway.attrGatewayUrl;

    // ------------------------------------------- gateway targets (one per allowlist)
    // Each taget exposes only the allowlisted operations; `metadataConfiguration`
    // allows the two propagated headers (`Authorization` is supplied by the
    // interceptor and is not allowlistable), and no `credentialProviderConfigurations`
    // is set: the guard supplies the acting user's Authorization (no service
    // account, E-1). The docs stay inline well under the 32,768-byte limit; the
    // S3 branch below activates automatically only above it (VI-4).
    let schemaBucket: s3.Bucket | undefined;
    for (const spec of targetSpecs) {
      let targetConfiguration: bedrockagentcore.CfnGatewayTarget.TargetConfigurationProperty;
      if (spec.inlinePayloadBytes <= INLINE_PAYLOAD_LIMIT_BYTES) {
        targetConfiguration = {
          mcp: { openApiSchema: { inlinePayload: spec.inlinePayload } },
        };
      } else {
        if (schemaBucket === undefined) {
          schemaBucket = new s3.Bucket(this, 'GatewayTargetSchemasBucket', {
            encryption: s3.BucketEncryption.S3_MANAGED,
            blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
            enforceSSL: true,
            removalPolicy: RemovalPolicy.DESTROY,
            autoDeleteObjects: true,
          });
        }
        const objectKey = `gateway-targets/${spec.targetName}.openapi.json`;
        new s3deploy.BucketDeployment(this, `GatewayTargetSchema${targetConstructId(spec.targetName)}`, {
          destinationBucket: schemaBucket,
          destinationKeyPrefix: 'gateway-targets',
          sources: [s3deploy.Source.jsonData(`${spec.targetName}.openapi.json`, spec.document)],
          prune: false,
        });
        gatewayRole.addToPolicy(
          new iam.PolicyStatement({
            actions: ['s3:GetObject'],
            resources: [schemaBucket.arnForObjects(objectKey)],
          }),
        );
        targetConfiguration = {
          mcp: {
            openApiSchema: { s3: { uri: `s3://${schemaBucket.bucketName}/${objectKey}` } },
          },
        };
      }
      new bedrockagentcore.CfnGatewayTarget(this, targetConstructId(spec.targetName), {
        gatewayIdentifier: gateway.attrGatewayIdentifier,
        name: spec.targetName,
        description: `Galaxy ${spec.targetName} API — allowlisted operations only`,
        targetConfiguration,
        metadataConfiguration: {
          allowedRequestHeaders: [...ALLOWED_REQUEST_HEADERS],
        },
      });
    }

    // ------------------------------------------------ runtime execution role (E-10)
    // Trusted by bedrock-agentcore.amazonaws.com only for runtime resources of
    // this account whose ARN matches `runtime/sample_agent*`. The L2 Runtime
    // construct adds the AgentCore runtime base permissions and the image
    // asset's bind adds the ECR pull grants; this role adds exactly the three
    // data grants of the design table — the three named secret scopes
    // (SV-12 names the runtime M2M client secret path explicitly),
    // IsAuthorized on the existing policy store, and PutItem on the audit
    // table — and nothing else (no events, SQS, S3, DSQL, cognito-idp,
    // bedrock:InvokeModel or component API IAM).
    const runtimeRole = new iam.Role(this, 'SampleAgentRuntimeExecutionRole', {
      description:
        'Galaxy sample-agent runtime execution role - AgentCore runtime base, ' +
        'scoped model/runtime/Langfuse secrets, Verified Permissions and audit PutItem',
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: {
            'aws:SourceArn':
              `arn:aws:bedrock-agentcore:${region}:${account}:runtime/${RUNTIME_NAME}*`,
          },
        },
      }),
    });
    runtimeRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'SecretsManagerRead',
        actions: ['secretsmanager:GetSecretValue'],
        resources: [
          `arn:aws:secretsmanager:${region}:${account}:secret:galaxy-model-*`,
          `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_CLIENT_SECRET_NAME}*`,
          `arn:aws:secretsmanager:${region}:${account}:secret:galaxy/langfuse*`,
        ],
      }),
    );
    runtimeRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'VerifyPermissionsAuthorize',
        actions: ['verifiedpermissions:IsAuthorized'],
        resources: [props.policyStoreArn],
      }),
    );
    runtimeRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'AuditPutItem',
        actions: ['dynamodb:PutItem'],
        resources: [auditTable.tableArn],
      }),
    );

    // -------------------------------------------- sample-agent runtime (6.2, Q1)
    // One AgentCore Runtime hosting the shared ADK sample agent. PUBLIC
    // network (no VPC/NAT), CUSTOM_JWT authorizer for the web client's user
    // access token, the 900 s idle / 3600 s lifetime bounds, X-Correlation-Id
    // passed through, and the non-secret environment map only — never a
    // secret value. tracingEnabled/loggingConfigs/platformVersion omitted
    // (AgentCore X-Ray/CloudWatch delivery needs account-level Transaction
    // Search; service defaults otherwise).
    const runtime = new bedrockagentcore.Runtime(this, 'SampleAgentRuntime', {
      runtimeName: RUNTIME_NAME,
      description: RUNTIME_DESCRIPTION,
      agentRuntimeArtifact: bedrockagentcore.AgentRuntimeArtifact.fromAsset(REPO_ROOT, {
        file: RUNTIME_ARTIFACT_DOCKERFILE,
        platform: Platform.LINUX_ARM64,
        exclude: [...RUNTIME_ARTIFACT_EXCLUDES],
      }),
      executionRole: runtimeRole,
      networkConfiguration: bedrockagentcore.RuntimeNetworkConfiguration.usingPublicNetwork(),
      protocolConfiguration: bedrockagentcore.ProtocolType.HTTP,
      authorizerConfiguration: bedrockagentcore.RuntimeAuthorizerConfiguration.usingJWT(
        discoveryUrl,
        [props.webClientClientId],
      ),
      lifecycleConfiguration: {
        idleRuntimeSessionTimeout: Duration.seconds(RUNTIME_IDLE_SESSION_TIMEOUT_SECONDS),
        maxLifetime: Duration.seconds(RUNTIME_MAX_LIFETIME_SECONDS),
      },
      requestHeaderConfiguration: {
        allowlistedHeaders: [...RUNTIME_ALLOWLISTED_HEADERS],
      },
      environmentVariables: {
        GALAXY_ENVIRONMENT: 'dev',
        GALAXY_AGENT_NAME: 'sample-agent',
        GALAXY_MODEL_REGISTRY_API_URL: props.modelRegistryApiEndpoint,
        GALAXY_GATEWAY_URL: this.gatewayUrl,
        GALAXY_AUTH_ISSUER: issuer,
        GALAXY_AUTH_JWKS_URL: jwksUrl,
        GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_CLIENT_ID: props.agentRuntimeClientId,
        GALAXY_M2M_SECRET_NAME: M2M_CLIENT_SECRET_NAME,
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUDIT_TABLE_NAME: AUDIT_TABLE_NAME,
        GALAXY_AGENT_TOOL_ALLOWLIST: RUNTIME_TOOL_ALLOWLIST,
        GALAXY_TRACING_ENABLED: 'true',
        GALAXY_TRACING_SECRET_ID: 'galaxy/langfuse',
        GALAXY_TRACING_ENV: 'dev',
        GALAXY_TRACING_SAMPLE_RATE: '1.0',
        POWERTOOLS_SERVICE_NAME: 'sample-agent',
        POWERTOOLS_METRICS_NAMESPACE: 'Galaxy',
      },
    });

    // ----------------------------------------------------------- outputs
    new CfnOutput(this, 'GatewayUrl', {
      value: gateway.attrGatewayUrl,
      description: 'AgentCore Gateway MCP endpoint URL (GALAXY_GATEWAY_URL)',
    });
    new CfnOutput(this, 'GatewayId', {
      value: gateway.attrGatewayIdentifier,
      description: 'AgentCore Gateway identifier',
    });
    new CfnOutput(this, 'AgentRuntimeArn', {
      value: runtime.agentRuntimeArn,
      description: 'Sample-agent AgentCore Runtime ARN',
    });
    new CfnOutput(this, 'AgentRuntimeId', {
      value: runtime.agentRuntimeId,
      description: 'Sample-agent AgentCore Runtime identifier',
    });
    new CfnOutput(this, 'AuditTableName', {
      value: auditTable.tableName,
      description: `Append-only tool audit table (${AUDIT_TABLE_NAME}; TTL ${auditRetentionDays} days)`,
    });

    // ------------------------------------------- cdk-nag acknowledgments
    // Written reasons only — no blanket suppression. Task 6.2 adds the runtime
    // role's `AwsSolutions-IAM5` acknowledgment; the four acknowledged items of
    // this change are L1, IAM4, IAM5 and DDB3 (design › Security and IAM).
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278, which Galaxy does not target.';
    Validations.of(guardFunction).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
    if (guardFunction.role) {
      Validations.of(guardFunction.role).acknowledge({
        id: 'AwsSolutions-IAM4',
        reason:
          'The gateway-guard Lambda uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
          '(CloudWatch Logs write only), the minimal Lambda role. It holds no other policy and ' +
          'no secrets, Verified Permissions, DynamoDB, S3 or Events permission (design › ' +
          'Security and IAM › Interceptor role).',
      });
    }
    Validations.of(auditTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        `Point-in-time recovery is off in the dev showcase (cost). ${AUDIT_TABLE_NAME} is an ` +
        `on-demand, append-only table with a ${auditRetentionDays}-day TTL on ${AUDIT_TTL_ATTRIBUTE} ` +
        '(design › Data model; add-agent-runtime-and-mcp-gateway).',
    });
    Validations.of(runtimeRole).acknowledge({
      id: 'AwsSolutions-IAM5',
      reason:
        'The AgentCore runtime base permissions require account-scope logs:DescribeLogGroups, ' +
        'the X-Ray actions and cloudwatch:PutMetricData on *, ecr:GetAuthorizationToken on * and ' +
        'the /aws/bedrock-agentcore/runtimes/* log-group prefix (added by the L2 Runtime construct ' +
        'and the image asset bind). The Secrets Manager grant uses the Secrets Manager ' +
        'random-suffix trailing wildcard confined to the three named scopes ' +
        'galaxy-model-*, galaxy/dev/agent-runtime/m2m-client-secret* and galaxy/langfuse* ' +
        '(design › Security and IAM › Runtime execution role).',
    });
  }
}
