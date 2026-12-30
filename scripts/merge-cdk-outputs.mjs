#!/usr/bin/env node
/**
 * merge-cdk-outputs.mjs — refresh infra/cdk-outputs.dev.json from CloudFormation.
 *
 * Why this exists: `cdk deploy <stack> --outputs-file …` OVERWRITES the whole
 * outputs file with only the deployed stack's outputs, which would wipe the
 * other stacks' entries when deploying a single stack. Instead we deploy
 * WITHOUT --outputs-file and refresh the file here, reading each stack's
 * CURRENT outputs straight from CloudFormation. This keeps the file in sync
 * with reality and automatically reflects outputs that were ADDED (e.g.
 * Galaxy-dev-ComponentIdentities) or REMOVED (e.g. the ProductCatalog
 * M2MClientId output dropped by ADR-0004).
 *
 * Usage:
 *   node scripts/merge-cdk-outputs.mjs                 # refresh all Galaxy-dev-* stacks
 *   node scripts/merge-cdk-outputs.mjs Galaxy-dev-EventHub Galaxy-dev-ProductCatalog
 *
 * Stacks named on the command line are refreshed from CloudFormation; any
 * other stack already present in the file is preserved untouched. A stack
 * named on the command line that CloudFormation does not know about is an
 * error (it has not been deployed).
 *
 * Env: AWS_PROFILE (default aws-toolkit), AWS_REGION (default us-east-2).
 */
import { execFile } from 'node:child_process';
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import path from 'node:path';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const execFileP = promisify(execFile);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUTPUTS_FILE = path.join(ROOT, 'infra', 'cdk-outputs.dev.json');
const PROFILE = process.env.AWS_PROFILE ?? 'aws-toolkit';
const REGION = process.env.AWS_REGION ?? 'us-east-2';
const STACK_PREFIX = 'Galaxy-dev-';

async function aws(args) {
  const { stdout } = await execFileP('aws', args, {
    encoding: 'utf8',
    env: { ...process.env, AWS_PROFILE: PROFILE },
    maxBuffer: 16 * 1024 * 1024,
  });
  return stdout;
}

/**
 * Every stack in the account with its outputs, in one DescribeStacks call
 * (instead of one `describe-stacks --stack-name` per stack). The JMESPath query
 * keeps TemplateBody out of the payload.
 */
async function describeAllStacks() {
  const raw = await aws([
    'cloudformation',
    'describe-stacks',
    '--region',
    REGION,
    '--query',
    'Stacks[*].{StackName:StackName,Outputs:Outputs}',
    '--output',
    'json',
  ]);
  const list = JSON.parse(raw);
  return Array.isArray(list) ? list : [];
}

function outputsMap(outputs) {
  const map = {};
  for (const o of outputs ?? []) map[o.OutputKey] = o.OutputValue;
  return map;
}

async function main() {
  const argv = process.argv.slice(2);
  const stacks = await describeAllStacks();
  const byName = new Map(stacks.map((s) => [s.StackName, outputsMap(s.Outputs)]));
  const galaxyStacks = stacks
    .map((s) => s.StackName)
    .filter((name) => name.startsWith(STACK_PREFIX));

  let targets;
  if (argv.length > 0) {
    targets = argv;
    // Confirm every named stack is deployed before touching the file (a
    // named-but-missing stack means it was never deployed — fail loudly rather
    // than drop the entry). Checked through the single description above.
    const known = new Set(galaxyStacks);
    for (const stack of targets) {
      if (!known.has(stack)) {
        console.error(`stack '${stack}' is not deployed in ${REGION} — refusing to merge.`);
        process.exit(1);
      }
    }
  } else {
    targets = galaxyStacks;
  }
  if (targets.length === 0) {
    console.error(`no ${STACK_PREFIX}* stacks found in ${REGION} — nothing to merge.`);
    process.exit(1);
  }

  // Load the existing file (or start empty).
  let file = {};
  if (existsSync(OUTPUTS_FILE)) {
    try {
      file = JSON.parse(readFileSync(OUTPUTS_FILE, 'utf8'));
    } catch (err) {
      console.error(`existing ${OUTPUTS_FILE} is not valid JSON: ${err.message}`);
      process.exit(1);
    }
  }

  for (const stack of targets) {
    const outputs = byName.get(stack) ?? {};
    file[stack] = outputs;
    console.log(`refreshed ${stack} (${Object.keys(outputs).length} outputs)`);
  }

  writeFileSync(OUTPUTS_FILE, JSON.stringify(file, null, 2) + '\n');
  console.log(`wrote ${OUTPUTS_FILE} (${Object.keys(file).length} stacks)`);
}

await main();
