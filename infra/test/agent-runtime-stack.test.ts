import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { execFileSync } from 'node:child_process';
import * as cdk from 'aws-cdk-lib';
import * as ecrAssets from 'aws-cdk-lib/aws-ecr-assets';
import { Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { RegionConfinementCheck, RequiredTagsCheck } from '../lib/aspects';
import { AgentRuntimeStack, type AgentRuntimeStackProps } from '../lib/agent-runtime-stack';
import {
  DEFAULT_TARGET_ALLOWLISTS,
  type AllowlistEntry,
  type TargetAllowlist,
} from '../lib/agent-runtime/allowlists';
import {
  INLINE_PAYLOAD_LIMIT_BYTES,
  MAX_TOOL_DESCRIPTION_CHARS,
  buildTargetSpec,
  buildTargetSpecs,
  composeToolDescription,
  parseContractYaml,
  resolveOperations,
  type GeneratedTargetSpec,
  type GeneratedTool,
  type JsonObject,
  type OpenApiDocument,
  type TargetSpecInput,
} from '../lib/agent-runtime/gateway-spec';
import { main as generateTargetSpecs } from '../lib/agent-runtime/generate-target-specs';

/**
 * Target-spec generator unit tests (add-agent-runtime-and-mcp-gateway task 1.3;
 * design › Generated target OpenAPI rules; threat-model T-4/T-8/T-13/I-5,
 * advisories A-5, VI-4).
 *
 * The generator modules live at `infra/lib/agent-runtime/{allowlists,gateway-spec,
 * generate-target-specs}.ts`; the gateway targets are generated at synthesis
 * from the consumed contracts and the typed allowlists so no component or
 * agent carries a hand-written tool schema. Task 6.1 extends this file with
 * the AgentRuntimeStack assertions — keep the generator tests in their own
 * describe blocks.
 *
 * TDD note: this file was first run against a stub of `gateway-spec.ts` (the
 * three generator modules temporarily moved aside in the working tree, never
 * committed), observed red, then run green against the implementation.
 */

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const SERVERS_URL = 'https://api.galaxy.test';
const PRODUCT_CATALOG_CONTRACT = 'contracts/openapi/product-catalog.yaml';
const NOTIFICATIONS_CONTRACT = 'contracts/openapi/notifications.yaml';
const PM_MANIFEST = 'services/project-management/mcp/tool-manifest.json';

let cachedProductCatalog: OpenApiDocument | undefined;
let cachedNotifications: OpenApiDocument | undefined;

function readContract(contractPath: string): OpenApiDocument {
  const text = fs.readFileSync(path.join(REPO_ROOT, contractPath), 'utf8');
  return parseContractYaml(text, contractPath);
}

function productCatalogContract(): OpenApiDocument {
  if (cachedProductCatalog === undefined) cachedProductCatalog = readContract(PRODUCT_CATALOG_CONTRACT);
  return cachedProductCatalog;
}

function notificationsContract(): OpenApiDocument {
  if (cachedNotifications === undefined) cachedNotifications = readContract(NOTIFICATIONS_CONTRACT);
  return cachedNotifications;
}

function contractFixture(
  paths: JsonObject,
  schemas: JsonObject = {},
  parameters: JsonObject = {},
): OpenApiDocument {
  return {
    openapi: '3.1.0',
    info: { title: 'Fixture', version: '1' },
    paths,
    components: { schemas, parameters },
  } as OpenApiDocument;
}

function allowlistFor(
  contractPath: string,
  operations: readonly AllowlistEntry[],
  targetName = 'fixture',
): TargetAllowlist {
  return { targetName, component: 'fixture', contractPath, operations };
}

function defaultSpecs(serversUrl = SERVERS_URL): GeneratedTargetSpec[] {
  return buildTargetSpecs([
    { allowlist: DEFAULT_TARGET_ALLOWLISTS[0], contract: productCatalogContract(), serversUrl },
    { allowlist: DEFAULT_TARGET_ALLOWLISTS[1], contract: notificationsContract(), serversUrl },
  ]);
}

function specByTarget(specs: readonly GeneratedTargetSpec[], targetName: string): GeneratedTargetSpec {
  const spec = specs.find((candidate) => candidate.targetName === targetName);
  if (spec === undefined) throw new Error(`expected a generated ${targetName} target`);
  return spec;
}

function toolBySpec(spec: GeneratedTargetSpec, toolName: string): GeneratedTool {
  const tool = spec.tools.find((candidate) => candidate.toolName === toolName);
  if (tool === undefined) throw new Error(`expected tool ${toolName} in ${spec.targetName}`);
  return tool;
}

function pathsOf(spec: GeneratedTargetSpec): Record<string, Record<string, JsonObject>> {
  return spec.document.paths as Record<string, Record<string, JsonObject>>;
}

function contractPathsOf(contract: OpenApiDocument): Record<string, Record<string, JsonObject>> {
  return contract.paths as Record<string, Record<string, JsonObject>>;
}

function asObject(value: unknown): JsonObject {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new Error('expected an object');
  }
  return value as JsonObject;
}

function thrownMessage(fn: () => unknown): string {
  try {
    fn();
  } catch (error) {
    return (error as Error).message;
  }
  throw new Error('expected the call to throw');
}

function withTempDir(fn: (tmpDir: string) => void): void {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-agent-runtime-targets-'));
  try {
    fn(tmpDir);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

interface CliToolSummary {
  toolName: string;
  operationId: string;
  sourceOperationId: string;
  method: string;
  path: string;
  description: string;
  inputSchema: JsonObject;
  sideEffecting?: boolean;
  requiresUserConfirmation?: boolean;
}

interface CliTargetSummary {
  targetName: string;
  component: string;
  contractPath: string;
  outFile: string | null;
  inlinePayload: string;
  inlinePayloadBytes: number;
  inlinePayloadLimitBytes: number;
  document: JsonObject;
  tools: CliToolSummary[];
}

interface CliSummary {
  targets: CliTargetSummary[];
}

function runCli(argv: readonly string[]): { code: number; stdout: string; stderr: string } {
  const stdoutChunks: string[] = [];
  const stderrChunks: string[] = [];
  const capture = (chunks: string[]): ((chunk: string | Uint8Array) => boolean) => (chunk) => {
    chunks.push(String(chunk));
    return true;
  };
  const stdoutSpy = jest.spyOn(process.stdout, 'write').mockImplementation(capture(stdoutChunks));
  const stderrSpy = jest.spyOn(process.stderr, 'write').mockImplementation(capture(stderrChunks));
  try {
    const code = generateTargetSpecs(argv);
    return { code, stdout: stdoutChunks.join(''), stderr: stderrChunks.join('') };
  } finally {
    stdoutSpy.mockRestore();
    stderrSpy.mockRestore();
  }
}

describe('gateway target spec — allowlist resolution', () => {
  test('resolves entries by operationId against the product-catalog contract', () => {
    const spec = buildTargetSpec({
      allowlist: DEFAULT_TARGET_ALLOWLISTS[0],
      contract: productCatalogContract(),
      serversUrl: SERVERS_URL,
    });
    expect(
      spec.tools.map((tool) => [tool.toolName, tool.method, tool.path]),
    ).toEqual([
      ['listProductSpecification', 'GET', '/productSpecification'],
      ['getProductSpecification', 'GET', '/productSpecification/{id}'],
      ['updateProductSpecification', 'PATCH', '/productSpecification/{id}'],
    ]);
    expect(spec.tools.every((tool) => tool.operationId === tool.toolName)).toBe(true);
    expect(spec.tools.map((tool) => tool.sourceOperationId)).toEqual([
      'listProductSpecification',
      'getProductSpecification',
      'updateProductSpecification',
    ]);
    expect(
      resolveOperations(productCatalogContract(), DEFAULT_TARGET_ALLOWLISTS[0]).map(
        (entry) => entry.operationId,
      ),
    ).toEqual([
      'listProductSpecification',
      'getProductSpecification',
      'updateProductSpecification',
    ]);
  });

  test('resolves a method+path entry using the exact contract path template with a toolName override', () => {
    const spec = buildTargetSpec({
      allowlist: DEFAULT_TARGET_ALLOWLISTS[1],
      contract: notificationsContract(),
      serversUrl: SERVERS_URL,
    });
    expect(spec.tools).toHaveLength(1);
    const tool = spec.tools[0];
    expect(tool.toolName).toBe('list_my_notifications');
    expect(tool.operationId).toBe('list_my_notifications');
    expect(tool.sourceOperationId).toBe('listNotification');
    expect(tool.method).toBe('GET');
    expect(tool.path).toBe('/notification');
    const paths = pathsOf(spec);
    expect(Object.keys(paths)).toEqual(['/notification']);
    expect(paths['/notification'].get.operationId).toBe('list_my_notifications');
    expect(paths['/notification'].get.summary).toBe("List the calling user's notifications");
  });

  test('requires the contract path template exactly and rejects a wrong method', () => {
    const badPathEntry: AllowlistEntry = { method: 'GET', path: '/notification/' };
    const badPathMessage = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor(NOTIFICATIONS_CONTRACT, [badPathEntry]),
        contract: notificationsContract(),
        serversUrl: SERVERS_URL,
      }),
    );
    expect(badPathMessage).toContain(JSON.stringify(badPathEntry));
    expect(badPathMessage).toContain(NOTIFICATIONS_CONTRACT);
    expect(badPathMessage).toContain('path "/notification/" not found in contract');

    const badMethodEntry: AllowlistEntry = { method: 'DELETE', path: '/notification' };
    const badMethodMessage = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor(NOTIFICATIONS_CONTRACT, [badMethodEntry]),
        contract: notificationsContract(),
        serversUrl: SERVERS_URL,
      }),
    );
    expect(badMethodMessage).toContain(JSON.stringify(badMethodEntry));
    expect(badMethodMessage).toContain(NOTIFICATIONS_CONTRACT);
    expect(badMethodMessage).toContain('method DELETE not found for path "/notification"');
  });

  test('never exposes header parameters as tool inputs and requires path parameters', () => {
    const specs = defaultSpecs();
    const catalog = specByTarget(specs, 'product-catalog');
    const notifications = specByTarget(specs, 'notifications');

    const listTool = toolBySpec(catalog, 'listProductSpecification');
    const listSchema = asObject(listTool.inputSchema);
    expect(Object.keys(asObject(listSchema.properties)).sort()).toEqual([
      'archetype',
      'environment',
      'fields',
      'lifecycleStatus',
      'limit',
      'name',
      'offset',
    ]);
    expect(JSON.stringify(listTool.inputSchema)).not.toContain('X-Correlation-Id');
    expect(listSchema).not.toHaveProperty('required');

    const getTool = toolBySpec(catalog, 'getProductSpecification');
    const getSchema = asObject(getTool.inputSchema);
    expect(Object.keys(asObject(getSchema.properties)).sort()).toEqual(['fields', 'id']);
    expect(getSchema.required).toEqual(['id']);
    expect(JSON.stringify(getTool.inputSchema)).not.toContain('X-Correlation-Id');

    const updateTool = toolBySpec(catalog, 'updateProductSpecification');
    expect(asObject(updateTool.inputSchema).required).toEqual(['id']);
    expect(JSON.stringify(updateTool.inputSchema)).not.toContain('X-Correlation-Id');
    expect(JSON.stringify(updateTool.inputSchema)).not.toContain('Idempotency-Key');

    const listParams = pathsOf(catalog)['/productSpecification'].get.parameters as JsonObject[];
    expect(listParams.map((parameter) => parameter.name)).toEqual([
      'archetype',
      'environment',
      'fields',
      'lifecycleStatus',
      'limit',
      'name',
      'offset',
    ]);
    expect(listParams.every((parameter) => parameter.in === 'query')).toBe(true);
    const getParams = pathsOf(catalog)['/productSpecification/{id}'].get.parameters as JsonObject[];
    expect(getParams.map((parameter) => [parameter.name, parameter.in, parameter.required])).toEqual([
      ['fields', 'query', undefined],
      ['id', 'path', true],
    ]);

    const notificationSchema = asObject(notifications.tools[0].inputSchema);
    expect(Object.keys(asObject(notificationSchema.properties)).sort()).toEqual([
      'category',
      'limit',
      'offset',
      'orderId',
      'unread',
    ]);
    expect(JSON.stringify(notifications.document)).not.toContain('X-Correlation-Id');
    expect(JSON.stringify(notifications.document)).not.toContain('"fields"');
  });

  test('applies the entry parameters subset and refuses a header or unknown parameter name', () => {
    const subsetSpec = buildTargetSpec({
      allowlist: allowlistFor(NOTIFICATIONS_CONTRACT, [
        {
          method: 'GET',
          path: '/notification',
          toolName: 'list_my_notifications',
          parameters: ['unread'],
        },
      ]),
      contract: notificationsContract(),
      serversUrl: SERVERS_URL,
    });
    expect(Object.keys(asObject(asObject(subsetSpec.tools[0].inputSchema).properties))).toEqual([
      'unread',
    ]);
    expect(
      (pathsOf(subsetSpec)['/notification'].get.parameters as JsonObject[]).map(
        (parameter) => parameter.name,
      ),
    ).toEqual(['unread']);

    const headerEntry: AllowlistEntry = {
      method: 'GET',
      path: '/notification',
      parameters: ['X-Correlation-Id'],
    };
    const headerMessage = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor(NOTIFICATIONS_CONTRACT, [headerEntry]),
        contract: notificationsContract(),
        serversUrl: SERVERS_URL,
      }),
    );
    expect(headerMessage).toContain(JSON.stringify(headerEntry));
    expect(headerMessage).toContain(NOTIFICATIONS_CONTRACT);
    expect(headerMessage).toContain('parameter "X-Correlation-Id" is not a path or query parameter');

    const unknownEntry: AllowlistEntry = {
      method: 'GET',
      path: '/notification',
      parameters: ['notAparameter'],
    };
    const unknownMessage = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor(NOTIFICATIONS_CONTRACT, [unknownEntry]),
        contract: notificationsContract(),
        serversUrl: SERVERS_URL,
      }),
    );
    expect(unknownMessage).toContain(JSON.stringify(unknownEntry));
    expect(unknownMessage).toContain(NOTIFICATIONS_CONTRACT);
    expect(unknownMessage).toContain('parameter "notAparameter" is not a path or query parameter');
  });

  test('an allowlisted operation missing from the contract throws naming the entry, contractPath and reason', () => {
    const entry: AllowlistEntry = { operationId: 'noSuchOperation' };
    const message = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor(PRODUCT_CATALOG_CONTRACT, [entry]),
        contract: productCatalogContract(),
        serversUrl: SERVERS_URL,
      }),
    );
    expect(message).toContain(JSON.stringify(entry));
    expect(message).toContain(PRODUCT_CATALOG_CONTRACT);
    expect(message).toContain('operationId "noSuchOperation" is not present in the contract');
  });

  test('an operationId matching more than one operation throws naming the entry, contractPath and reason', () => {
    const contract = contractFixture({
      '/a': {
        get: { operationId: 'sameId', summary: 'a', description: 'a', responses: {} },
      },
      '/b': {
        get: { operationId: 'sameId', summary: 'b', description: 'b', responses: {} },
      },
    });
    const entry: AllowlistEntry = { operationId: 'sameId' };
    const message = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor('contracts/openapi/duplicate.yaml', [entry]),
        contract,
        serversUrl: SERVERS_URL,
      }),
    );
    expect(message).toContain(JSON.stringify(entry));
    expect(message).toContain('contracts/openapi/duplicate.yaml');
    expect(message).toContain('matched 2 operations');
  });

  test('an entry with both operationId and method+path throws naming the entry and reason', () => {
    const entry: AllowlistEntry = {
      operationId: 'listProductSpecification',
      method: 'GET',
      path: '/productSpecification',
    };
    const message = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor(PRODUCT_CATALOG_CONTRACT, [entry]),
        contract: productCatalogContract(),
        serversUrl: SERVERS_URL,
      }),
    );
    expect(message).toContain(JSON.stringify(entry));
    expect(message).toContain(PRODUCT_CATALOG_CONTRACT);
    expect(message).toContain('exactly one of operationId or (method + path) is required');
  });
});

