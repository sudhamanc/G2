/**
 * Typed gateway allowlists for the agent runtime (design › Generated target
 * OpenAPI rules, `add-agent-runtime-and-mcp-gateway`).
 *
 * This module is the single source of truth for which operations of a
 * component contract are exposed as gateway tools. It is imported by the
 * stack (target provisioning) and by the generator CLI
 * (`generate-target-specs.ts`) — no component or agent code carries a copy.
 *
 * Changing an allowlist is a configuration edit plus a redeploy: the target
 * OpenAPI document is regenerated at synthesis and the gateway exposes the
 * new tool set with no code change.
 */

/** One allowlisted operation of a component contract. */
export interface AllowlistEntry {
  /** Contract `operationId` to expose. Exactly one of `operationId` or (`method` + `path`). */
  readonly operationId?: string;
  /** HTTP method for a `method` + `path` entry. */
  readonly method?: 'GET' | 'PATCH' | 'POST' | 'PUT' | 'DELETE';
  /** Contract path template relative to the contract `servers[0].url`, e.g. `/notification`. */
  readonly path?: string;
  /** Tool name override. Defaults to the operation's `operationId`. */
  readonly toolName?: string;
  /** Optional subset of the operation's path/query parameter names to expose. */
  readonly parameters?: readonly string[];
  /** Emit `additionalProperties: false` on the generated tool input schema. */
  readonly closeInputSchema?: boolean;
  /** Optional tool description override (not used by the default targets). */
  readonly description?: string;
}

/** One gateway target: its allowlist of component contract operations. */
export interface TargetAllowlist {
  /** Gateway target name, pattern `^([0-9a-zA-Z][-]?){1,100}$`. */
  readonly targetName: string;
  /** Owning component name (error naming, audit). */
  readonly component: string;
  /** Repo-relative contract path, `contracts/openapi/<component>.yaml`. */
  readonly contractPath: string;
  /** Operations exposed as tools by this target. */
  readonly operations: readonly AllowlistEntry[];
}

/**
 * The two gateway targets of `add-agent-runtime-and-mcp-gateway`:
 * `product-catalog` (two reads + one side-effecting update) and
 * `notifications` (exactly the caller-scoped `GET /notification`, exposed as
 * the closed five-input tool `list_my_notifications`).
 */
export const DEFAULT_TARGET_ALLOWLISTS: readonly TargetAllowlist[] = [
  {
    targetName: 'product-catalog',
    component: 'product-catalog',
    contractPath: 'contracts/openapi/product-catalog.yaml',
    operations: [
      { operationId: 'listProductSpecification' },
      { operationId: 'getProductSpecification' },
      { operationId: 'updateProductSpecification' },
    ],
  },
  {
    targetName: 'notifications',
    component: 'notifications',
    contractPath: 'contracts/openapi/notifications.yaml',
    operations: [
      {
        method: 'GET',
        path: '/notification',
        toolName: 'list_my_notifications',
        parameters: ['unread', 'category', 'orderId', 'offset', 'limit'],
        closeInputSchema: true,
      },
    ],
  },
];
