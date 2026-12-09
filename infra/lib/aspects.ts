import { IAspect, ITaggable, Stack, TagManager, Token } from 'aws-cdk-lib';
import type { IConstruct } from 'constructs';

/**
 * Synth-time region confinement guard (AGENTS.md §7).
 *
 * Fails synth — before any resource is created — when a stack's region is
 * `undefined`, an unresolved token (environment-agnostic stack) or anything
 * other than the allowed Region. The error names the offending stack path and
 * its region.
 *
 * Add once per app: `Aspects.of(app).add(new RegionConfinementCheck('us-east-2'))`.
 */
export class RegionConfinementCheck implements IAspect {
  constructor(private readonly allowedRegion: string) {}

  visit(node: IConstruct): void {
    if (!Stack.isStack(node)) {
      return;
    }
    const region: string | undefined = node.region;
    if (region === undefined || Token.isUnresolved(region) || region !== this.allowedRegion) {
      throw new Error(
        `Region confinement violation: stack '${node.node.path}' targets region ` +
          `'${region ?? '<environment-agnostic>'}'; only '${this.allowedRegion}' is allowed (AGENTS.md §7).`,
      );
    }
  }
}

/**
 * Synth-time required-tags guard (galaxy-aws-deploy skill: every resource is
 * tagged `project`, `env`, `component`).
 *
 * For every taggable construct, checks the *effective* tags — the merge of the
 * containing stack's tags (which already include the app-level tags applied via
 * `Tags.of(app)` at synth time) and the construct's own tags — and fails synth
 * when any required tag is missing. The error names the construct path and the
 * missing tag.
 *
 * **Add this aspect at `AspectPriority.READONLY`** (or any priority strictly
 * greater than `AspectPriority.DEFAULT`):
 * `Aspects.of(app).add(new RequiredTagsCheck([...]), { priority: AspectPriority.READONLY })`.
 *
 * Why: `Tags.of(...).add()` does not write tags directly — it registers a
 * mutating `Tag` *aspect* that populates the `TagManager` during synthesis.
 * Aspects run in ascending priority order, and at equal priority a scope's
 * *inherited* aspects run before its *own* aspects. `Tag` aspects sit at
 * `AspectPriority.MUTATING` (200) only when the `@aws-cdk/core:aspectPrioritiesMutating`
 * feature flag is on, otherwise at `DEFAULT` (500). A validation aspect added at
 * the default priority would therefore run *before* a stack's own `component`
 * `Tag` aspect and observe a false "missing tag". `READONLY` (1000) runs after
 * every `Tag` aspect in either flag state, so this check sees the final,
 * fully-populated tag state.
 */
export class RequiredTagsCheck implements IAspect {
  constructor(private readonly requiredTags: readonly string[]) {}

  visit(node: IConstruct): void {
    if (!TagManager.isTaggable(node)) {
      return;
    }
    // isTaggable narrows to ITaggable; every taggable construct is also an IConstruct.
    const taggable = node as IConstruct & ITaggable;
    const stack = Stack.of(taggable);
    const effective: Record<string, string> = {
      ...(TagManager.of(stack)?.tagValues() ?? {}),
      ...(TagManager.of(node)?.tagValues() ?? {}),
    };
    for (const key of this.requiredTags) {
      if (!effective[key]) {
        throw new Error(
          `Required tag '${key}' is missing on '${taggable.node.path}' ` +
            `(effective tags: ${JSON.stringify(effective)}). Every Galaxy resource must carry ` +
            `project, env and component tags (AGENTS.md §7).`,
        );
      }
    }
  }
}