describe('gateway target spec — tool description composition', () => {
  test('composes summary + blank line + description, collapsing whitespace runs and keeping paragraph breaks', () => {
    expect(
      composeToolDescription(
        'List   the  specs\n\tnow',
        'First line\nsecond   line.\n\n\nSecond   paragraph.\n',
      ),
    ).toBe('List the specs now\n\nFirst line second line.\n\nSecond paragraph.');
    expect(composeToolDescription('Only summary', undefined)).toBe('Only summary');
    expect(composeToolDescription('Summary', 'Description', '  Custom   override\n\ntext  ')).toBe(
      'Custom override\n\ntext',
    );
  });

  test('truncates deterministically at the last sentence boundary <= 4,000 characters with a trailing ellipsis', () => {
    const description = 'Alpha sentence. '.repeat(300);
    expect(description.length).toBeGreaterThan(MAX_TOOL_DESCRIPTION_CHARS);
    const truncated = composeToolDescription('', description);
    // 250 sentences end at character 3,999 of the 4,000-character budget (the
    // sentence boundary at index 3,998 is followed by the space at 3,999), so
    // the cut keeps all 250 sentences and appends the ellipsis.
    const expected = `${'Alpha sentence. '.repeat(250).trimEnd()}…`;
    expect(expected.length).toBe(MAX_TOOL_DESCRIPTION_CHARS);
    expect(truncated).toBe(expected);
    expect(truncated.length).toBeLessThanOrEqual(MAX_TOOL_DESCRIPTION_CHARS);
    expect(truncated.endsWith('…')).toBe(true);
  });

  test('leaves a description at or below 4,000 characters untruncated', () => {
    const summary = 'Short summary';
    const description = 'First sentence. Second sentence.';
    expect(composeToolDescription(summary, description)).toBe(
      'Short summary\n\nFirst sentence. Second sentence.',
    );
    expect(composeToolDescription(summary, description).length).toBeLessThanOrEqual(
      MAX_TOOL_DESCRIPTION_CHARS,
    );
  });

  test('derives real tool descriptions from the contract summary and description', () => {
    const specs = defaultSpecs();
    const catalog = specByTarget(specs, 'product-catalog');
    const notifications = specByTarget(specs, 'notifications');

    const updateOperation = contractPathsOf(productCatalogContract())['/productSpecification/{id}'].patch;
    const updateTool = toolBySpec(catalog, 'updateProductSpecification');
    expect(updateTool.description.startsWith(`${String(updateOperation.summary)}\n\n`)).toBe(true);
    expect(updateTool.description).toContain('application/merge-patch+json');
    expect(updateTool.description).not.toMatch(/ {2,}/);
    expect(updateTool.description.length).toBeLessThanOrEqual(MAX_TOOL_DESCRIPTION_CHARS);

    const notificationTool = notifications.tools[0];
    expect(
      notificationTool.description.startsWith(
        "List the calling user's notifications\n\nReturns a page of the **authenticated caller's own** notifications, newest first.",
      ),
    ).toBe(true);
    expect(notificationTool.description).not.toMatch(/ {2,}/);
  });

  test('uses the allowlist entry description override when provided', () => {
    const contract = contractFixture({
      '/a': {
        get: { operationId: 'getA', summary: 'Contract summary', description: 'Contract description.', responses: {} },
      },
    });
    const spec = buildTargetSpec({
      allowlist: allowlistFor('contracts/openapi/fixture.yaml', [
        { operationId: 'getA', description: 'Custom   tool   description.\n\nSecond paragraph.' },
      ]),
      contract,
      serversUrl: SERVERS_URL,
    });
    expect(spec.tools[0].description).toBe('Custom tool description.\n\nSecond paragraph.');
    expect(pathsOf(spec)['/a'].get.description).toBe('Custom tool description.\n\nSecond paragraph.');
  });
});

