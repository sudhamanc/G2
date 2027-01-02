/**
 * Target-spec generator for the AgentCore Gateway targets of
 * `add-agent-runtime-and-mcp-gateway` (design › Generated target OpenAPI rules).
 *
 * Pure functions: given a parsed component contract, a typed allowlist and the
 * component endpoint URL, produce an OpenAPI 3.1 document restricted to the
 * allowlisted operations and reduced to the subset AgentCore accepts (`$ref`
 * inlined, `allOf`/`oneOf`/`anyOf` flattened, path/query inputs only,
 * `application/json` only).
 */
import { parse as parseYaml } from 'yaml';
import type { AllowlistEntry, TargetAllowlist } from './allowlists';

export type JsonObject = { [key: string]: unknown };

export interface OpenApiDocument extends JsonObject {
  readonly openapi?: string;
  readonly info?: JsonObject;
  readonly servers?: JsonObject[];
  readonly paths?: JsonObject;
  readonly components?: JsonObject;
}

/** Descriptor view fields supplied by a component tool manifest (harness only). */
export interface DescriptorOverrides {
  readonly inputSchema?: JsonObject;
  readonly sideEffecting?: boolean;
  readonly requiresUserConfirmation?: boolean;
}

/** One target to generate. */
export interface TargetSpecInput {
  readonly allowlist: TargetAllowlist;
  readonly contract: OpenApiDocument;
  readonly serversUrl: string;
  /** Descriptor overrides keyed by emitted tool name (manifest mode only). */
  readonly descriptorOverrides?: Readonly<Record<string, DescriptorOverrides>>;
}

/** One generated tool, in the descriptor view used by tests and the runtime gate. */
export interface GeneratedTool {
  /** Emitted tool name (the document's `operationId`). */
  readonly toolName: string;
  /** Emitted `operationId`, equal to `toolName` (override applied). */
  readonly operationId: string;
  /** The contract `operationId` the tool was derived from (manifest `backingOperation`). */
  readonly sourceOperationId: string;
  readonly method: string;
  readonly path: string;
  readonly description: string;
  readonly inputSchema: JsonObject;
  readonly sideEffecting?: boolean;
  readonly requiresUserConfirmation?: boolean;
}

export interface GeneratedTargetSpec {
  readonly targetName: string;
  readonly component: string;
  readonly contractPath: string;
  readonly document: JsonObject;
  readonly inlinePayload: string;
  readonly inlinePayloadBytes: number;
  readonly tools: readonly GeneratedTool[];
}

/** Inline payload limit of AgentCore Gateway targets (bytes); above it the stack stages S3. */
export const INLINE_PAYLOAD_LIMIT_BYTES = 32768;
/** Maximum characters of a composed tool description. */
export const MAX_TOOL_DESCRIPTION_CHARS = 4000;

const HTTP_METHODS = ['get', 'put', 'post', 'delete', 'options', 'head', 'patch', 'trace'] as const;

/** Canonical key order of emitted JSON Schemas (keywords AgentCore ignores are dropped). */
const SCHEMA_KEYS = [
  'type',
  'description',
  'enum',
  'const',
  'minimum',
  'maximum',
  'exclusiveMinimum',
  'exclusiveMaximum',
  'minLength',
  'maxLength',
  'pattern',
  'minItems',
  'maxItems',
  'items',
  'properties',
  'required',
  'additionalProperties',
] as const;

/** Top-level keys emitted on a parameter property schema. */
const PARAMETER_SCHEMA_KEYS = [
  'type',
  'description',
  'enum',
  'const',
  'minimum',
  'maximum',
  'exclusiveMinimum',
  'exclusiveMaximum',
  'minLength',
  'maxLength',
  'pattern',
] as const;

