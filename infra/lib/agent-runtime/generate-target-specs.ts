/**
 * Gateway target-spec generator CLI (`add-agent-runtime-and-mcp-gateway`, task 1.3).
 *
 * Usage:
 *   npx tsx infra/lib/agent-runtime/generate-target-specs.ts \
 *     [--out <dir>] [--servers-url <url>] [--manifest <path>] [--json]
 *
 * - Default mode reads `DEFAULT_TARGET_ALLOWLISTS` and the consumed contracts
 *   under `contracts/openapi/` (relative to the current directory) and writes
 *   one `<targetName>.openapi.json` per target when `--out` is given.
 * - `--manifest <path>` loads a component tool manifest (`gatewayTarget`,
 *   `tools[]`) as allowlist configuration: `backingOperation` becomes the
 *   contract operationId, `name` becomes the tool name, and `inputSchema`,
 *   `sideEffecting` and `requiresUserConfirmation` populate the descriptor
 *   view. The contract is `contracts/openapi/<gatewayTarget>.yaml`.
 * - `--servers-url <url>` sets the emitted `servers[0].url`; `{component}` is
 *   substituted with the target's component name. Default:
 *   `https://{component}.api.galaxy.invalid`.
 * - `--json` prints only the JSON summary (targets with document, inline
 *   payload, byte size and tools/descriptors) on stdout.
 *
 * Exits 0 on success, 1 on a generation/validation error (for example an
 * allowlisted operation missing from the contract, naming the entry and the
 * contract path), 2 on bad arguments.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';
import {
  DEFAULT_TARGET_ALLOWLISTS,
  type AllowlistEntry,
  type TargetAllowlist,
} from './allowlists';
import {
  INLINE_PAYLOAD_LIMIT_BYTES,
  buildTargetSpecs,
  parseContractYaml,
  type DescriptorOverrides,
  type JsonObject,
  type OpenApiDocument,
  type TargetSpecInput,
} from './gateway-spec';

const DEFAULT_SERVERS_URL = 'https://{component}.api.galaxy.invalid';

interface CliOptions {
  outDir?: string;
  serversUrl: string;
  manifestPath?: string;
  json: boolean;
  help: boolean;
}

interface ManifestTool {
  name: string;
  backingOperation: string;
  inputSchema?: JsonObject;
  sideEffecting?: boolean;
  requiresUserConfirmation?: boolean;
}

interface ToolManifest {
  gatewayTarget?: string;
  tools: ManifestTool[];
}

const USAGE = [
  'Usage: npx tsx infra/lib/agent-runtime/generate-target-specs.ts [options]',
  '',
  'Options:',
  '  --out <dir>          Write each target document as <dir>/<targetName>.openapi.json',
  '  --servers-url <url>  Emitted servers[0].url ({component} is substituted; default: ' +
    DEFAULT_SERVERS_URL + ')',
  '  --manifest <path>    Load a component tool manifest as allowlist configuration',
  '  --json               Print only the JSON summary on stdout',
  '  --help               Print this help',
].join('\n');

class UsageError extends Error {}

function parseArgs(argv: readonly string[]): CliOptions {
  const options: CliOptions = { serversUrl: DEFAULT_SERVERS_URL, json: false, help: false };
  const seen = new Set<string>();
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') {
      options.help = true;
      continue;
    }
    if (arg === '--json') {
      options.json = true;
      continue;
    }
    if (arg === '--out' || arg === '--servers-url' || arg === '--manifest') {
      if (seen.has(arg)) throw new UsageError(`Option ${arg} given more than once`);
      seen.add(arg);
      const value = argv[i + 1];
      if (value === undefined || value.startsWith('--')) {
        throw new UsageError(`Option ${arg} requires a value`);
      }
      i += 1;
      if (arg === '--out') options.outDir = value;
      else if (arg === '--servers-url') options.serversUrl = value;
      else options.manifestPath = value;
      continue;
    }
    throw new UsageError(`Unknown argument: ${arg}`);
  }
  return options;
}

function readContract(contractPath: string): OpenApiDocument {
  const text = fs.readFileSync(contractPath, 'utf8');
  return parseContractYaml(text, contractPath);
}

function readManifest(manifestPath: string): { allowlist: TargetAllowlist; overrides: Record<string, DescriptorOverrides> } {
  const raw = JSON.parse(fs.readFileSync(manifestPath, 'utf8')) as unknown;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error(`Manifest ${manifestPath} is not a JSON object`);
  }
  const manifest = raw as ToolManifest;
  const tools = manifest.tools;
  if (!Array.isArray(tools) || tools.length === 0) {
    throw new Error(`Manifest ${manifestPath} has no tools[]`);
  }
  const targetName = typeof manifest.gatewayTarget === 'string' && manifest.gatewayTarget.length > 0
    ? manifest.gatewayTarget
    : path.basename(manifestPath, path.extname(manifestPath));
  const operations: AllowlistEntry[] = [];
  const overrides: Record<string, DescriptorOverrides> = {};
  for (const tool of tools) {
    if (typeof tool.name !== 'string' || tool.name.length === 0 ||
        typeof tool.backingOperation !== 'string' || tool.backingOperation.length === 0) {
      throw new Error(`Manifest ${manifestPath} has a tool without name or backingOperation`);
    }
    operations.push({ operationId: tool.backingOperation, toolName: tool.name });
    const override: DescriptorOverrides = {};
    if (tool.inputSchema !== undefined) {
      Object.assign(override, { inputSchema: tool.inputSchema });
    }
    if (typeof tool.sideEffecting === 'boolean') Object.assign(override, { sideEffecting: tool.sideEffecting });
    if (typeof tool.requiresUserConfirmation === 'boolean') {
      Object.assign(override, { requiresUserConfirmation: tool.requiresUserConfirmation });
    }
    overrides[tool.name] = override;
  }
  return {
    allowlist: {
      targetName,
      component: targetName,
      contractPath: `contracts/openapi/${targetName}.yaml`,
      operations,
    },
    overrides,
  };
}

function serversUrlFor(template: string, component: string): string {
  return template.split('{component}').join(component);
}

function buildInputs(options: CliOptions): TargetSpecInput[] {
  if (options.manifestPath !== undefined) {
    const { allowlist, overrides } = readManifest(options.manifestPath);
    return [
      {
        allowlist,
        contract: readContract(allowlist.contractPath),
        serversUrl: serversUrlFor(options.serversUrl, allowlist.component),
        descriptorOverrides: overrides,
      },
    ];
  }
  return DEFAULT_TARGET_ALLOWLISTS.map((allowlist) => ({
    allowlist,
    contract: readContract(allowlist.contractPath),
    serversUrl: serversUrlFor(options.serversUrl, allowlist.component),
  }));
}

function main(argv: readonly string[]): number {
  let options: CliOptions;
  try {
    options = parseArgs(argv);
  } catch (error) {
    process.stderr.write(`${(error as Error).message}\n\n${USAGE}\n`);
    return 2;
  }
  if (options.help) {
    process.stdout.write(`${USAGE}\n`);
    return 0;
  }
  try {
    const specs = buildTargetSpecs(buildInputs(options));
    const outDir = options.outDir;
    if (outDir !== undefined) {
      fs.mkdirSync(outDir, { recursive: true });
    }
    const targets = specs.map((spec) => {
      const outFile = outDir !== undefined
        ? path.join(outDir, `${spec.targetName}.openapi.json`)
        : null;
      if (outFile !== null) {
        fs.writeFileSync(outFile, `${JSON.stringify(spec.document, null, 2)}\n`, 'utf8');
      }
      return {
        targetName: spec.targetName,
        component: spec.component,
        contractPath: spec.contractPath,
        outFile,
        inlinePayload: spec.inlinePayload,
        inlinePayloadBytes: spec.inlinePayloadBytes,
        inlinePayloadLimitBytes: INLINE_PAYLOAD_LIMIT_BYTES,
        document: spec.document,
        tools: spec.tools,
      };
    });
    if (options.json) {
      process.stdout.write(`${JSON.stringify({ targets })}\n`);
      return 0;
    }
    for (const target of targets) {
      const written = target.outFile !== null ? `wrote ${target.outFile} ` : '';
      const count = target.tools.length;
      process.stdout.write(
        `${target.targetName}: ${written}(${count} tool${count === 1 ? '' : 's'}, ` +
          `inline payload ${target.inlinePayloadBytes} bytes, limit ${INLINE_PAYLOAD_LIMIT_BYTES} bytes)\n`,
      );
    }
    return 0;
  } catch (error) {
    process.stderr.write(`generate-target-specs: ${(error as Error).message}\n`);
    return 1;
  }
}

if (require.main === module) {
  process.exitCode = main(process.argv.slice(2));
}

export { main };