describe('gateway target spec — $ref inlining and composition flattening', () => {
  test('inlines nested $ref chains cycle-safely and reuses a repeated ref deterministically', () => {
    const contract = contractFixture(
      {
        '/items/{id}': {
          parameters: [{ $ref: '#/components/parameters/ItemId' }],
          get: {
            operationId: 'getItem',
            summary: 'Get item',
            description: 'Returns one item.',
            parameters: [{ $ref: '#/components/parameters/Verbose' }],
            requestBody: {
              required: true,
              content: { 'application/json': { schema: { $ref: '#/components/schemas/ItemUpdate' } } },
            },
            responses: {},
          },
        },
      },
      {
        Timestamp: { type: 'string', format: 'date-time', description: 'When it changed.' },
        ItemUpdate: {
          type: 'object',
          additionalProperties: false,
          required: ['name'],
          properties: {
            name: { type: 'string', minLength: 1, description: 'Name.' },
            updatedAt: { $ref: '#/components/schemas/Timestamp' },
            expiresAt: { $ref: '#/components/schemas/Timestamp' },
          },
        },
      },
      {
        ItemId: {
          name: 'id',
          in: 'path',
          required: true,
          description: 'Item id.',
          schema: { type: 'string', minLength: 1 },
        },
        Verbose: {
          name: 'verbose',
          in: 'query',
          required: false,
          description: 'Verbose flag.',
          schema: { type: 'boolean' },
        },
      },
    );
    const spec = buildTargetSpec({
      allowlist: allowlistFor('contracts/openapi/fixture.yaml', [{ operationId: 'getItem' }]),
      contract,
      serversUrl: SERVERS_URL,
    });
    expect(JSON.stringify(spec.document)).not.toContain('$ref');
    const schema = asObject(spec.tools[0].inputSchema);
    const properties = asObject(schema.properties);
    expect(Object.keys(properties).sort()).toEqual([
      'expiresAt',
      'id',
      'name',
      'updatedAt',
      'verbose',
    ]);
    expect(properties.updatedAt).toEqual(properties.expiresAt);
    expect(properties.updatedAt).toEqual({
      type: 'string',
      description: 'When it changed. (format: date-time)',
    });
    expect(properties.name).toEqual({ type: 'string', description: 'Name.', minLength: 1 });
    expect(schema.required).toEqual(['id', 'name']);
    expect(schema.additionalProperties).toBe(false);

    const requestBody = asObject(pathsOf(spec)['/items/{id}'].get.requestBody);
    const content = asObject(requestBody.content);
    expect(Object.keys(content)).toEqual(['application/json']);
    const bodySchema = asObject(asObject(content['application/json']).schema);
    expect(JSON.stringify(bodySchema)).not.toContain('$ref');
    expect(bodySchema).not.toHaveProperty('format');
    expect(asObject(bodySchema.properties).updatedAt).toEqual({
      type: 'string',
      description: 'When it changed. (format: date-time)',
    });
  });

  test('throws on a genuine $ref cycle', () => {
    const contract = contractFixture(
      {
        '/x': {
          post: {
            operationId: 'postX',
            summary: 'x',
            description: 'x',
            requestBody: {
              content: { 'application/json': { schema: { $ref: '#/components/schemas/A' } } },
            },
            responses: {},
          },
        },
      },
      {
        A: { type: 'object', properties: { b: { $ref: '#/components/schemas/B' } } },
        B: { type: 'object', properties: { a: { $ref: '#/components/schemas/A' } } },
      },
    );
    const message = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor('contracts/openapi/cycle.yaml', [{ operationId: 'postX' }]),
        contract,
        serversUrl: SERVERS_URL,
      }),
    );
    expect(message).toContain('Circular $ref "#/components/schemas/A"');
    expect(message).toContain('contracts/openapi/cycle.yaml');
  });

  test('flattens allOf as the union of properties and required, preserves a closed schema and throws on conflicting property types', () => {
    const contract = contractFixture({
      '/x': {
        post: {
          operationId: 'postX',
          summary: 'x',
          description: 'x',
          requestBody: {
            required: true,
            content: {
              'application/json': {
                schema: {
                  type: 'object',
                  description: 'Merged payload.',
                  allOf: [
                    {
                      type: 'object',
                      required: ['alpha'],
                      additionalProperties: false,
                      properties: {
                        alpha: { type: 'string', description: 'Alpha.' },
                        shared: { type: 'string', minLength: 1 },
                      },
                    },
                    {
                      type: 'object',
                      required: ['beta'],
                      properties: {
                        beta: { type: 'integer', minimum: 0 },
                        shared: { type: 'string', maxLength: 10 },
                      },
                    },
                  ],
                },
              },
            },
          },
          responses: {},
        },
      },
    });
    const spec = buildTargetSpec({
      allowlist: allowlistFor('contracts/openapi/allof.yaml', [{ operationId: 'postX' }]),
      contract,
      serversUrl: SERVERS_URL,
    });
    const schema = asObject(spec.tools[0].inputSchema);
    const properties = asObject(schema.properties);
    expect(Object.keys(properties).sort()).toEqual(['alpha', 'beta', 'shared']);
    expect(schema.required).toEqual(['alpha', 'beta']);
    expect(schema.additionalProperties).toBe(false);
    expect(properties.shared).toEqual({ type: 'string', minLength: 1, maxLength: 10 });

    const requestBody = asObject(pathsOf(spec)['/x'].post.requestBody);
    const bodySchema = asObject(
      asObject(asObject(requestBody.content)['application/json']).schema,
    );
    expect(Object.keys(bodySchema)).toEqual([
      'type',
      'description',
      'properties',
      'required',
      'additionalProperties',
    ]);
    expect(bodySchema.description).toBe('Merged payload.');
    expect(bodySchema.required).toEqual(['alpha', 'beta']);
    expect(bodySchema.additionalProperties).toBe(false);

    const conflictContract = contractFixture({
      '/x': {
        post: {
          operationId: 'postX',
          summary: 'x',
          description: 'x',
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  allOf: [
                    { type: 'object', properties: { shared: { type: 'string' } } },
                    { type: 'object', properties: { shared: { type: 'integer' } } },
                  ],
                },
              },
            },
          },
          responses: {},
        },
      },
    });
    const conflictMessage = thrownMessage(() =>
      buildTargetSpec({
        allowlist: allowlistFor('contracts/openapi/conflict.yaml', [{ operationId: 'postX' }]),
        contract: conflictContract,
        serversUrl: SERVERS_URL,
      }),
    );
    expect(conflictMessage).toContain('Conflicting property types for "shared" in allOf');
    expect(conflictMessage).toContain('contracts/openapi/conflict.yaml');
  });

  test('flattens oneOf as the union of properties with the intersection of required, alternatives in the description and closed additionalProperties', () => {
    const contract = contractFixture({
      '/choice': {
        post: {
          operationId: 'postChoice',
          summary: 'x',
          description: 'x',
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  description: 'A choice payload.',
                  oneOf: [
                    {
                      type: 'object',
                      description: 'First alternative.',
                      required: ['a', 'b'],
                      additionalProperties: false,
                      properties: { a: { type: 'string' }, b: { type: 'string' } },
                    },
                    {
                      type: 'object',
                      description: 'Second alternative.',
                      required: ['b'],
                      additionalProperties: false,
                      properties: { b: { type: 'string' }, c: { type: 'integer' } },
                    },
                  ],
                },
              },
            },
          },
          responses: {},
        },
      },
    });
    const spec = buildTargetSpec({
      allowlist: allowlistFor('contracts/openapi/choice.yaml', [{ operationId: 'postChoice' }]),
      contract,
      serversUrl: SERVERS_URL,
    });
    const schema = asObject(spec.tools[0].inputSchema);
    expect(Object.keys(asObject(schema.properties)).sort()).toEqual(['a', 'b', 'c']);
    expect(schema.required).toEqual(['b']);
    expect(schema.additionalProperties).toBe(false);

    const requestBody = asObject(pathsOf(spec)['/choice'].post.requestBody);
    const bodySchema = asObject(
      asObject(asObject(requestBody.content)['application/json']).schema,
    );
    expect(bodySchema.description).toBe(
      'A choice payload.\n\none of: First alternative.; Second alternative.',
    );
    expect(bodySchema.additionalProperties).toBe(false);
    expect(bodySchema.required).toEqual(['b']);
  });

  test('flattens anyOf with base properties, intersecting required and keeping additionalProperties only when every branch sets it', () => {
    const contract = contractFixture({
      '/link': {
        post: {
          operationId: 'postLink',
          summary: 'x',
          description: 'x',
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  type: 'object',
                  anyOf: [{ required: ['id'] }, { required: ['href'] }],
                  properties: { id: { type: 'string', minLength: 1 }, href: { type: 'string', minLength: 1 } },
                },
              },
            },
          },
          responses: {},
        },
      },
    });
    const spec = buildTargetSpec({
      allowlist: allowlistFor('contracts/openapi/anyof.yaml', [{ operationId: 'postLink' }]),
      contract,
      serversUrl: SERVERS_URL,
    });
    const schema = asObject(spec.tools[0].inputSchema);
    expect(Object.keys(asObject(schema.properties)).sort()).toEqual(['href', 'id']);
    expect(schema.required).toBeUndefined();
    expect(schema.additionalProperties).toBeUndefined();
    const requestBody = asObject(pathsOf(spec)['/link'].post.requestBody);
    const bodySchema = asObject(
      asObject(asObject(requestBody.content)['application/json']).schema,
    );
    expect(bodySchema.description).toBe('one of: required: id; required: href');

    const partialClosedContract = contractFixture({
      '/partial': {
        post: {
          operationId: 'postPartial',
          summary: 'x',
          description: 'x',
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  oneOf: [
                    { type: 'object', properties: { a: { type: 'string' } }, additionalProperties: false },
                    { type: 'object', properties: { b: { type: 'string' } } },
                  ],
                },
              },
            },
          },
          responses: {},
        },
      },
    });
    const partialSchema = asObject(
      buildTargetSpec({
        allowlist: allowlistFor('contracts/openapi/partial.yaml', [{ operationId: 'postPartial' }]),
        contract: partialClosedContract,
        serversUrl: SERVERS_URL,
      }).tools[0].inputSchema,
    );
    expect(partialSchema.additionalProperties).toBeUndefined();

    const baseClosedContract = contractFixture({
      '/closed': {
        post: {
          operationId: 'postClosed',
          summary: 'x',
          description: 'x',
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  type: 'object',
                  additionalProperties: false,
                  oneOf: [
                    { properties: { a: { type: 'string' } } },
                    { properties: { b: { type: 'string' } } },
                  ],
                },
              },
            },
          },
          responses: {},
        },
      },
    });
    const baseClosedSchema = asObject(
      buildTargetSpec({
        allowlist: allowlistFor('contracts/openapi/closed.yaml', [{ operationId: 'postClosed' }]),
        contract: baseClosedContract,
        serversUrl: SERVERS_URL,
      }).tools[0].inputSchema,
    );
    expect(baseClosedSchema.additionalProperties).toBe(false);
  });
});

describe('gateway target spec — emitted documents (real contracts)', () => {
  test('emits the OpenAPI envelope, servers url and path/method/operationId ordering', () => {
    const specs = defaultSpecs();
    const catalog = specByTarget(specs, 'product-catalog');
    const notifications = specByTarget(specs, 'notifications');

    expect(Object.keys(catalog.document)).toEqual(['openapi', 'info', 'servers', 'paths']);
    expect(catalog.document.openapi).toBe('3.1.0');
    expect(catalog.document.info).toEqual({
      title: 'Galaxy gateway target: product-catalog',
      version: '1',
    });
    expect(catalog.document.servers).toEqual([{ url: SERVERS_URL }]);
    expect(Object.keys(pathsOf(catalog))).toEqual([
      '/productSpecification',
      '/productSpecification/{id}',
    ]);
    expect(Object.keys(pathsOf(catalog)['/productSpecification/{id}'])).toEqual(['get', 'patch']);
    expect(pathsOf(catalog)['/productSpecification'].get.operationId).toBe(
      'listProductSpecification',
    );
    expect(pathsOf(catalog)['/productSpecification/{id}'].get.operationId).toBe(
      'getProductSpecification',
    );
    expect(pathsOf(catalog)['/productSpecification/{id}'].patch.operationId).toBe(
      'updateProductSpecification',
    );

    expect(Object.keys(notifications.document)).toEqual(['openapi', 'info', 'servers', 'paths']);
    expect(notifications.document.openapi).toBe('3.1.0');
    expect(notifications.document.info).toEqual({
      title: 'Galaxy gateway target: notifications',
      version: '1',
    });
    expect(notifications.document.servers).toEqual([{ url: SERVERS_URL }]);
    expect(Object.keys(pathsOf(notifications))).toEqual(['/notification']);
    expect(Object.keys(pathsOf(notifications)['/notification'])).toEqual(['get']);
    expect(pathsOf(notifications)['/notification'].get.operationId).toBe('list_my_notifications');
    expect(pathsOf(notifications)['/notification'].get.summary).toBe(
      "List the calling user's notifications",
    );
    expect(pathsOf(notifications)['/notification'].get.responses).toEqual({
      '200': { description: 'ok' },
    });
  });

  test('contains only allowlisted operations and no oneOf/anyOf/allOf/$ref', () => {
    const [catalog, notifications] = defaultSpecs();
    const serialized = JSON.stringify([catalog.document, notifications.document]);
    expect(serialized).not.toMatch(/"(oneOf|anyOf|allOf|\$ref)"/);
    for (const unlisted of [
      'deleteProductSpecification',
      'approvePromotionRequest',
      'listReferenceData',
      'markNotificationRead',
      'triggerDeadlineSweep',
      'listNotificationRule',
      'createNotificationRule',
      'retrieveNotificationUnreadCount',
      'resendNotificationDelivery',
    ]) {
      expect(serialized).not.toContain(unlisted);
    }
    const catalogOperations = Object.values(pathsOf(catalog))
      .flatMap((pathItem) => Object.values(pathItem).map((operation) => String(operation.operationId)))
      .sort();
    expect(catalogOperations).toEqual([
      'getProductSpecification',
      'listProductSpecification',
      'updateProductSpecification',
    ]);
    const notificationsOperations = Object.values(pathsOf(notifications))
      .flatMap((pathItem) => Object.values(pathItem).map((operation) => String(operation.operationId)))
      .sort();
    expect(notificationsOperations).toEqual(['list_my_notifications']);
  });

  test('emits the closed five-property notifications input schema and only query inputs', () => {
    const notifications = specByTarget(defaultSpecs(), 'notifications');
    const schema = asObject(notifications.tools[0].inputSchema);
    expect(Object.keys(schema)).toEqual(['type', 'properties', 'additionalProperties']);
    expect(schema.type).toBe('object');
    expect(Object.keys(asObject(schema.properties))).toEqual([
      'category',
      'limit',
      'offset',
      'orderId',
      'unread',
    ]);
    expect(schema.additionalProperties).toBe(false);
    expect(schema.required).toBeUndefined();

    const parameters = pathsOf(notifications)['/notification'].get.parameters as JsonObject[];
    expect(parameters.map((parameter) => parameter.name)).toEqual([
      'category',
      'limit',
      'offset',
      'orderId',
      'unread',
    ]);
    expect(parameters.every((parameter) => parameter.in === 'query')).toBe(true);
    expect(parameters.every((parameter) => parameter.required === undefined)).toBe(true);
    const unread = parameters.find((parameter) => parameter.name === 'unread');
    expect(unread).toBeDefined();
    expect(asObject(unread?.schema)).toEqual({ type: 'boolean' });
    expect(unread?.description).toBe('When `true`, return only unread notifications.');
    const category = parameters.find((parameter) => parameter.name === 'category');
    expect(asObject(category?.schema)).toEqual({
      type: 'string',
      enum: ['jeopardy', 'milestone-reached', 'po-sent', 'task-due', 'overdue', 'at-risk'],
    });
  });

  test('emits updateProductSpecification with a required path id and a flattened closed application/json body', () => {
    const catalog = specByTarget(defaultSpecs(), 'product-catalog');
    const updateTool = toolBySpec(catalog, 'updateProductSpecification');
    const schema = asObject(updateTool.inputSchema);
    expect(Object.keys(asObject(schema.properties)).sort()).toEqual([
      'archetype',
      'characteristics',
      'description',
      'id',
      'lifecycleStatus',
      'modifiers',
      'name',
      'serviceLinks',
      'validFrom',
      'validTo',
    ]);
    expect(schema.required).toEqual(['id']);
    expect(schema.additionalProperties).toBe(false);

    const modifiers = asObject(asObject(schema.properties).modifiers);
    expect(modifiers.type).toBe('array');
    const modifierItem = asObject(modifiers.items);
    expect(Object.keys(asObject(modifierItem.properties))).toEqual([
      'maximum',
      'minimum',
      'modifier',
      'value',
    ]);
    expect(modifierItem.required).toEqual(['modifier']);
    expect(modifierItem.additionalProperties).toBe(false);
    expect(String(modifierItem.description)).toContain('one of:');

    const patch = pathsOf(catalog)['/productSpecification/{id}'].patch;
    const requestBody = asObject(patch.requestBody);
    const content = asObject(requestBody.content);
    expect(Object.keys(content)).toEqual(['application/json']);
    const bodySchema = asObject(asObject(content['application/json']).schema);
    expect(Object.keys(bodySchema)).toEqual([
      'type',
      'description',
      'properties',
      'additionalProperties',
    ]);
    expect(bodySchema.additionalProperties).toBe(false);
    expect(Object.keys(asObject(bodySchema.properties))).toEqual([
      'archetype',
      'characteristics',
      'description',
      'lifecycleStatus',
      'modifiers',
      'name',
      'serviceLinks',
      'validFrom',
      'validTo',
    ]);
    const patchParameters = patch.parameters as JsonObject[];
    expect(patchParameters).toHaveLength(1);
    expect(patchParameters[0]).toMatchObject({ name: 'id', in: 'path', required: true });
  });

  test('produces deterministic output and inline payloads within the 32,768-byte limit', () => {
    const first = defaultSpecs();
    const second = defaultSpecs();
    expect(first.map((spec) => spec.inlinePayload)).toEqual(second.map((spec) => spec.inlinePayload));
    for (const spec of first) {
      expect(spec.inlinePayload).toBe(JSON.stringify(spec.document));
      expect(spec.inlinePayloadBytes).toBe(Buffer.byteLength(spec.inlinePayload, 'utf8'));
      expect(spec.inlinePayloadBytes).toBeGreaterThan(0);
      expect(spec.inlinePayloadBytes).toBeLessThanOrEqual(INLINE_PAYLOAD_LIMIT_BYTES);
      expect(spec.inlinePayloadBytes).toBeLessThanOrEqual(32768);
    }
  });
});