function isObject(value: unknown): value is JsonObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function hasKey(value: JsonObject, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function cloneJson<T>(value: T): T {
  if (Array.isArray(value)) return value.map((item) => cloneJson(item)) as T;
  if (isObject(value)) {
    const out: JsonObject = {};
    for (const [key, item] of Object.entries(value)) out[key] = cloneJson(item);
    return out as T;
  }
  return value;
}

function normalizeParagraphs(text: string): string {
  return text
    .split(/\n\s*\n/)
    .map((paragraph) => paragraph.replace(/\s+/g, ' ').trim())
    .filter((paragraph) => paragraph.length > 0)
    .join('\n\n');
}

function normalizeText(value: unknown): string {
  return typeof value === 'string' ? normalizeParagraphs(value) : '';
}

function truncateDescription(text: string): string {
  if (text.length <= MAX_TOOL_DESCRIPTION_CHARS) return text;
  const tailBudget = MAX_TOOL_DESCRIPTION_CHARS - 1;
  const window = text.slice(0, tailBudget);
  let boundary = -1;
  for (let i = 0; i < window.length; i += 1) {
    const ch = window[i];
    if (ch === '.' || ch === '!' || ch === '?') {
      const next = i + 1 < text.length ? text[i + 1] : '';
      if (next === '' || /\s/.test(next)) boundary = i;
    }
  }
  const cut = boundary >= 0 ? window.slice(0, boundary + 1) : window;
  return `${cut.trimEnd()}…`;
}

/** Compose the tool description from a contract summary and description. */
export function composeToolDescription(summary: unknown, description: unknown, override?: string): string {
  if (typeof override === 'string' && override.trim().length > 0) {
    return truncateDescription(normalizeParagraphs(override));
  }
  const parts = [normalizeText(summary), normalizeText(description)].filter((part) => part.length > 0);
  return truncateDescription(parts.join('\n\n'));
}

/** Parse a contract YAML document (pure wrapper around `yaml.parse`). */
export function parseContractYaml(text: string, contractPath: string): OpenApiDocument {
  let parsed: unknown;
  try {
    parsed = parseYaml(text);
  } catch (error) {
    throw new Error(`Contract ${contractPath} is not valid YAML: ${(error as Error).message}`);
  }
  if (!isObject(parsed)) throw new Error(`Contract ${contractPath} is not a YAML object`);
  return parsed as OpenApiDocument;
}

function getLocalRef(doc: OpenApiDocument, ref: string, contractPath: string): unknown {
  if (!ref.startsWith('#/')) {
    throw new Error(`Unsupported $ref "${ref}" in ${contractPath}: only local #/ references are supported`);
  }
  const parts = ref.slice(2).split('/').map((part) => part.replace(/~1/g, '/').replace(/~0/g, '~'));
  let current: unknown = doc;
  for (const part of parts) {
    if (!isObject(current) || !hasKey(current, part)) {
      throw new Error(`Unresolvable $ref "${ref}" in ${contractPath}`);
    }
    current = current[part];
  }
  return current;
}

interface InlineContext {
  readonly contract: OpenApiDocument;
  readonly contractPath: string;
  readonly cache: Map<string, unknown>;
}

/**
 * Inline every `$ref` against `#/components/*` cycle-safely: a repeated ref is
 * replaced by its already-inlined object (per-branch cache), a genuine cycle
 * throws. Non-reference objects are copied with their children inlined.
 */
function inlineValue(value: unknown, ctx: InlineContext, stack: readonly string[] = []): unknown {
  if (Array.isArray(value)) return value.map((item) => inlineValue(item, ctx, stack));
  if (!isObject(value)) return value;
  const ref = value.$ref;
  if (typeof ref === 'string') {
    if (stack.includes(ref)) {
      throw new Error(`Circular $ref "${ref}" in ${ctx.contractPath}`);
    }
    let resolved = ctx.cache.get(ref);
    if (resolved === undefined) {
      const target = getLocalRef(ctx.contract, ref, ctx.contractPath);
      resolved = inlineValue(target, ctx, [...stack, ref]);
      ctx.cache.set(ref, resolved);
    }
    const inlined = cloneJson(resolved);
    const siblings = Object.entries(value).filter(([key]) => key !== '$ref');
    if (siblings.length > 0 && isObject(inlined)) {
      for (const [key, item] of siblings) {
        inlined[key] = inlineValue(item, ctx, stack);
      }
    }
    return inlined;
  }
  const out: JsonObject = {};
  for (const [key, item] of Object.entries(value)) {
    out[key] = inlineValue(item, ctx, stack);
  }
  return out;
}

function orderSchemaKeys(schema: JsonObject, keys: readonly string[]): JsonObject {
  const out: JsonObject = {};
  for (const key of keys) {
    if (hasKey(schema, key)) out[key] = schema[key];
  }
  return out;
}

/** Normalise a schema node to the canonical emitted subset, keeping order. */
function normalizeSchema(schema: JsonObject, scalarOnly = false): JsonObject {
  let description = normalizeText(schema.description);
  const format = schema.format;
  if (typeof format === 'string' && format.length > 0) {
    description = description.length > 0 ? `${description} (format: ${format})` : `Format: ${format}`;
  }
  const keys = scalarOnly ? PARAMETER_SCHEMA_KEYS : SCHEMA_KEYS;
  const out: JsonObject = {};
  for (const key of keys) {
    if (!hasKey(schema, key)) continue;
    const value = schema[key];
    if (key === 'description') {
      if (description.length > 0) out.description = description;
      continue;
    }
    if (key === 'properties') {
      const source = isObject(value) ? value : {};
      const properties: JsonObject = {};
      for (const name of Object.keys(source).sort()) {
        const property = source[name];
        properties[name] = isObject(property) ? normalizeSchema(property) : property;
      }
      out.properties = properties;
      continue;
    }
    if (key === 'required') {
      if (Array.isArray(value)) {
        const required = value.filter((item): item is string => typeof item === 'string');
        out.required = [...new Set(required)].sort();
      }
      continue;
    }
    if (key === 'items') {
      out.items = Array.isArray(value)
        ? value.map((item) => (isObject(item) ? normalizeSchema(item) : item))
        : isObject(value)
          ? normalizeSchema(value)
          : value;
      continue;
    }
    if (key === 'additionalProperties') {
      if (typeof value === 'boolean') out.additionalProperties = value;
      else if (isObject(value)) out.additionalProperties = normalizeSchema(value);
      continue;
    }
    if (key === 'enum') {
      if (Array.isArray(value)) out.enum = cloneJson(value);
      continue;
    }
    if (key === 'const') {
      out.const = cloneJson(value);
      continue;
    }
    out[key] = cloneJson(value);
  }
  return out;
}

function summarizeAlternative(branch: JsonObject): string {
  const description = normalizeText(branch.description);
  if (description.length > 0) return description;
  const title = normalizeText(branch.title);
  if (title.length > 0) return title;
  if (Array.isArray(branch.required) && branch.required.length > 0) {
    const names = branch.required.filter((item): item is string => typeof item === 'string').sort();
    return `required: ${names.join(', ')}`;
  }
  if (typeof branch.type === 'string') return `type: ${branch.type}`;
  if (isObject(branch.properties) && Object.keys(branch.properties).length > 0) {
    return `properties: ${Object.keys(branch.properties).sort().join(', ')}`;
  }
  if (Array.isArray(branch.enum)) return `enum: ${branch.enum.map(String).join(', ')}`;
  return 'alternative';
}

function mergeAllOfProperty(a: JsonObject, b: JsonObject, name: string, contractPath: string): JsonObject {
  const aType = a.type;
  const bType = b.type;
  if (aType !== undefined && bType !== undefined && aType !== bType) {
    throw new Error(
      `Conflicting property types for "${name}" in allOf in ${contractPath}: ` +
        `${JSON.stringify(aType)} vs ${JSON.stringify(bType)}`,
    );
  }
  const merged: JsonObject = { ...a };
  for (const [key, value] of Object.entries(b)) {
    if (!hasKey(merged, key)) {
      merged[key] = value;
      continue;
    }
    const existing = merged[key];
    if (isObject(existing) && isObject(value)) {
      merged[key] = mergeAllOfProperty(existing, value, `${name}.${key}`, contractPath);
    } else if (Array.isArray(existing) && Array.isArray(value) && key === 'required') {
      merged[key] = [...new Set([...existing, ...value])].sort();
    }
  }
  return merged;
}

function mergeAllOf(obj: JsonObject, contractPath: string): JsonObject {
  const rawMembers = Array.isArray(obj.allOf) ? obj.allOf : [];
  const members = rawMembers.map((member) => flattenSchema(member, contractPath)).filter(isObject);
  const base: JsonObject = { ...obj };
  delete base.allOf;
  const baseHasContent = Object.keys(base).some((key) => key !== 'description');
  if (baseHasContent) members.unshift(base);

  const properties: JsonObject = {};
  let required: string[] = [];
  let additionalProperties: unknown;
  let type: unknown;
  let description = normalizeText(obj.description);

  for (const member of members) {
    if (isObject(member.properties)) {
      for (const [name, property] of Object.entries(member.properties)) {
        if (!isObject(property)) continue;
        const existing = properties[name];
        properties[name] = isObject(existing)
          ? mergeAllOfProperty(existing, property, name, contractPath)
          : property;
      }
    }
    if (Array.isArray(member.required)) {
      for (const item of member.required) {
        if (typeof item === 'string' && !required.includes(item)) required.push(item);
      }
    }
    if (hasKey(member, 'additionalProperties')) {
      const value = member.additionalProperties;
      if (additionalProperties === undefined) additionalProperties = value;
      else if (value === false) additionalProperties = false;
    }
    if (member.type !== undefined) {
      if (type === undefined) type = member.type;
      else if (type !== member.type) {
        throw new Error(
          `Conflicting types in allOf in ${contractPath}: ` +
            `${JSON.stringify(type)} vs ${JSON.stringify(member.type)}`,
        );
      }
    }
    if (description.length === 0) description = normalizeText(member.description);
  }

  required = [...new Set(required)].sort();
  const merged: JsonObject = {};
  if (type !== undefined) merged.type = type;
  else if (Object.keys(properties).length > 0) merged.type = 'object';
  if (description.length > 0) merged.description = description;
  if (Object.keys(properties).length > 0) merged.properties = properties;
  if (required.length > 0) merged.required = required;
  if (additionalProperties !== undefined) merged.additionalProperties = additionalProperties;
  return merged;
}

function mergeAlternatives(obj: JsonObject, contractPath: string): JsonObject {
  const branchKey = Array.isArray(obj.oneOf) ? 'oneOf' : 'anyOf';
  const rawBranches = Array.isArray(obj[branchKey]) ? (obj[branchKey] as unknown[]) : [];
  const branches = rawBranches.map((branch) => flattenSchema(branch, contractPath)).filter(isObject);

  const properties: JsonObject = {};
  if (isObject(obj.properties)) {
    for (const [name, property] of Object.entries(obj.properties)) {
      if (isObject(property)) properties[name] = property;
    }
  }
  for (const branch of branches) {
    if (isObject(branch.properties)) {
      for (const [name, property] of Object.entries(branch.properties)) {
        if (isObject(property) && properties[name] === undefined) properties[name] = property;
      }
    }
  }

  let requiredIntersection: string[] | undefined;
  for (const branch of branches) {
    const branchRequired = Array.isArray(branch.required)
      ? branch.required.filter((item): item is string => typeof item === 'string')
      : [];
    if (requiredIntersection === undefined) requiredIntersection = [...new Set(branchRequired)];
    else requiredIntersection = requiredIntersection.filter((item) => branchRequired.includes(item));
  }
  const baseRequired = Array.isArray(obj.required)
    ? obj.required.filter((item): item is string => typeof item === 'string')
    : [];
  const required = [...new Set([...baseRequired, ...(requiredIntersection ?? [])])].sort();

  let additionalProperties: unknown;
  if (hasKey(obj, 'additionalProperties')) additionalProperties = obj.additionalProperties;
  const everyBranchSets = branches.length > 0 &&
    branches.every((branch) => hasKey(branch, 'additionalProperties'));
  if (everyBranchSets) {
    const values = branches.map((branch) => branch.additionalProperties);
    const sameValue = values.every((value) => JSON.stringify(value) === JSON.stringify(values[0]));
    if (sameValue && (values[0] === false || additionalProperties === undefined)) {
      additionalProperties = values[0];
    }
  }

  let type: unknown = obj.type;
  if (type === undefined) {
    const branchTypes = [...new Set(branches.map((branch) => branch.type).filter((item) => item !== undefined))];
    if (branchTypes.length === 1) type = branchTypes[0];
    else if (Object.keys(properties).length > 0 || branches.some((branch) => branch.type === 'object')) {
      type = 'object';
    } else if (branchTypes.length > 0) type = branchTypes[0];
  }

  const descriptionParts: string[] = [];
  const baseDescription = normalizeText(obj.description);
  if (baseDescription.length > 0) descriptionParts.push(baseDescription);
  const alternatives = branches.map((branch) => summarizeAlternative(branch)).filter((item) => item.length > 0);
  if (alternatives.length > 0) descriptionParts.push(`one of: ${alternatives.join('; ')}`);

  const merged: JsonObject = {};
  if (type !== undefined) merged.type = type;
  if (descriptionParts.length > 0) merged.description = descriptionParts.join('\n\n');
  if (Object.keys(properties).length > 0) merged.properties = properties;
  if (required.length > 0) merged.required = required;
  if (additionalProperties !== undefined) merged.additionalProperties = additionalProperties;
  return merged;
}

/**
 * Collapse `allOf`/`oneOf`/`anyOf` into a single object schema, recursively,
 * and emit the canonical keyword subset (design › Flattening and inlining).
 */
function flattenSchema(schema: unknown, contractPath: string): unknown {
  if (!isObject(schema)) return schema;
  let base: JsonObject;
  if (Array.isArray(schema.allOf)) base = mergeAllOf(schema, contractPath);
  else if (Array.isArray(schema.oneOf) || Array.isArray(schema.anyOf)) base = mergeAlternatives(schema, contractPath);
  else base = { ...schema };
  delete base.allOf;
  delete base.oneOf;
  delete base.anyOf;

  if (isObject(base.properties)) {
    const properties: JsonObject = {};
    for (const [name, property] of Object.entries(base.properties)) {
      properties[name] = flattenSchema(property, contractPath);
    }
    base.properties = properties;
  }
  if (base.items !== undefined) {
    base.items = Array.isArray(base.items)
      ? base.items.map((item) => flattenSchema(item, contractPath))
      : flattenSchema(base.items, contractPath);
  }
  if (isObject(base.additionalProperties)) {
    base.additionalProperties = flattenSchema(base.additionalProperties, contractPath);
  }
  return normalizeSchema(base);
}

/** Resolve a parameter object (following `$ref` chains) without touching its schema tree. */
function resolveParameterObject(
  doc: OpenApiDocument,
  value: unknown,
  contractPath: string,
  seen: readonly string[] = [],
): JsonObject {
  if (!isObject(value)) throw new Error(`Invalid parameter entry in ${contractPath}`);
  const ref = value.$ref;
  if (typeof ref === 'string') {
    if (seen.includes(ref)) throw new Error(`Circular parameter $ref "${ref}" in ${contractPath}`);
    const resolved = getLocalRef(doc, ref, contractPath);
    const parameter = resolveParameterObject(doc, resolved, contractPath, [...seen, ref]);
    const siblings = Object.entries(value).filter(([key]) => key !== '$ref');
    if (siblings.length > 0) {
      return { ...parameter, ...Object.fromEntries(siblings) };
    }
    return parameter;
  }
  return value;
}

/** Resolve a request-body object (following `$ref` chains) without touching its schema tree. */
function resolveRequestBodyObject(
  doc: OpenApiDocument,
  value: unknown,
  contractPath: string,
  seen: readonly string[] = [],
): JsonObject {
  if (!isObject(value)) throw new Error(`Invalid requestBody entry in ${contractPath}`);
  const ref = value.$ref;
  if (typeof ref === 'string') {
    if (seen.includes(ref)) throw new Error(`Circular requestBody $ref "${ref}" in ${contractPath}`);
    const resolved = getLocalRef(doc, ref, contractPath);
    const body = resolveRequestBodyObject(doc, resolved, contractPath, [...seen, ref]);
    const siblings = Object.entries(value).filter(([key]) => key !== '$ref');
    if (siblings.length > 0) {
      return { ...body, ...Object.fromEntries(siblings) };
    }
    return body;
  }
  return value;
}

interface ResolvedParameter {
  readonly name: string;
  readonly in: 'path' | 'query';
  readonly required: boolean;
  readonly description: string;
  readonly schema: JsonObject;
}

interface ResolvedOperation {
  readonly entry: AllowlistEntry;
  readonly allowlist: TargetAllowlist;
  readonly path: string;
  readonly method: string;
  readonly operationId: string;
  readonly toolName: string;
  readonly summary: string;
  readonly description: string;
  readonly parameters: readonly ResolvedParameter[];
  readonly requestBody?: JsonObject;
  readonly requestBodySchema?: JsonObject;
}

function entryError(allowlist: TargetAllowlist, entry: AllowlistEntry, reason: string): Error {
  return new Error(
    `Allowlist entry ${JSON.stringify(entry)} for target "${allowlist.targetName}" ` +
      `in ${allowlist.contractPath}: ${reason}`,
  );
}

function matchEntry(
  contract: OpenApiDocument,
  allowlist: TargetAllowlist,
  entry: AllowlistEntry,
): {
  path: string;
  method: string;
  operationId: string;
  operation: JsonObject;
  pathItem: JsonObject;
} {
  const paths = contract.paths;
  if (!isObject(paths)) throw entryError(allowlist, entry, 'contract has no paths object');
  const hasOperationId = typeof entry.operationId === 'string' && entry.operationId.length > 0;
  const hasMethodPath = typeof entry.method === 'string' && typeof entry.path === 'string';
  if (hasOperationId === hasMethodPath) {
    throw entryError(allowlist, entry, 'exactly one of operationId or (method + path) is required');
  }
  if (hasOperationId) {
    const matches: Array<{ path: string; method: string; operation: JsonObject; pathItem: JsonObject }> = [];
    for (const pathKey of Object.keys(paths).sort()) {
      const pathItem = paths[pathKey];
      if (!isObject(pathItem)) continue;
      for (const method of HTTP_METHODS) {
        const operation = pathItem[method];
        if (isObject(operation) && operation.operationId === entry.operationId) {
          matches.push({ path: pathKey, method, operation, pathItem });
        }
      }
    }
    if (matches.length === 0) {
      throw entryError(allowlist, entry, `operationId "${entry.operationId}" is not present in the contract`);
    }
    if (matches.length > 1) {
      throw entryError(
        allowlist,
        entry,
        `operationId "${entry.operationId}" matched ${matches.length} operations`,
      );
    }
    const match = matches[0];
    const operationId = typeof match.operation.operationId === 'string'
      ? match.operation.operationId
      : entry.operationId ?? '';
    return { ...match, operationId };
  }
  const entryPath = entry.path ?? '';
  const entryMethod = (entry.method ?? '').toLowerCase();
  const pathItem = paths[entryPath];
  if (!isObject(pathItem)) {
    throw entryError(allowlist, entry, `path "${entryPath}" not found in contract`);
  }
  const operation = pathItem[entryMethod];
  if (!isObject(operation)) {
    throw entryError(allowlist, entry, `method ${entryMethod.toUpperCase()} not found for path "${entryPath}"`);
  }
  const operationId = typeof operation.operationId === 'string' ? operation.operationId : '';
  if (operationId.length === 0 && (typeof entry.toolName !== 'string' || entry.toolName.length === 0)) {
    throw entryError(allowlist, entry, 'operation has no operationId and the entry has no toolName');
  }
  return { path: entryPath, method: entryMethod, operationId, operation, pathItem };
}

function paramKey(parameter: JsonObject): string {
  return `${String(parameter.in ?? '')}:${String(parameter.name ?? '')}`;
}

function collectParameters(
  contract: OpenApiDocument,
  allowlist: TargetAllowlist,
  entry: AllowlistEntry,
  pathItem: JsonObject,
  operation: JsonObject,
): JsonObject[] {
  const merged = new Map<string, JsonObject>();
  const sources: unknown[] = [];
  if (Array.isArray(pathItem.parameters)) sources.push(...pathItem.parameters);
  if (Array.isArray(operation.parameters)) sources.push(...operation.parameters);
  for (const raw of sources) {
    const parameter = resolveParameterObject(contract, raw, allowlist.contractPath);
    if (typeof parameter.name !== 'string' || typeof parameter.in !== 'string') {
      throw entryError(allowlist, entry, 'contract has a parameter without name or in');
    }
    merged.set(paramKey(parameter), parameter);
  }
  const available = [...merged.values()].filter(
    (parameter) => parameter.in === 'path' || parameter.in === 'query',
  );
  if (entry.parameters !== undefined) {
    const byName = new Map(available.map((parameter) => [String(parameter.name), parameter]));
    const selected: JsonObject[] = [];
    for (const name of entry.parameters) {
      const parameter = byName.get(name);
      if (parameter === undefined) {
        throw entryError(
          allowlist,
          entry,
          `parameter "${name}" is not a path or query parameter of the operation`,
        );
      }
      selected.push(parameter);
    }
    return selected;
  }
  return available;
}

function resolveOperationsInternal(
  contract: OpenApiDocument,
  allowlist: TargetAllowlist,
): ResolvedOperation[] {
  const inlineContext: InlineContext = {
    contract,
    contractPath: allowlist.contractPath,
    cache: new Map<string, unknown>(),
  };
  const resolved: ResolvedOperation[] = [];
  for (const entry of allowlist.operations) {
    const match = matchEntry(contract, allowlist, entry);
    const toolName = typeof entry.toolName === 'string' && entry.toolName.length > 0
      ? entry.toolName
      : match.operationId;
    if (toolName.length === 0) throw entryError(allowlist, entry, 'no tool name could be resolved');
    const parameterObjects = collectParameters(contract, allowlist, entry, match.pathItem, match.operation);
    const parameters: ResolvedParameter[] = [];
    for (const parameter of parameterObjects) {
      const paramIn = parameter.in === 'path' ? 'path' : 'query';
      const rawSchema = isObject(parameter.schema) ? parameter.schema : { type: 'string' };
      const inlined = inlineValue(rawSchema, inlineContext);
      const flattened = isObject(inlined) ? flattenSchema(inlined, allowlist.contractPath) : rawSchema;
      const schema = isObject(flattened) ? flattened : rawSchema;
      const description = normalizeText(parameter.description ?? schema.description);
      parameters.push({
        name: String(parameter.name),
        in: paramIn,
        required: paramIn === 'path' || parameter.required === true,
        description,
        schema,
      });
    }
    parameters.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : a.in < b.in ? -1 : a.in > b.in ? 1 : 0));

    let requestBody: JsonObject | undefined;
    let requestBodySchema: JsonObject | undefined;
    if (match.operation.requestBody !== undefined) {
      const body = resolveRequestBodyObject(contract, match.operation.requestBody, allowlist.contractPath);
      const content = body.content;
      if (isObject(content)) {
        const mediaTypes = Object.keys(content).sort();
        const mediaType = mediaTypes.includes('application/json') ? 'application/json' : mediaTypes[0];
        const media = mediaType !== undefined ? content[mediaType] : undefined;
        if (isObject(media) && media.schema !== undefined) {
          const inlined = inlineValue(media.schema, inlineContext);
          const flattened = isObject(inlined) ? flattenSchema(inlined, allowlist.contractPath) : inlined;
          if (isObject(flattened)) {
            requestBodySchema = flattened;
            requestBody = {
              ...(body.required === true ? { required: true } : {}),
              content: { 'application/json': { schema: cloneJson(flattened) } },
            };
          } else {
            requestBody = {
              ...(body.required === true ? { required: true } : {}),
              content: { 'application/json': { schema: cloneJson(inlined) } },
            };
          }
        }
      }
    }

    resolved.push({
      entry,
      allowlist,
      path: match.path,
      method: match.method,
      operationId: match.operationId,
      toolName,
      summary: normalizeText(match.operation.summary),
      description: normalizeText(match.operation.description),
      parameters,
      requestBody,
      requestBodySchema,
    });
  }
  return resolved;
}

