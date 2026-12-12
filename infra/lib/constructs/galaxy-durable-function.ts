import * as lambda from 'aws-cdk-lib/aws-lambda';
import type { Construct } from 'constructs';
import { GalaxyPythonFunction, type GalaxyPythonFunctionProps } from './galaxy-python-function';

/**
 * The Galaxy durable-function construct (add-orchestration task 7.2;
 * ADR-0020; the repository's FIRST Lambda Durable Functions use).
 *
 * Wraps {@link GalaxyPythonFunction} with the two durable-function
 * conventions from AGENTS.md §8.3 and the durable IaC doc
 * (docs.aws.amazon.com/lambda/latest/dg/durable-getting-started-iac.html):
 *
 *  1. **Durable execution enabled at creation** — `durableConfig` is set on
 *     the function as it is created (it can only be enabled at creation; a
 *     later addition would require a resource replacement, which the AWS docs
 *     forbid while an explicit `functionName` is set). The execution role
 *     carries the AWS-managed `AWSLambdaBasicDurableExecutionRolePolicy`
 *     (the checkpoint permissions) instead of the standard basic policy.
 *  2. **Published version + `live` alias** — durable invocations require a
 *     QUALIFIED ARN (unqualified fails). The construct publishes the current
 *     version and aliases it `live` (the Galaxy convention, AGENTS.md §8.3);
 *     {@link GalaxyDurableFunction.aliasArn} is the ARN coordinators/sweepers
 *     invoke (`InvocationType='Event'`, `DurableExecutionName` = the
 *     idempotency key) and the ARN the rollover self-invoke targets.
 *
 * The execution role's OTHER grants are the owning stack's responsibility
 * (design › Security and IAM): the plan-item function gets `dsql:DbConnect`,
 * the scoped M2M secret read and `lambda:InvokeFunction` on its OWN alias
 * (the rollover self-invoke) — and deliberately NO
 * `lambda:SendDurableExecutionCallback*` (it is the waiter; the hub and the
 * coordinator complete its waits).
 *
 * Note on `functionName`: an explicit `functionName` is safe here because the
 * function is CREATED with its durable config (the AWS docs' replacement
 * caveat applies only to ADDING durability to an existing function). The
 * orchestration plan-item function pins an explicit name so the
 * IntegrationHub stack can build its TM-ORCH-03 grant as a deterministic ARN
 * (board m-0751 precedent — a cross-stack token reference would close a CFN
 * cycle).
 */
export interface GalaxyDurableFunctionProps extends GalaxyPythonFunctionProps {
  /**
   * The durable configuration (execution timeout + history retention).
   * Required — a {@link GalaxyDurableFunction} without it is a plain function
   * with a misleading alias.
   */
  readonly durableConfig: lambda.DurableConfig;
  /**
   * The alias name published over the current version. Default `live` (the
   * Galaxy convention — AGENTS.md §8.3: invocations use the qualified alias
   * ARN).
   */
  readonly aliasName?: string;
}

export class GalaxyDurableFunction extends GalaxyPythonFunction {
  /** The `live` alias over the published current version. */
  public readonly alias: lambda.Alias;
  /**
   * The qualified alias ARN — the ARN durable invocations and the rollover
   * self-invoke target (unqualified ARNs fail for durable functions).
   */
  public readonly aliasArn: string;

  constructor(scope: Construct, id: string, props: GalaxyDurableFunctionProps) {
    super(scope, id, props);

    // Publish the current version + alias it (the `live` convention). The
    // version is published lazily by addAlias (currentVersion); every
    // property change re-publishes on the next synth. (The `component` tag
    // is applied by the GalaxyPythonFunction base constructor.)
    this.alias = this.addAlias(props.aliasName ?? 'live');
    this.aliasArn = this.alias.functionArn;
  }
}