describe('gateway target spec — deterministic ordering', () => {
  test('sorts paths, methods, parameters, properties and required lists canonically', () => {
    const contract = contractFixture({
      '/z': {
        post: {
          operationId: 'postZ',
          summary: 'z',
          description: 'z',
          parameters: [
            { name: 'zeta', in: 'query', required: true, schema: { type: 'string' } },
            { name: 'alpha', in: 'query', schema: { type: 'string' } },
          ],
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  type: 'object',
                  required: ['b', 'a'],
                  properties: { b: { type: 'string' }, a: { type: 'string' } },
                },
              },
            },
          },
          responses: {},
        },
      },
      '/a': {
        get: { operationId: 'getA', summary: 'a', description: 'a', responses: {} },
        post: { operationId: 'postA', summary: 'a', description: 'a', responses: {} },
      },
    });
    const inputs: TargetSpecInput[] = [
      {
        allowlist: allowlistFor('contracts/openapi/order.yaml', [
          { operationId: 'postA' },
          { operationId: 'postZ' },
          { operationId: 'getA' },
        ]),
        contract,
        serversUrl: SERVERS_URL,
      },
    ];
    const spec = buildTargetSpecs(inputs)[0];
    const paths = pathsOf(spec);
    expect(Object.keys(paths)).toEqual(['/a', '/z']);
    expect(Object.keys(paths['/a'])).toEqual(['get', 'post']);
    expect(paths['/a'].get.operationId).toBe('getA');
    expect(paths['/a'].post.operationId).toBe('postA');
    const z = paths['/z'].post;
    expect((z.parameters as JsonObject[]).map((parameter) => parameter.name)).toEqual([
      'alpha',
      'zeta',
    ]);
    const bodySchema = asObject(
      asObject(asObject(asObject(z.requestBody).content)['application/json']).schema,
    );
    expect(Object.keys(asObject(bodySchema.properties))).toEqual(['a', 'b']);
    expect(bodySchema.required).toEqual(['a', 'b']);
    expect(Object.keys(spec.document)).toEqual(['openapi', 'info', 'servers', 'paths']);
    const postZ = toolBySpec(spec, 'postZ');
    expect(Object.keys(postZ.inputSchema)).toEqual(['type', 'properties', 'required']);
    expect(Object.keys(asObject(postZ.inputSchema.properties))).toEqual([
      'a',
      'alpha',
      'b',
      'zeta',
    ]);
    expect(postZ.inputSchema.required).toEqual(['a', 'b', 'zeta']);
    expect(spec.tools.map((tool) => tool.toolName)).toEqual(['postA', 'postZ', 'getA']);
    expect(buildTargetSpecs(inputs)[0].inlinePayload).toBe(spec.inlinePayload);
  });
});

describe('gateway target spec — duplicate tool names', () => {
  test('throws at synthesis when two targets expose the same tool name', () => {
    const contract = productCatalogContract();
    const inputs: TargetSpecInput[] = [
      { allowlist: DEFAULT_TARGET_ALLOWLISTS[0], contract, serversUrl: SERVERS_URL },
      {
        allowlist: { ...DEFAULT_TARGET_ALLOWLISTS[0], targetName: 'product-catalog-copy' },
        contract,
        serversUrl: SERVERS_URL,
      },
    ];
    const message = thrownMessage(() => buildTargetSpecs(inputs));
    expect(message).toContain('Duplicate tool name "listProductSpecification"');
    expect(message).toContain('product-catalog');
    expect(message).toContain('product-catalog-copy');
  });

  test('throws at synthesis when one target lists the same operation twice', () => {
    const message = thrownMessage(() =>
      buildTargetSpecs([
        {
          allowlist: allowlistFor(PRODUCT_CATALOG_CONTRACT, [
            { operationId: 'listProductSpecification' },
            { operationId: 'listProductSpecification' },
          ]),
          contract: productCatalogContract(),
          serversUrl: SERVERS_URL,
        },
      ]),
    );
    expect(message).toContain('Duplicate tool name "listProductSpecification"');
  });
});

describe('gateway target spec — generate-target-specs CLI', () => {
  const originalCwd = process.cwd();
  beforeAll(() => {
    process.chdir(REPO_ROOT);
  });
  afterAll(() => {
    process.chdir(originalCwd);
  });

  test('writes both documents and prints both inline payload sizes within 32,768 bytes', () => {
    withTempDir((tmpDir) => {
      const result = runCli(['--out', tmpDir]);
      expect(result.code).toBe(0);
      expect(result.stderr).toBe('');
      expect(fs.readdirSync(tmpDir).sort()).toEqual([
        'notifications.openapi.json',
        'product-catalog.openapi.json',
      ]);
      const sizes = [...result.stdout.matchAll(/inline payload (\d+) bytes/g)].map((match) =>
        Number(match[1]),
      );
      expect(sizes).toHaveLength(2);
      for (const size of sizes) {
        expect(size).toBeGreaterThan(0);
        expect(size).toBeLessThanOrEqual(INLINE_PAYLOAD_LIMIT_BYTES);
        expect(size).toBeLessThanOrEqual(32768);
      }

      const expected = buildTargetSpecs([
        {
          allowlist: DEFAULT_TARGET_ALLOWLISTS[0],
          contract: productCatalogContract(),
          serversUrl: 'https://product-catalog.api.galaxy.invalid',
        },
        {
          allowlist: DEFAULT_TARGET_ALLOWLISTS[1],
          contract: notificationsContract(),
          serversUrl: 'https://notifications.api.galaxy.invalid',
        },
      ]);
      expect(sizes).toEqual(expected.map((spec) => spec.inlinePayloadBytes));
      const writtenCatalog = JSON.parse(
        fs.readFileSync(path.join(tmpDir, 'product-catalog.openapi.json'), 'utf8'),
      ) as JsonObject;
      const writtenNotifications = JSON.parse(
        fs.readFileSync(path.join(tmpDir, 'notifications.openapi.json'), 'utf8'),
      ) as JsonObject;
      expect(writtenCatalog).toEqual(expected[0].document);
      expect(writtenNotifications).toEqual(expected[1].document);
    });
  });

  test('--servers-url sets servers[0].url on every emitted document', () => {
    const result = runCli(['--servers-url', 'https://gateway.example.test', '--json']);
    expect(result.code).toBe(0);
    expect(result.stderr).toBe('');
    const summary = JSON.parse(result.stdout) as CliSummary;
    expect(summary.targets.map((target) => target.targetName)).toEqual([
      'product-catalog',
      'notifications',
    ]);
    for (const target of summary.targets) {
      expect(target.document.servers).toEqual([{ url: 'https://gateway.example.test' }]);
    }
  });

  test('--manifest loads the 23 project-management tools and maps backingOperation, name and the descriptor view', () => {
    const result = runCli(['--manifest', PM_MANIFEST, '--json']);
    expect(result.code).toBe(0);
    expect(result.stderr).toBe('');
    const summary = JSON.parse(result.stdout) as CliSummary;
    expect(summary.targets).toHaveLength(1);
    const target = summary.targets[0];
    expect(target.targetName).toBe('project-management');
    expect(target.contractPath).toBe('contracts/openapi/project-management.yaml');
    expect(target.document.servers).toEqual([
      { url: 'https://project-management.api.galaxy.invalid' },
    ]);
    expect(target.tools).toHaveLength(23);

    const manifest = JSON.parse(
      fs.readFileSync(path.join(REPO_ROOT, PM_MANIFEST), 'utf8'),
    ) as {
      gatewayTarget: string;
      tools: Array<{
        name: string;
        backingOperation: string;
        inputSchema: JsonObject;
        sideEffecting: boolean;
        requiresUserConfirmation: boolean;
      }>;
    };
    expect(manifest.gatewayTarget).toBe('project-management');
    expect(manifest.tools).toHaveLength(23);
    expect(target.tools.map((tool) => tool.toolName)).toEqual(
      manifest.tools.map((tool) => tool.name),
    );
    expect(target.tools.map((tool) => tool.operationId)).toEqual(
      manifest.tools.map((tool) => tool.name),
    );
    expect(target.tools.map((tool) => tool.sourceOperationId)).toEqual(
      manifest.tools.map((tool) => tool.backingOperation),
    );
    target.tools.forEach((tool, index) => {
      const manifestTool = manifest.tools[index];
      expect(tool.inputSchema).toEqual(manifestTool.inputSchema);
      expect(tool.sideEffecting).toBe(manifestTool.sideEffecting);
      expect(tool.requiresUserConfirmation).toBe(manifestTool.requiresUserConfirmation);
    });

    const documentPaths = target.document.paths as Record<string, Record<string, JsonObject>>;
    const emittedOperations = Object.values(documentPaths)
      .flatMap((pathItem) => Object.values(pathItem).map((operation) => String(operation.operationId)))
      .sort();
    expect(emittedOperations).toEqual(manifest.tools.map((tool) => tool.name).sort());

    const unassignedQueue = target.tools.find((tool) => tool.toolName === 'getUnassignedQueue');
    expect(unassignedQueue).toBeDefined();
    expect(unassignedQueue?.sourceOperationId).toBe('listUnassignedQueue');
    expect(Object.keys(asObject(unassignedQueue?.inputSchema.properties)).sort()).toEqual([
      'limit',
      'offset',
    ]);
    expect(unassignedQueue?.inputSchema.additionalProperties).toBe(false);
    expect(unassignedQueue?.sideEffecting).toBe(false);
    expect(unassignedQueue?.requiresUserConfirmation).toBe(false);

    const claim = target.tools.find((tool) => tool.toolName === 'claimProject');
    expect(claim?.sourceOperationId).toBe('claimCustomerProject');
    expect(claim?.sideEffecting).toBe(true);
    expect(claim?.requiresUserConfirmation).toBe(true);

    const close = target.tools.find((tool) => tool.toolName === 'closeProject');
    expect(close?.sourceOperationId).toBe('patchCustomerProject');
    expect(Object.keys(asObject(close?.inputSchema.properties))).toEqual(['projectId']);

    const site = target.tools.find((tool) => tool.toolName === 'getProjectSite');
    expect(Object.keys(asObject(site?.inputSchema.properties))).toEqual(['id']);
    expect(site?.inputSchema.required).toEqual(['id']);
    expect(site?.inputSchema.additionalProperties).toBe(false);
  });

  test('an allowlist entry naming a non-existent operation exits non-zero naming the entry', () => {
    withTempDir((tmpDir) => {
      const manifestPath = path.join(tmpDir, 'unknown-operation-manifest.json');
      fs.writeFileSync(
        manifestPath,
        JSON.stringify({
          gatewayTarget: 'product-catalog',
          tools: [
            {
              name: 'ghostTool',
              backingOperation: 'noSuchOperation',
              inputSchema: { type: 'object', properties: {}, additionalProperties: false },
              sideEffecting: false,
              requiresUserConfirmation: false,
            },
          ],
        }),
        'utf8',
      );
      const outDir = path.join(tmpDir, 'out');
      const result = runCli(['--manifest', manifestPath, '--out', outDir]);
      expect(result.code).toBe(1);
      expect(result.stdout).toBe('');
      expect(result.stderr).toContain('"operationId":"noSuchOperation"');
      expect(result.stderr).toContain('"toolName":"ghostTool"');
      expect(result.stderr).toContain('contracts/openapi/product-catalog.yaml');
      expect(result.stderr).toContain('noSuchOperation');
      expect(fs.existsSync(outDir)).toBe(false);
    });
  });

  test('rejects unknown arguments with exit code 2 and the usage text', () => {
    const result = runCli(['--bogus']);
    expect(result.code).toBe(2);
    expect(result.stdout).toBe('');
    expect(result.stderr).toContain('Unknown argument: --bogus');
    expect(result.stderr).toContain('Usage:');
  });
});