/** Resolve the allowlist entries against the contract (exported for harness tests). */
export function resolveOperations(
  contract: OpenApiDocument,
  allowlist: TargetAllowlist,
): readonly AllowlistEntry[] {
  return resolveOperationsInternal(contract, allowlist).map((resolved) => resolved.entry);
}

/** Project a flattened schema to the top-level parameter property keywords. */
function parameterPropertySchema(parameter: ResolvedParameter): JsonObject {
  const schema = parameter.schema;
  const schemaDescription = normalizeText(schema.description);
  const description = parameter.description.length > 0 ? parameter.description : schemaDescription;
  const property: JsonObject = {};
  for (const key of PARAMETER_SCHEMA_KEYS) {
    if (key === 'description') {
      if (description.length > 0) property.description = description;
    } else if (hasKey(schema, key)) {
      property[key] = cloneJson(schema[key]);
    }
  }
  return property;
}

/** Project a flattened parameter schema for the emitted OpenAPI parameter. */
function parameterOpenApiSchema(parameter: ResolvedParameter): JsonObject {
  const schema = parameterPropertySchema(parameter);
  delete schema.description;
  return orderSchemaKeys(schema, PARAMETER_SCHEMA_KEYS);
}

function buildInputSchema(resolved: ResolvedOperation): JsonObject {
  const properties: Record<string, unknown> = {};
  for (const parameter of resolved.parameters) {
    properties[parameter.name] = parameterPropertySchema(parameter);
  }
  const required: string[] = [];
  for (const parameter of resolved.parameters) {
    if (parameter.required) required.push(parameter.name);
  }
  const bodySchema = resolved.requestBodySchema;
  let additionalProperties: unknown;
  if (isObject(bodySchema)) {
    if (isObject(bodySchema.properties)) {
      for (const [name, propertySchema] of Object.entries(bodySchema.properties)) {
        properties[name] = cloneJson(propertySchema);
      }
    }
    if (Array.isArray(bodySchema.required)) {
      for (const name of bodySchema.required) {
        if (typeof name === 'string' && !required.includes(name)) required.push(name);
      }
    }
    if (bodySchema.additionalProperties !== undefined) {
      additionalProperties = cloneJson(bodySchema.additionalProperties);
    }
  }
  if (resolved.entry.closeInputSchema === true) additionalProperties = false;
  required.sort();
  const sortedProperties: JsonObject = {};
  for (const name of Object.keys(properties).sort()) sortedProperties[name] = properties[name];
  return {
    type: 'object',
    properties: sortedProperties,
    ...(required.length > 0 ? { required } : {}),
    ...(additionalProperties !== undefined ? { additionalProperties } : {}),
  };
}

