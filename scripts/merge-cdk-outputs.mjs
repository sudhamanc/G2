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
import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUTPUTS_FILE = path.join(ROOT, 'infra', 'cdk-outputs.dev.json');
const PROFILE = process.env.AWS_PROFILE ?? 'aws-toolkit';
const REGION = process.env.AWS_REGION ?? 'us-east-2';
const STACK_PREFIX = 'Galaxy-dev-';

function aws(args) {
  return execFileSync('aws', args, {
    encoding: 'utf8',
    env: { ...process.env, AWS_PROFILE: PROFILE },
    maxBuffer: 16 * 1024 * 1024,
  });
}

/** All Galaxy-dev-* stack names currently in the account (any status). */
function listGalaxyStacks() {
  const raw = aws([
    'cloudformation', 'describe-stacks',
    '--region', REGION,
    '--query', `Stacks[?starts_with(StackName, \`${STACK_PREFIX}\`)].StackName`,
    '--output', 'json',
  ]);
  return JSON.parse(raw);
}

/** The current Outputs of one stack as a {Key: Value} object. */
function stackOutputs(stackName) {
  const raw = aws([
    'cloudformation', 'describe-stacks',
    '--stack-name', stackName,
    '--region', REGION,
    '--query', 'Stacks[0].Outputs',
    '--output', 'json',
  ]);
  const outputs = JSON.parse(raw);
  const map = {};
  for (const o of outputs ?? []) map[o.OutputKey] = o.OutputValue;
  return map;
}

function main() {
  const argv = process.argv.slice(2);
  let targets;
  if (argv.length > 0) {
    targets = argv;
  } else {
    targets = listGalaxyStacks();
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

  // Confirm every named stack is deployed before touching the file (a
  // named-but-missing stack means it was never deployed — fail loudly rather
  // than drop the entry). Listed once, not per stack.
  const known = listGalaxyStacks();
  for (const stack of targets) {
    if (!known.includes(stack)) {
      console.error(`stack '${stack}' is not deployed in ${REGION} — refusing to merge.`);
      process.exit(1);
    }
  }

  for (const stack of targets) {
    file[stack] = stackOutputs(stack);
    console.log(`refreshed ${stack} (${Object.keys(file[stack]).length} outputs)`);
  }

  writeFileSync(OUTPUTS_FILE, JSON.stringify(file, null, 2) + '\n');
  console.log(`wrote ${OUTPUTS_FILE} (${Object.keys(file).length} stacks)`);
}

main();