describe('gateway target spec — allowlist change and contract drift (task 6.1)', () => {
  test('adding listReferenceData to the allowlist adds a fourth catalog tool with no code change', () => {
    const extendedAllowlist: TargetAllowlist = {
      ...DEFAULT_TARGET_ALLOWLISTS[0],
      operations: [...DEFAULT_TARGET_ALLOWLISTS[0].operations, { operationId: 'listReferenceData' }],
    };
    const spec = buildTargetSpec({
      allowlist: extendedAllowlist,
      contract: productCatalogContract(),
      serversUrl: SERVERS_URL,
    });
    expect(spec.tools.map((tool) => tool.toolName)).toEqual([
      'listProductSpecification',
      'getProductSpecification',
      'updateProductSpecification',
      'listReferenceData',
    ]);
    const emittedOperations = Object.values(pathsOf(spec))
      .flatMap((pathItem) => Object.values(pathItem).map((operation) => String(operation.operationId)))
      .sort();
    expect(emittedOperations).toEqual([
      'getProductSpecification',
      'listProductSpecification',
      'listReferenceData',
      'updateProductSpecification',
    ]);
    expect(spec.inlinePayloadBytes).toBeLessThanOrEqual(INLINE_PAYLOAD_LIMIT_BYTES);
  });

  test('a contract description or parameter change changes the emitted tool schema', () => {
    const contract = JSON.parse(JSON.stringify(productCatalogContract())) as OpenApiDocument;
    const listOperation = contractPathsOf(contract)['/productSpecification'].get;
    listOperation.summary = 'Mutated catalog listing summary';
    const components = asObject(contract.components);
    const limitParameter = asObject(asObject(components.parameters).Limit);
    limitParameter.description = 'Mutated limit description.';

    const mutated = buildTargetSpec({
      allowlist: DEFAULT_TARGET_ALLOWLISTS[0],
      contract,
      serversUrl: SERVERS_URL,
    });
    const baseline = specByTarget(defaultSpecs(), 'product-catalog');
    const mutatedTool = toolBySpec(mutated, 'listProductSpecification');
    const baselineTool = toolBySpec(baseline, 'listProductSpecification');
    expect(mutatedTool.description).toContain('Mutated catalog listing summary');
    expect(mutatedTool.description).not.toBe(baselineTool.description);
    const mutatedProperties = asObject(asObject(mutatedTool.inputSchema).properties);
    const baselineProperties = asObject(asObject(baselineTool.inputSchema).properties);
    expect(asObject(mutatedProperties.limit).description).toBe('Mutated limit description.');
    expect(asObject(mutatedProperties.limit)).not.toEqual(asObject(baselineProperties.limit));
  });
});

// ---------------------------------------------------------------------------
// AgentRuntimeStack — gateway half (add-agent-runtime-and-mcp-gateway task 6.1)
// ---------------------------------------------------------------------------
//
// TDD note: these stack assertions were first run against a stub of
// `infra/lib/agent-runtime-stack.ts` (an empty Stack with the fixture props
// interface), observed red on the missing gateway/targets/guard/table resources,
// then run green against the implementation. The stack is prop-driven with
// fixture props and never imports `infra/bin/galaxy.ts`.

const FIXTURE_USER_POOL_ID = 'user-pool-id-1234';
const FIXTURE_WEB_CLIENT_ID = 'web-client-id-1234';
const FIXTURE_RUNTIME_CLIENT_ID = 'agent-runtime-client-id-4321';
const FIXTURE_AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const FIXTURE_POLICY_STORE_ID = 'policy-store-id-1234';
const FIXTURE_POLICY_STORE_ARN =
  'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234';
const FIXTURE_PRODUCT_CATALOG_ENDPOINT = 'https://product-catalog-api.galaxy.test';
const FIXTURE_NOTIFICATIONS_ENDPOINT = 'https://notifications-api.galaxy.test';
const FIXTURE_MODEL_REGISTRY_ENDPOINT = 'https://model-registry-api.galaxy.test';
const FIXTURE_ACCOUNT = '123456789012';
const FIXTURE_REGION = 'us-east-2';
const FIXTURE_ISSUER = `https://cognito-idp.${FIXTURE_REGION}.amazonaws.com/${FIXTURE_USER_POOL_ID}`;
const GUARD_HANDLER = 'galaxy_sample_agent.gateway_guard.handler.lambda_handler';
const GUARD_TOOL_COMPONENT_MAP = {
  listProductSpecification: 'product-catalog',
  getProductSpecification: 'product-catalog',
  updateProductSpecification: 'product-catalog',
  list_my_notifications: 'notifications',
};
const AGENT_RUNTIME_TAG = { project: 'galaxy', env: 'dev', component: 'agent-runtime' };

interface ResourceRecord {
  Properties?: Record<string, unknown>;
  DeletionPolicy?: string;
}

let cachedRuntimeTemplate: Template | undefined;
let cachedRuntimeStack: AgentRuntimeStack | undefined;
let cachedRuntimeOutdir: string | undefined;

function agentRuntimeFixtureProps(): AgentRuntimeStackProps {
  return {
    env: { account: FIXTURE_ACCOUNT, region: FIXTURE_REGION },
    userPoolId: FIXTURE_USER_POOL_ID,
    webClientClientId: FIXTURE_WEB_CLIENT_ID,
    authTokenEndpoint: FIXTURE_AUTH_TOKEN_ENDPOINT,
    policyStoreId: FIXTURE_POLICY_STORE_ID,
    policyStoreArn: FIXTURE_POLICY_STORE_ARN,
    agentRuntimeClientId: FIXTURE_RUNTIME_CLIENT_ID,
    productCatalogApiEndpoint: FIXTURE_PRODUCT_CATALOG_ENDPOINT,
    notificationsApiEndpoint: FIXTURE_NOTIFICATIONS_ENDPOINT,
    modelRegistryApiEndpoint: FIXTURE_MODEL_REGISTRY_ENDPOINT,
  };
}

function synthAgentRuntime(): { template: Template; stack: AgentRuntimeStack; outdir: string } {
  if (
    cachedRuntimeTemplate !== undefined &&
    cachedRuntimeStack !== undefined &&
    cachedRuntimeOutdir !== undefined
  ) {
    return { template: cachedRuntimeTemplate, stack: cachedRuntimeStack, outdir: cachedRuntimeOutdir };
  }
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-agent-runtime-test-'));
  const app = new cdk.App({ outdir });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  cdk.Aspects.of(app).add(new RegionConfinementCheck(FIXTURE_REGION));
  cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
    priority: cdk.AspectPriority.READONLY,
  });
  // Any cdk-nag finding throws during synth and fails the tests below; the
  // written-reason acknowledgments are asserted explicitly.
  cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));
  const stack = new AgentRuntimeStack(app, 'Galaxy-dev-AgentRuntime', agentRuntimeFixtureProps());
  // Template.fromStack synthesizes the app, so the app outdir holds the asset
  // manifest (docker platform/dockerfile) the runtime-artifact test reads.
  cachedRuntimeTemplate = Template.fromStack(stack);
  cachedRuntimeStack = stack;
  cachedRuntimeOutdir = outdir;
  return { template: cachedRuntimeTemplate, stack: cachedRuntimeStack, outdir: cachedRuntimeOutdir };
}

/** A policy statement rendered in the template, as a plain object. */
interface RenderedStatement {
  Action?: unknown;
  Resource?: unknown;
  Condition?: unknown;
  Sid?: unknown;
}

/** Flatten an IAM `Action`/`Resource` value (string or array) into strings. */
function flattenStringOrArray(value: unknown): string[] {
  if (value === undefined) return [];
  if (Array.isArray(value)) return value.map((item) => String(item));
  return [String(value)];
}

/** All policy statements attached to the given IAM role logical id. */
function statementsForRole(roleLogicalId: string): RenderedStatement[] {
  const statements: RenderedStatement[] = [];
  for (const policy of Object.values(rawResources('AWS::IAM::Policy'))) {
    const roles = ((policy.Properties ?? {}).Roles ?? []) as Array<Record<string, unknown>>;
    if (!roles.some((role) => role.Ref === roleLogicalId)) continue;
    const document = (policy.Properties ?? {}).PolicyDocument as
      | { Statement?: RenderedStatement[] }
      | undefined;
    statements.push(...(document?.Statement ?? []));
  }
  return statements;
}

/** The single runtime execution role (trusted for `runtime/sample_agent*`). */
function runtimeExecutionRole(): { logicalId: string; props: Record<string, unknown> } {
  const matches = Object.entries(rawResources('AWS::IAM::Role')).filter(([, role]) =>
    JSON.stringify((role.Properties ?? {}).AssumeRolePolicyDocument ?? {}).includes(
      'runtime/sample_agent*',
    ),
  );
  expect(matches).toHaveLength(1);
  return { logicalId: matches[0][0], props: matches[0][1].Properties ?? {} };
}

// The gateway-guard Lambda bundles with uv (agents/sample-agent base set); a
// cold cache can be slow.
beforeAll(() => {
  synthAgentRuntime();
}, 600_000);

function rawResources(type: string): Record<string, ResourceRecord> {
  return synthAgentRuntime().template.findResources(type) as Record<string, ResourceRecord>;
}

function singleResource(type: string): { logicalId: string; props: Record<string, unknown> } {
  const matches = Object.entries(rawResources(type));
  expect(matches).toHaveLength(1);
  return { logicalId: matches[0][0], props: matches[0][1].Properties ?? {} };
}

function lambdaByHandler(handler: string): { logicalId: string; props: Record<string, unknown> } {
  const matches = Object.entries(rawResources('AWS::Lambda::Function')).filter(
    ([, resource]) => (resource.Properties ?? {}).Handler === handler,
  );
  expect(matches).toHaveLength(1);
  return { logicalId: matches[0][0], props: matches[0][1].Properties ?? {} };
}

function expectedTargetSpecs(): GeneratedTargetSpec[] {
  return buildTargetSpecs([
    {
      allowlist: DEFAULT_TARGET_ALLOWLISTS[0],
      contract: productCatalogContract(),
      serversUrl: FIXTURE_PRODUCT_CATALOG_ENDPOINT,
    },
    {
      allowlist: DEFAULT_TARGET_ALLOWLISTS[1],
      contract: notificationsContract(),
      serversUrl: FIXTURE_NOTIFICATIONS_ENDPOINT,
    },
  ]);
}

function toTagMap(tags: unknown): Record<string, string> {
  const map: Record<string, string> = {};
  if (typeof tags === 'object' && tags !== null && !Array.isArray(tags)) {
    for (const [key, value] of Object.entries(tags)) map[key] = String(value);
    return map;
  }
  for (const tag of Array.isArray(tags) ? tags : []) {
    const item = tag as { Key?: string; Value?: string };
    if (item.Key !== undefined && item.Value !== undefined) map[item.Key] = item.Value;
  }
  return map;
}