function buildDocument(
  resolvedList: readonly ResolvedOperation[],
  serversUrl: string,
  targetName: string,
): JsonObject {
  const paths: Record<string, Record<string, unknown>> = {};
  for (const resolved of resolvedList) {
    const pathItem = paths[resolved.path] ?? {};
    const description = composeToolDescription(
      resolved.summary,
      resolved.description,
      resolved.entry.description,
    );
    const operation: JsonObject = { operationId: resolved.toolName };
    if (resolved.summary.length > 0) operation.summary = resolved.summary;
    operation.description = description;
    if (resolved.parameters.length > 0) {
      operation.parameters = resolved.parameters.map((parameter) => ({
        name: parameter.name,
        in: parameter.in,
        ...(parameter.description.length > 0 ? { description: parameter.description } : {}),
        ...(parameter.required ? { required: true } : {}),
        schema: parameterOpenApiSchema(parameter),
      }));
    }
    if (resolved.requestBody !== undefined) operation.requestBody = cloneJson(resolved.requestBody);
    operation.responses = { '200': { description: 'ok' } };
    pathItem[resolved.method] = operation;
    paths[resolved.path] = pathItem;
  }
  const sortedPaths: JsonObject = {};
  for (const pathKey of Object.keys(paths).sort()) {
    const methodItem: JsonObject = {};
    for (const method of Object.keys(paths[pathKey]).sort()) {
      methodItem[method] = paths[pathKey][method];
    }
    sortedPaths[pathKey] = methodItem;
  }
  return {
    openapi: '3.1.0',
    info: { title: `Galaxy gateway target: ${targetName}`, version: '1' },
    servers: [{ url: serversUrl }],
    paths: sortedPaths,
  };
}