describe('AgentRuntimeStack — gateway (task 6.1)', () => {
  test('one Gateway: MCP protocol, CUSTOM_JWT with the runtime client only and no AllowedAudience', () => {
    const { props } = singleResource('AWS::BedrockAgentCore::Gateway');
    expect(props.Name).toBe('galaxy-dev-agent-runtime-gateway');
    expect(props.ProtocolType).toBe('MCP');
    expect(props.AuthorizerType).toBe('CUSTOM_JWT');
    const protocol = (props.ProtocolConfiguration as { Mcp: Record<string, unknown> }).Mcp;
    expect(protocol.SupportedVersions).toEqual(['2025-03-26']);
    expect(String(protocol.Instructions)).toContain('X-Galaxy-Caller-Token');
    const authorizer = (props.AuthorizerConfiguration as { CustomJWTAuthorizer: Record<string, unknown> })
      .CustomJWTAuthorizer;
    expect(authorizer.DiscoveryUrl).toBe(`${FIXTURE_ISSUER}/.well-known/openid-configuration`);
    expect(authorizer.AllowedClients).toEqual([FIXTURE_RUNTIME_CLIENT_ID]);
    expect(authorizer.AllowedAudience).toBeUndefined();
    expect(Object.keys(authorizer).sort()).toEqual(['AllowedClients', 'DiscoveryUrl']);
    // No outbound credential provider / WAF / KMS overrides on the gateway.
    expect(props.PolicyEngineConfiguration).toBeUndefined();
    expect(props.DomainOverride).toBeUndefined();
    expect(props.WafConfiguration).toBeUndefined();
    expect(props.KmsKeyArn).toBeUndefined();
  });

  test('one interceptor configuration: both interception points and PassRequestHeaders true', () => {
    const { props } = singleResource('AWS::BedrockAgentCore::Gateway');
    const guard = lambdaByHandler(GUARD_HANDLER);
    const configurations = props.InterceptorConfigurations as Array<Record<string, unknown>>;
    expect(configurations).toHaveLength(1);
    expect(configurations[0].InterceptionPoints).toEqual(['REQUEST', 'RESPONSE']);
    expect(configurations[0].InputConfiguration).toEqual({ PassRequestHeaders: true });
    expect(configurations[0].Interceptor).toEqual({
      Lambda: { Arn: { 'Fn::GetAtt': [guard.logicalId, 'Arn'] } },
    });
  });

  test('exactly two GatewayTargets with the header allowlist, no credential provider and the gateway id', () => {
    const gateway = singleResource('AWS::BedrockAgentCore::Gateway');
    const targets = rawResources('AWS::BedrockAgentCore::GatewayTarget');
    expect(Object.keys(targets)).toHaveLength(2);
    const expectedByName = new Map(expectedTargetSpecs().map((spec) => [spec.targetName, spec]));
    const seenToolNames = new Set<string>();
    const seenTargetNames: string[] = [];

    for (const target of Object.values(targets)) {
      const props = target.Properties ?? {};
      const name = String(props.Name);
      seenTargetNames.push(name);
      const expected = expectedByName.get(name);
      expect(expected).toBeDefined();
      expect(String(props.Description)).toContain(name);
      expect(String(props.Description)).toContain('allowlisted');
      expect(props.MetadataConfiguration).toEqual({
        AllowedRequestHeaders: ['X-Correlation-Id', 'Idempotency-Key'],
      });
      expect(props.CredentialProviderConfigurations).toBeUndefined();
      expect(props.PrivateEndpoint).toBeUndefined();
      expect(props.CertificateConfigurations).toBeUndefined();
      expect(props.GatewayIdentifier).toEqual({
        'Fn::GetAtt': [gateway.logicalId, 'GatewayIdentifier'],
      });
      const mcp = (props.TargetConfiguration as { Mcp: Record<string, unknown> }).Mcp;
      const openApiSchema = mcp.OpenApiSchema as { InlinePayload?: string; S3?: unknown };
      expect(Object.keys(openApiSchema)).toEqual(['InlinePayload']);
      const payload = String(openApiSchema.InlinePayload);
      expect(payload).toBe(expected?.inlinePayload);
      expect(Buffer.byteLength(payload, 'utf8')).toBeLessThanOrEqual(INLINE_PAYLOAD_LIMIT_BYTES);
      const document = JSON.parse(payload) as OpenApiDocument;
      expect(document).toEqual(expected?.document);
      const servers = document.servers as Array<{ url: string }>;
      expect(servers).toHaveLength(1);
      expect(servers[0].url).toBe(
        name === 'notifications' ? FIXTURE_NOTIFICATIONS_ENDPOINT : FIXTURE_PRODUCT_CATALOG_ENDPOINT,
      );
      expect(servers[0].url.startsWith('https://')).toBe(true);
      const serialized = JSON.stringify(document);
      expect(serialized).not.toMatch(/"(oneOf|anyOf|allOf|\$ref)"/);
      expect(serialized).not.toContain('"additionalProperties":true');
      for (const unlisted of [
        'deleteProductSpecification',
        'approvePromotionRequest',
        'listReferenceData',
        'markNotificationRead',
        'triggerDeadlineSweep',
        'listNotificationRule',
        'createNotificationRule',
        'retrieveNotificationUnreadCount',
        'resendNotificationDelivery',
      ]) {
        expect(serialized).not.toContain(unlisted);
      }
      const emitted = Object.values((document.paths ?? {}) as Record<string, Record<string, JsonObject>>)
        .flatMap((pathItem) => Object.values(pathItem).map((operation) => String(operation.operationId)))
        .sort();
      expect(emitted).toEqual(expected?.tools.map((tool) => tool.toolName).sort());
      for (const tool of emitted) {
        expect(seenToolNames.has(tool)).toBe(false);
        seenToolNames.add(tool);
      }
    }
    expect(seenTargetNames.sort()).toEqual(['notifications', 'product-catalog']);
    expect([...seenToolNames].sort()).toEqual([
      'getProductSpecification',
      'listProductSpecification',
      'list_my_notifications',
      'updateProductSpecification',
    ]);
  });

  test('the list_my_notifications tool schema is closed with exactly the five properties', () => {
    const notificationsSpec = specByTarget(expectedTargetSpecs(), 'notifications');
    const schema = asObject(notificationsSpec.tools[0].inputSchema);
    expect(schema.type).toBe('object');
    expect(schema.additionalProperties).toBe(false);
    expect(Object.keys(asObject(schema.properties))).toEqual([
      'category',
      'limit',
      'offset',
      'orderId',
      'unread',
    ]);
    expect(schema.required).toBeUndefined();

    // The emitted target document exposes exactly those five query inputs and
    // no recipient/user parameter.
    const payload = expectedTargetSpecs()
      .filter((spec) => spec.targetName === 'notifications')[0]
      .document.paths as Record<string, Record<string, JsonObject>>;
    const parameters = payload['/notification'].get.parameters as JsonObject[];
    expect(parameters.map((parameter) => parameter.name)).toEqual([
      'category',
      'limit',
      'offset',
      'orderId',
      'unread',
    ]);
    expect(parameters.every((parameter) => parameter.in === 'query')).toBe(true);
    const serialized = JSON.stringify(payload);
    for (const undeclared of ['recipientUserId', 'userId']) {
      expect(serialized).not.toContain(undeclared);
    }
    expect(serialized).not.toMatch(/"name":"(recipient|user|userId|recipientUserId)"/);
    for (const parameter of parameters) {
      expect(['category', 'limit', 'offset', 'orderId', 'unread']).toContain(
        String(parameter.name),
      );
    }
  });

  test('the gateway-guard Lambda: python3.13 arm64, exact guard env, no Function URL', () => {
    const guard = lambdaByHandler(GUARD_HANDLER);
    expect(guard.props.Runtime).toBe('python3.13');
    expect(guard.props.Architectures).toEqual(['arm64']);
    expect(guard.props.Handler).toBe(GUARD_HANDLER);
    expect(guard.props.Environment).toEqual({
      Variables: {
        GALAXY_AUTH_ISSUER: FIXTURE_ISSUER,
        GALAXY_AUTH_JWKS_URL: `${FIXTURE_ISSUER}/.well-known/jwks.json`,
        GALAXY_AUTH_AUDIENCE: FIXTURE_WEB_CLIENT_ID,
        GALAXY_GUARD_TOOL_COMPONENT_MAP: JSON.stringify(GUARD_TOOL_COMPONENT_MAP),
        POWERTOOLS_SERVICE_NAME: 'gateway-guard',
        POWERTOOLS_METRICS_NAMESPACE: 'Galaxy',
        POWERTOOLS_TRACE_DISABLED: 'true',
      },
    });
    // No secret value or resource name leaks into the guard environment.
    const envText = JSON.stringify(guard.props.Environment);
    expect(envText).not.toContain('m2m-client-secret');
    expect(envText).not.toContain('GALAXY_M2M');
    expect(envText).not.toContain('secretsmanager');
    // No Function URL and no Lambda resource-policy grant (H-6).
    expect(rawResources('AWS::Lambda::Url')).toEqual({});
    expect(rawResources('AWS::Lambda::Permission')).toEqual({});
    // The guard bundles the base dependency set only (VI-7).
    const guardFunction = synthAgentRuntime().stack.guardFunction;
    expect(guardFunction).toBeDefined();
    expect(guardFunction.entry).toBe(path.join(REPO_ROOT, 'agents', 'sample-agent'));
    const exported = execFileSync(
      'uv',
      [
        'export',
        '--project',
        'agents/sample-agent',
        '--frozen',
        '--no-emit-project',
        '--no-dev',
        '--no-hashes',
      ],
      { cwd: REPO_ROOT, encoding: 'utf8' },
    );
    for (const forbidden of ['google-adk', 'litellm', 'mcp', 'openai', 'anthropic', 'galaxy-agent-tracing']) {
      expect(exported.toLowerCase()).not.toContain(forbidden);
    }
  });

  test('the guard role holds AWSLambdaBasicExecutionRole only and no data permission', () => {
    const guard = lambdaByHandler(GUARD_HANDLER);
    const roleRef = guard.props.Role as { 'Fn::GetAtt': [string, string] };
    expect(roleRef['Fn::GetAtt'][1]).toBe('Arn');
    const guardRoleId = roleRef['Fn::GetAtt'][0];
    const guardRole = rawResources('AWS::IAM::Role')[guardRoleId];
    expect(guardRole).toBeDefined();
    const roleProps = guardRole.Properties ?? {};
    const managedArns = (roleProps.ManagedPolicyArns ?? []) as unknown[];
    expect(managedArns).toHaveLength(1);
    expect(JSON.stringify(managedArns[0])).toContain('service-role/AWSLambdaBasicExecutionRole');
    expect(rawResources('AWS::IAM::ManagedPolicy')).toEqual({});

    // The guard role holds only the managed basic execution policy: no
    // inline policy at all and no IAM policy (gateway or runtime) attached.
    const policies = rawResources('AWS::IAM::Policy');
    const attachedToGuard = Object.entries(policies).filter(([, policy]) =>
      JSON.stringify((policy.Properties ?? {}).Roles ?? []).includes(guardRoleId),
    );
    expect(attachedToGuard).toHaveLength(0);
    expect(roleProps.Policies).toBeUndefined();
    // The guard role trusts only the Lambda service.
    const trust = JSON.stringify(roleProps.AssumeRolePolicyDocument ?? {});
    expect(trust).toContain('lambda.amazonaws.com');
    expect(trust).not.toContain('bedrock-agentcore.amazonaws.com');
  });

  test('the gateway service role trusts bedrock-agentcore with source conditions and invokes only the guard ARN', () => {
    const guard = lambdaByHandler(GUARD_HANDLER);
    const gateway = singleResource('AWS::BedrockAgentCore::Gateway');
    const roles = rawResources('AWS::IAM::Role');
    const gatewayRoleEntries = Object.entries(roles).filter(([, role]) => {
      const trust = JSON.stringify((role.Properties ?? {}).AssumeRolePolicyDocument ?? {});
      return (
        trust.includes('bedrock-agentcore.amazonaws.com') &&
        trust.includes('gateway/galaxy-dev-agent-runtime-gateway-')
      );
    });
    expect(gatewayRoleEntries).toHaveLength(1);
    const [gatewayRoleId, gatewayRole] = gatewayRoleEntries[0];
    const assume = (gatewayRole.Properties ?? {}).AssumeRolePolicyDocument as {
      Statement: Array<Record<string, unknown>>;
    };
    expect(assume.Statement).toHaveLength(1);
    const statement = assume.Statement[0];
    expect(statement.Action).toBe('sts:AssumeRole');
    expect(statement.Effect).toBe('Allow');
    expect(statement.Principal).toEqual({ Service: 'bedrock-agentcore.amazonaws.com' });
    expect(statement.Condition).toEqual({
      StringEquals: { 'aws:SourceAccount': FIXTURE_ACCOUNT },
      ArnLike: {
        'aws:SourceArn':
          `arn:aws:bedrock-agentcore:${FIXTURE_REGION}:${FIXTURE_ACCOUNT}:gateway/` +
          'galaxy-dev-agent-runtime-gateway-??????????',
      },
    });
    expect(gateway.props.RoleArn).toEqual({ 'Fn::GetAtt': [gatewayRoleId, 'Arn'] });

    const policies = rawResources('AWS::IAM::Policy');
    const gatewayPolicies = Object.values(policies).filter((policy) =>
      ((policy.Properties ?? {}).Roles as Array<{ Ref?: string }> | undefined ?? []).some(
        (role) => role.Ref === gatewayRoleId,
      ),
    );
    expect(gatewayPolicies).toHaveLength(1);
    const policyProps = gatewayPolicies[0].Properties as {
      Roles?: unknown[];
      PolicyDocument?: { Statement?: Array<Record<string, unknown>> };
    };
    expect(policyProps.Roles).toEqual([{ Ref: gatewayRoleId }]);
    const statements = policyProps.PolicyDocument?.Statement ?? [];
    expect(statements).toHaveLength(1);
    const actions = Array.isArray(statements[0].Action) ? statements[0].Action : [statements[0].Action];
    expect(actions).toEqual(['lambda:InvokeFunction']);
    const resources = Array.isArray(statements[0].Resource)
      ? statements[0].Resource
      : [statements[0].Resource];
    expect(resources).toEqual([{ 'Fn::GetAtt': [guard.logicalId, 'Arn'] }]);
  });

  test('the galaxy-agent-tool-audit table: on-demand, SSE, TTL, DESTROY and no PITR', () => {
    const table = singleResource('AWS::DynamoDB::Table');
    expect(Object.keys(rawResources('AWS::DynamoDB::Table'))).toHaveLength(1);
    const props = table.props;
    expect(props.TableName).toBe('galaxy-agent-tool-audit');
    expect(props.BillingMode).toBe('PAY_PER_REQUEST');
    expect(props.KeySchema).toEqual([
      { AttributeName: 'correlationId', KeyType: 'HASH' },
      { AttributeName: 'recordedAtToolId', KeyType: 'RANGE' },
    ]);
    const attributeDefinitions = (props.AttributeDefinitions as Array<Record<string, unknown>>)
      .slice()
      .sort((a, b) => String(a.AttributeName).localeCompare(String(b.AttributeName)));
    expect(attributeDefinitions).toEqual([
      { AttributeName: 'correlationId', AttributeType: 'S' },
      { AttributeName: 'recordedAtToolId', AttributeType: 'S' },
    ]);
    expect(props.TimeToLiveSpecification).toEqual({ AttributeName: 'expiresAt', Enabled: true });
    expect(props.SSESpecification).toEqual({ SSEEnabled: true });
    const pitr = props.PointInTimeRecoverySpecification as
      | { PointInTimeRecoveryEnabled?: boolean }
      | undefined;
    expect(pitr?.PointInTimeRecoveryEnabled ?? false).toBe(false);
    expect(rawResources('AWS::DynamoDB::Table')[table.logicalId].DeletionPolicy).toBe('Delete');
    expect(JSON.stringify(props)).not.toContain('StreamSpecification');
    expect(JSON.stringify(props)).not.toContain('LocalSecondaryIndexes');
    expect(JSON.stringify(props)).not.toContain('GlobalSecondaryIndexes');
  });

  test('outputs GatewayUrl, GatewayId, AgentRuntimeArn, AgentRuntimeId and AuditTableName', () => {
    const template = synthAgentRuntime().template.toJSON() as {
      Outputs?: Record<string, { Value?: unknown }>;
    };
    const outputs = template.Outputs ?? {};
    expect(Object.keys(outputs).sort()).toEqual([
      'AgentRuntimeArn',
      'AgentRuntimeId',
      'AuditTableName',
      'GatewayId',
      'GatewayUrl',
    ]);
    const gateway = singleResource('AWS::BedrockAgentCore::Gateway');
    const table = singleResource('AWS::DynamoDB::Table');
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    expect(outputs.GatewayUrl.Value).toEqual({
      'Fn::GetAtt': [gateway.logicalId, 'GatewayUrl'],
    });
    expect(outputs.GatewayId.Value).toEqual({
      'Fn::GetAtt': [gateway.logicalId, 'GatewayIdentifier'],
    });
    expect(outputs.AuditTableName.Value).toEqual({ Ref: table.logicalId });
    expect(outputs.AgentRuntimeArn.Value).toEqual({
      'Fn::GetAtt': [runtime.logicalId, 'AgentRuntimeArn'],
    });
    expect(outputs.AgentRuntimeId.Value).toEqual({
      'Fn::GetAtt': [runtime.logicalId, 'AgentRuntimeId'],
    });
  });

  test('gateway, runtime, table, guard function and roles carry project, env and component tags', () => {
    const gateway = singleResource('AWS::BedrockAgentCore::Gateway');
    expect(toTagMap(gateway.props.Tags)).toMatchObject(AGENT_RUNTIME_TAG);
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    expect(toTagMap(runtime.props.Tags)).toMatchObject(AGENT_RUNTIME_TAG);
    const table = singleResource('AWS::DynamoDB::Table');
    expect(toTagMap(table.props.Tags)).toMatchObject(AGENT_RUNTIME_TAG);
    const guard = lambdaByHandler(GUARD_HANDLER);
    expect(toTagMap(guard.props.Tags)).toMatchObject(AGENT_RUNTIME_TAG);
    for (const role of Object.values(rawResources('AWS::IAM::Role'))) {
      expect(toTagMap((role.Properties ?? {}).Tags)).toMatchObject(AGENT_RUNTIME_TAG);
    }
  });

  test('synths clean under AwsSolutionsChecks with only the written-reason acknowledgments', () => {
    // The stack is synthesized in beforeAll with AwsSolutionsChecks as a
    // validation plugin: any unacknowledged finding throws during synth and
    // would have failed beforeAll. Reaching this test proves nag-clean.
    const { stack } = synthAgentRuntime();
    const acknowledgments = new Map<string, string[]>();
    for (const node of stack.node.findAll()) {
      for (const entry of node.node.metadata ?? []) {
        if (entry.type === 'aws:cdk:acknowledged-rules') {
          const data = entry.data as Record<string, string>;
          for (const [rawId, reason] of Object.entries(data)) {
            const id = rawId.replace(/^Annotation::/, '');
            const reasons = acknowledgments.get(id) ?? [];
            reasons.push(reason);
            acknowledgments.set(id, reasons);
          }
        }
      }
    }
    expect([...acknowledgments.keys()].sort()).toEqual([
      'AwsSolutions-DDB3',
      'AwsSolutions-IAM4',
      'AwsSolutions-IAM5',
      'AwsSolutions-L1',
    ]);
    for (const [id, reasons] of acknowledgments) {
      for (const reason of reasons) {
        expect(reason.length).toBeGreaterThan(20);
        expect(reason).not.toMatch(/^(\*|all|any)/i);
      }
      expect(id.startsWith('AwsSolutions-')).toBe(true);
    }
    // The four acknowledged items carry specific written reasons: the runtime
    // role's IAM5 names the AgentCore base wildcards and the three secret scopes.
    const iam5Reasons = acknowledgments.get('AwsSolutions-IAM5') ?? [];
    expect(iam5Reasons.some((reason) => /AgentCore runtime base permissions/i.test(reason))).toBe(true);
    expect(
      iam5Reasons.some((reason) =>
        /galaxy-model-\*, galaxy\/dev\/agent-runtime\/m2m-client-secret\* and galaxy\/langfuse\*/.test(
          reason,
        ),
      ),
    ).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// AgentRuntimeStack — runtime half (add-agent-runtime-and-mcp-gateway task 6.2)
// ---------------------------------------------------------------------------
//
// TDD note: these runtime assertions were first run against the 6.1 stack
// (no sample-agent runtime), observed red on the missing
// AWS::BedrockAgentCore::Runtime / outputs / role grants, then run green
// against the implementation. The stack stays prop-driven with fixture props.

const RUNTIME_NAME = 'sample_agent';
const RUNTIME_DESCRIPTION =
  'Galaxy sample agent — shared ADK runtime baseline (profile resolution, gateway tools, permission/confirmation gate)';
const M2M_CLIENT_SECRET_NAME = 'galaxy/dev/agent-runtime/m2m-client-secret';

describe('AgentRuntimeStack — runtime (task 6.2)', () => {
  test('one Runtime: sample_agent on the PUBLIC network with no VPC configuration and HTTP protocol', () => {
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    expect(Object.keys(rawResources('AWS::BedrockAgentCore::Runtime'))).toHaveLength(1);
    const props = runtime.props;
    expect(props.AgentRuntimeName).toBe(RUNTIME_NAME);
    expect(props.Description).toBe(RUNTIME_DESCRIPTION);
    expect(props.ProtocolConfiguration).toBe('HTTP');
    expect(props.NetworkConfiguration).toEqual({ NetworkMode: 'PUBLIC' });
    expect((props.NetworkConfiguration as Record<string, unknown>).NetworkModeConfig).toBeUndefined();
    // No VPC, subnet, security group or NAT gateway anywhere (PUBLIC network).
    expect(rawResources('AWS::EC2::VPC')).toEqual({});
    expect(rawResources('AWS::EC2::Subnet')).toEqual({});
    expect(rawResources('AWS::EC2::SecurityGroup')).toEqual({});
    expect(rawResources('AWS::EC2::NatGateway')).toEqual({});
    expect(rawResources('AWS::EC2::VPCGatewayAttachment')).toEqual({});
    // Omitted optional configuration: no platform version, hooks, memory,
    // capacity provider, KMS, tracing or logging delivery resources.
    expect(props.PlatformVersion).toBeUndefined();
    expect(props.HooksConfiguration).toBeUndefined();
    expect(props.ResourceConfigurations).toBeUndefined();
    expect(props.CapacityProviderConfiguration).toBeUndefined();
    expect(props.KmsKeyArn).toBeUndefined();
    expect(props.TracingEnabled).toBeUndefined();
    expect(props.LoggingConfigs).toBeUndefined();
    expect(rawResources('AWS::Logs::ResourcePolicy')).toEqual({});
    expect(rawResources('AWS::XRay::ResourcePolicy')).toEqual({});
    expect(rawResources('AWS::BedrockAgentCore::RuntimeEndpoint')).toEqual({});
    expect(Object.keys(props).sort()).toEqual([
      'AgentRuntimeArtifact',
      'AgentRuntimeName',
      'AuthorizerConfiguration',
      'Description',
      'EnvironmentVariables',
      'LifecycleConfiguration',
      'NetworkConfiguration',
      'ProtocolConfiguration',
      'RequestHeaderConfiguration',
      'RoleArn',
      'Tags',
    ]);
  });

  test('the authorizer, lifecycle (900/3600) and request header (X-Correlation-Id) match the design', () => {
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    const props = runtime.props;
    const authorizer = (props.AuthorizerConfiguration as { CustomJWTAuthorizer: Record<string, unknown> })
      .CustomJWTAuthorizer;
    expect(Object.keys(authorizer).sort()).toEqual(['AllowedClients', 'DiscoveryUrl']);
    expect(authorizer.DiscoveryUrl).toBe(`${FIXTURE_ISSUER}/.well-known/openid-configuration`);
    expect(authorizer.AllowedClients).toEqual([FIXTURE_WEB_CLIENT_ID]);
    expect(authorizer.AllowedAudience).toBeUndefined();
    expect(authorizer.AllowedScopes).toBeUndefined();
    expect(authorizer.CustomClaims).toBeUndefined();
    expect(props.LifecycleConfiguration).toEqual({
      IdleRuntimeSessionTimeout: 900,
      MaxLifetime: 3600,
    });
    expect(props.RequestHeaderConfiguration).toEqual({
      RequestHeaderAllowlist: ['X-Correlation-Id'],
    });
  });

  test('the arm64 Docker asset is built from agents/sample-agent/Dockerfile with the repo workspace context', () => {
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    const artifact = runtime.props.AgentRuntimeArtifact as {
      ContainerConfiguration?: { ContainerUri?: unknown };
    };
    expect(Object.keys(artifact)).toEqual(['ContainerConfiguration']);
    const containerUri = artifact.ContainerConfiguration?.ContainerUri;
    expect(containerUri).toBeDefined();
    const containerText = JSON.stringify(containerUri);
    expect(containerText).toContain('dkr.ecr.us-east-2');
    expect(containerText).toContain(
      `cdk-hnb659fds-container-assets-${FIXTURE_ACCOUNT}-${FIXTURE_REGION}`,
    );

    const { stack, outdir } = synthAgentRuntime();
    const assets = stack.node.findAll().filter((node) => node instanceof ecrAssets.DockerImageAsset);
    expect(assets).toHaveLength(1);
    expect(assets[0].node.path).toBe(
      'Galaxy-dev-AgentRuntime/SampleAgentRuntime/AgentRuntimeArtifact',
    );

    const manifestFile = path.join(outdir, 'Galaxy-dev-AgentRuntime.assets.json');
    expect(fs.existsSync(manifestFile)).toBe(true);
    const manifest = JSON.parse(fs.readFileSync(manifestFile, 'utf8')) as {
      dockerImages?: Record<
        string,
        { source?: { directory?: string; dockerFile?: string; platform?: string } }
      >;
    };
    const dockerImages = Object.values(manifest.dockerImages ?? {});
    expect(dockerImages).toHaveLength(1);
    expect(dockerImages[0].source?.dockerFile).toBe('agents/sample-agent/Dockerfile');
    expect(dockerImages[0].source?.platform).toBe('linux/arm64');

    const stagedDir = path.join(outdir, String(dockerImages[0].source?.directory));
    for (const required of [
      'pyproject.toml',
      'uv.lock',
      'agents/sample-agent/Dockerfile',
      'agents/sample-agent/pyproject.toml',
      'agents/sample-agent/src',
      'packages/agent-tracing/pyproject.toml',
    ]) {
      expect(fs.existsSync(path.join(stagedDir, required))).toBe(true);
    }
    for (const excluded of [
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
      '.mypy_cache',
    ]) {
      expect(fs.existsSync(path.join(stagedDir, excluded))).toBe(false);
    }
  });

  test('the runtime environment is exactly the non-secret design map', () => {
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    const gateway = singleResource('AWS::BedrockAgentCore::Gateway');
    const env = runtime.props.EnvironmentVariables as Record<string, unknown>;
    expect(env).toEqual({
      GALAXY_ENVIRONMENT: 'dev',
      GALAXY_AGENT_NAME: 'sample-agent',
      GALAXY_MODEL_REGISTRY_API_URL: FIXTURE_MODEL_REGISTRY_ENDPOINT,
      GALAXY_GATEWAY_URL: { 'Fn::GetAtt': [gateway.logicalId, 'GatewayUrl'] },
      GALAXY_AUTH_ISSUER: FIXTURE_ISSUER,
      GALAXY_AUTH_JWKS_URL: `${FIXTURE_ISSUER}/.well-known/jwks.json`,
      GALAXY_AUTH_AUDIENCE: FIXTURE_WEB_CLIENT_ID,
      GALAXY_AUTH_TOKEN_ENDPOINT: FIXTURE_AUTH_TOKEN_ENDPOINT,
      GALAXY_M2M_CLIENT_ID: FIXTURE_RUNTIME_CLIENT_ID,
      GALAXY_M2M_SECRET_NAME: M2M_CLIENT_SECRET_NAME,
      GALAXY_VP_POLICY_STORE_ID: FIXTURE_POLICY_STORE_ID,
      GALAXY_AUDIT_TABLE_NAME: 'galaxy-agent-tool-audit',
      GALAXY_AGENT_TOOL_ALLOWLIST:
        'listProductSpecification,getProductSpecification,updateProductSpecification',
      GALAXY_TRACING_ENABLED: 'true',
      GALAXY_TRACING_SECRET_ID: 'galaxy/langfuse',
      GALAXY_TRACING_ENV: 'dev',
      GALAXY_TRACING_SAMPLE_RATE: '1.0',
      POWERTOOLS_SERVICE_NAME: 'sample-agent',
      POWERTOOLS_METRICS_NAMESPACE: 'Galaxy',
    });
    expect(Object.keys(env)).toHaveLength(19);
    expect(Object.keys(env).length).toBeLessThanOrEqual(50);
    // No secret value: the map is exact; the two identifiers are names only and
    // there is no value-shaped variable.
    expect(env.GALAXY_M2M_SECRET_NAME).toBe(M2M_CLIENT_SECRET_NAME);
    expect(env.GALAXY_TRACING_SECRET_ID).toBe('galaxy/langfuse');
    expect(env.GALAXY_M2M_CLIENT_ID).toBe(FIXTURE_RUNTIME_CLIENT_ID);
    const envText = JSON.stringify(env);
    expect(envText).not.toContain('aws:secretsmanager');
    expect(envText).not.toContain('SecretString');
    for (const secretKeyPattern of [/SECRET_VALUE/, /API_KEY/, /PASSWORD/, /TOKEN_VALUE/]) {
      for (const key of Object.keys(env)) {
        expect(key).not.toMatch(secretKeyPattern);
      }
    }
  });

  test('the runtime execution role: trust, three secret scopes, IsAuthorized, PutItem only and no other permission', () => {
    const runtime = singleResource('AWS::BedrockAgentCore::Runtime');
    const { logicalId: roleId, props: roleProps } = runtimeExecutionRole();
    expect(runtime.props.RoleArn).toEqual({ 'Fn::GetAtt': [roleId, 'Arn'] });

    const assume = (roleProps.AssumeRolePolicyDocument ?? {}) as {
      Statement?: RenderedStatement[];
    };
    expect(assume.Statement).toHaveLength(1);
    expect(assume.Statement?.[0]).toEqual({
      Action: 'sts:AssumeRole',
      Effect: 'Allow',
      Principal: { Service: 'bedrock-agentcore.amazonaws.com' },
      Condition: {
        StringEquals: { 'aws:SourceAccount': FIXTURE_ACCOUNT },
        ArnLike: {
          'aws:SourceArn':
            `arn:aws:bedrock-agentcore:${FIXTURE_REGION}:${FIXTURE_ACCOUNT}:runtime/` +
            `${RUNTIME_NAME}*`,
        },
      },
    });
    expect(roleProps.ManagedPolicyArns).toBeUndefined();

    const statements = statementsForRole(roleId);

    // Secrets Manager: GetSecretValue on exactly the three named scopes.
    const secretStatements = statements.filter((statement) =>
      flattenStringOrArray(statement.Action).some((action) => action.startsWith('secretsmanager:')),
    );
    expect(secretStatements).toHaveLength(1);
    expect(flattenStringOrArray(secretStatements[0].Action)).toEqual([
      'secretsmanager:GetSecretValue',
    ]);
    expect(flattenStringOrArray(secretStatements[0].Resource).sort()).toEqual(
      [
        `arn:aws:secretsmanager:${FIXTURE_REGION}:${FIXTURE_ACCOUNT}:secret:galaxy-model-*`,
        `arn:aws:secretsmanager:${FIXTURE_REGION}:${FIXTURE_ACCOUNT}:secret:${M2M_CLIENT_SECRET_NAME}*`,
        `arn:aws:secretsmanager:${FIXTURE_REGION}:${FIXTURE_ACCOUNT}:secret:galaxy/langfuse*`,
      ].sort(),
    );
    expect(secretStatements[0].Condition).toBeUndefined();

    // Verified Permissions: IsAuthorized on the policy-store ARN only.
    const vpStatements = statements.filter((statement) =>
      flattenStringOrArray(statement.Action).some((action) =>
        action.startsWith('verifiedpermissions:'),
      ),
    );
    expect(vpStatements).toHaveLength(1);
    expect(flattenStringOrArray(vpStatements[0].Action)).toEqual([
      'verifiedpermissions:IsAuthorized',
    ]);
    expect(flattenStringOrArray(vpStatements[0].Resource)).toEqual([FIXTURE_POLICY_STORE_ARN]);

    // DynamoDB: PutItem on the audit table ARN only.
    const table = singleResource('AWS::DynamoDB::Table');
    const ddbStatements = statements.filter((statement) =>
      flattenStringOrArray(statement.Action).some((action) => action.startsWith('dynamodb:')),
    );
    expect(ddbStatements).toHaveLength(1);
    expect(flattenStringOrArray(ddbStatements[0].Action)).toEqual(['dynamodb:PutItem']);
    expect(ddbStatements[0].Resource).toEqual({ 'Fn::GetAtt': [table.logicalId, 'Arn'] });

    // No other action anywhere on the role: exactly the design-table action set
    // (L2 runtime base + ECR pull from the arm64 asset + the three grants above).
    const actualActions = statements.flatMap((statement) =>
      flattenStringOrArray(statement.Action),
    );
    const expectedActions = [
      'bedrock-agentcore:GetWorkloadAccessToken',
      'bedrock-agentcore:GetWorkloadAccessTokenForJWT',
      'bedrock-agentcore:GetWorkloadAccessTokenForUserId',
      'cloudwatch:PutMetricData',
      'dynamodb:PutItem',
      'ecr:BatchCheckLayerAvailability',
      'ecr:BatchGetImage',
      'ecr:GetAuthorizationToken',
      'ecr:GetDownloadUrlForLayer',
      'logs:CreateLogGroup',
      'logs:CreateLogStream',
      'logs:DescribeLogGroups',
      'logs:DescribeLogStreams',
      'logs:PutLogEvents',
      'secretsmanager:GetSecretValue',
      'verifiedpermissions:IsAuthorized',
      'xray:GetSamplingRules',
      'xray:GetSamplingTargets',
      'xray:PutTelemetryRecords',
      'xray:PutTraceSegments',
    ].sort();
    expect(actualActions.slice().sort()).toEqual(expectedActions);
    expect(new Set(actualActions).size).toBe(actualActions.length);

    // Explicitly absent: events, SQS, S3, DSQL, Cognito IAM, Bedrock InvokeModel,
    // IAM/STS/KMS and component API Lambda/execute-api IAM (E-10).
    const serialized = JSON.stringify(statements);
    for (const forbidden of [
      'events:PutEvents',
      'sqs:',
      's3:',
      'dsql:',
      'cognito-idp:',
      'bedrock:InvokeModel',
      'execute-api:',
      'lambda:',
      'iam:',
      'sts:',
      'kms:',
    ]) {
      expect(serialized).not.toContain(forbidden);
    }

    // The L2 runtime base permissions and the ECR pull grants from the arm64
    // asset are present with their scopes.
    const xray = statements.find((statement) =>
      flattenStringOrArray(statement.Action).includes('xray:PutTraceSegments'),
    );
    expect(xray?.Resource).toBe('*');
    expect(xray?.Condition).toBeUndefined();
    const metrics = statements.find((statement) =>
      flattenStringOrArray(statement.Action).includes('cloudwatch:PutMetricData'),
    );
    expect(metrics?.Resource).toBe('*');
    expect(metrics?.Condition).toEqual({
      StringEquals: { 'cloudwatch:namespace': 'bedrock-agentcore' },
    });
    const ecrImagePull = statements.find((statement) =>
      flattenStringOrArray(statement.Action).includes('ecr:BatchGetImage'),
    );
    expect(flattenStringOrArray(ecrImagePull?.Action).sort()).toEqual([
      'ecr:BatchCheckLayerAvailability',
      'ecr:BatchGetImage',
      'ecr:GetDownloadUrlForLayer',
    ]);
    expect(JSON.stringify(ecrImagePull?.Resource)).toContain(
      `repository/cdk-hnb659fds-container-assets-${FIXTURE_ACCOUNT}-${FIXTURE_REGION}`,
    );
    const ecrToken = statements.find((statement) =>
      flattenStringOrArray(statement.Action).includes('ecr:GetAuthorizationToken'),
    );
    expect(ecrToken?.Resource).toBe('*');
  });
});