/** Build one target spec from its parsed contract, allowlist and endpoint URL. */
export function buildTargetSpec(input: TargetSpecInput): GeneratedTargetSpec {
  const { allowlist, contract, serversUrl } = input;
  const overrides = input.descriptorOverrides ?? {};
  const resolvedList = resolveOperationsInternal(contract, allowlist);
  const document = buildDocument(resolvedList, serversUrl, allowlist.targetName);
  const inlinePayload = JSON.stringify(document);
  const inlinePayloadBytes = Buffer.byteLength(inlinePayload, 'utf8');
  const tools: GeneratedTool[] = resolvedList.map((resolved) => {
    const override = overrides[resolved.toolName];
    const inputSchema = override !== undefined && override.inputSchema !== undefined
      ? cloneJson(override.inputSchema)
      : buildInputSchema(resolved);
    return {
      toolName: resolved.toolName,
      operationId: resolved.toolName,
      sourceOperationId: resolved.operationId,
      method: resolved.method.toUpperCase(),
      path: resolved.path,
      description: composeToolDescription(resolved.summary, resolved.description, resolved.entry.description),
      inputSchema,
      ...(override?.sideEffecting !== undefined ? { sideEffecting: override.sideEffecting } : {}),
      ...(override?.requiresUserConfirmation !== undefined
        ? { requiresUserConfirmation: override.requiresUserConfirmation }
        : {}),
    };
  });
  return {
    targetName: allowlist.targetName,
    component: allowlist.component,
    contractPath: allowlist.contractPath,
    document,
    inlinePayload,
    inlinePayloadBytes,
    tools,
  };
}

/** Build every target spec; throws on duplicate tool names across targets. */
export function buildTargetSpecs(inputs: readonly TargetSpecInput[]): GeneratedTargetSpec[] {
  const seenTools = new Map<string, string>();
  const specs: GeneratedTargetSpec[] = [];
  for (const input of inputs) {
    const spec = buildTargetSpec(input);
    for (const tool of spec.tools) {
      const existing = seenTools.get(tool.toolName);
      if (existing !== undefined) {
        throw new Error(
          `Duplicate tool name "${tool.toolName}" across gateway targets "${existing}" and "${spec.targetName}"`,
        );
      }
      seenTools.set(tool.toolName, spec.targetName);
    }
    specs.push(spec);
  }
  return specs;
}
