# Demo: add-model-registry — swap the model behind an agent with no deploy

Roadmap change 5 of the full-platform initiative (`docs/roadmap/full-platform.md`)
and the first enabler of the agents critical path. Galaxy's agents run on
bring-your-own-model profiles: an admin creates a profile (BYO provider + a
**secret reference** — never the key value), activates it, binds an agent to it,
and the agent runtime resolves the profile **name** to runtime configuration.
When the admin rotates the profile's secret reference and rebinds the agent to
another profile, the very next run uses the new model — **no deploy** — and a
listener on the event hub shows the change live. A non-admin attempt is refused
with a TMF-shaped 403, and no response, log or audit entry anywhere contains a
secret value.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3n):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-ModelRegistry`. `infra/cdk-outputs.dev.json` then carries
  `Galaxy-dev-ModelRegistry.ApiEndpoint` and `Galaxy-dev-EventHub.EventHubApiUrl`.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (sign in at the hosted UI and copy
    the access token);
  - `USER_TOKEN` — the `galaxy-pm` user (a non-admin; used for the 403 leg).
- Two model secrets already stored in Secrets Manager under the
  `galaxy-model-` prefix (the demo references them; it never reads a value):

  ```bash
  aws secretsmanager create-secret --name galaxy-model-openai-demo \
    --secret-string '{"apiKey": "sk-demo-openai"}' --profile aws-toolkit --region us-east-2
  aws secretsmanager create-secret --name galaxy-model-anthropic-demo \
    --secret-string '{"apiKey": "sk-demo-anthropic"}' --profile aws-toolkit --region us-east-2
  ```

  (Use throwaway demo values — the point is that the registry never sees them.)
- **Register a hub listener** for the component's events (TMF688 `POST /hub`;
  register with `component=` — the `eventType=` query can silently miss events
  on the free plan):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:model-registry-demo",
         "query": "component=model-registry"}'
  ```

  **Expected:** `201` with the subscription resource.

Shorthand for the steps below:

```bash
MR_URL=<ModelRegistry ApiEndpoint output>
BASE="$MR_URL/tmf-api/modelRegistryManagement/v1"
AUTH=(-H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json")
KEY="Idempotency-Key: $(uuidgen)"
```

## Act 1 — create profiles (BYO model, secret reference)

1. **Create the `fast` profile first** (the fallback target):

   ```bash
   curl -s -X POST "$BASE/modelProfile" "${AUTH[@]}" -H "$KEY" -d '{
     "name": "fast",
     "provider": "anthropic",
     "baseUrl": "https://api.anthropic.com",
     "modelId": "claude-3-5-haiku",
     "authType": "apiKey",
     "secretReference": "arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-anthropic-demo",
     "timeoutSeconds": 30,
     "maxTokens": 2048
   }'
   ```

   **Expected:** `201` with the created profile, `state: "active"`, and the
   `secretReference` echoed as the ARN — never a key value.

2. **Create `reasoning` with `fast` as its fallback:**

   ```bash
   curl -s -X POST "$BASE/modelProfile" "${AUTH[@]}" -H "$KEY" -d '{
     "name": "reasoning",
     "provider": "openai",
     "baseUrl": "https://api.openai.com/v1",
     "modelId": "gpt-4o",
     "authType": "apiKey",
     "secretReference": "arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-openai-demo",
     "timeoutSeconds": 60,
     "maxTokens": 4096,
     "fallbackProfileName": "fast"
   }'
   ```

   **Expected:** `201`; `fallbackProfileName: "fast"`.

3. **A fallback cycle is rejected.** Try to make `fast` fall back to
   `reasoning` (which already falls back to `fast`):

   ```bash
   curl -s -X PATCH "$BASE/modelProfile/<fast-id>" "${AUTH[@]}" -H "$KEY" \
     -H "Content-Type: application/merge-patch+json" \
     -d '{"fallbackProfileName": "reasoning"}'
   ```

   **Expected:** `400` reporting the cycle (`fast → reasoning → fast`). The
   profile is unchanged.

4. **A credential value is refused.** Submit a raw key instead of a reference:

   ```bash
   curl -s -X POST "$BASE/modelProfile" "${AUTH[@]}" -H "$KEY" -d '{
     "name": "sneaky", "provider": "openai", "baseUrl": "https://api.openai.com/v1",
     "modelId": "gpt-4o", "authType": "apiKey", "apiKey": "sk-should-never-be-stored"
   }'
   ```

   **Expected:** `400` naming the invalid field; the value is never stored,
   echoed or logged.

## Act 2 — activate, test connectivity, resolve

5. **Deactivate then activate `fast`** (state changes are audited + announced):

   ```bash
   curl -s -X POST "$BASE/modelProfile/<fast-id>/deactivate" "${AUTH[@]}" -H "$KEY"
   curl -s -X POST "$BASE/modelProfile/<fast-id>/activate" "${AUTH[@]}" -H "$KEY"
   ```

   **Expected:** `200` each; the second response has `state: "active"`.

6. **Test connectivity** (the SSRF-guarded probe; the credential is fetched
   in memory only and never echoed):

   ```bash
   curl -s -X POST "$BASE/modelProfile/<fast-id>/test" "${AUTH[@]}"
   ```

   **Expected:** `200` with `status: "healthy"` (or `unhealthy` + a fixed
   reason such as `authenticationFailed` for a demo key — either way the
   credential value appears nowhere in the response). No `Idempotency-Key`
   needed: it is a read-only probe.

7. **Resolve the profile by name** — what the agent runtime does:

   ```bash
   curl -s "$BASE/modelProfileResolution/reasoning" \
     -H "Authorization: Bearer $USER_TOKEN"
   ```

   **Expected:** `200` with `provider`, `baseUrl`, `modelId`, `authType`,
   `secretReference` (the ARN), `timeoutSeconds`, `maxTokens`,
   `fallbackProfileName: "fast"` — and **no credential value**.

8. **The three distinguishable resolution failures:**

   ```bash
   curl -s "$BASE/modelProfileResolution/no-such-profile" -H "Authorization: Bearer $USER_TOKEN"
   # → 404 {code:404, reason:ProfileNotFound, message:"Model profile 'no-such-profile' not found"}
   curl -s "$BASE/modelProfileResolution/fast" -H "Authorization: Bearer $USER_TOKEN"
   # (after deactivating fast) → 409 {reason:ProfileDeactivated}
   ```

   **Expected:** each failure names the profile; no model call is attempted.

## Act 3 — bind the agent, then rebind with no deploy

9. **Bind `order-intake` to `reasoning`:**

   ```bash
   curl -s -X POST "$BASE/agentModelBinding" "${AUTH[@]}" -H "$KEY" \
     -d '{"agent": "order-intake", "profileName": "reasoning"}'
   ```

   **Expected:** `201` with the binding. A duplicate bind for the same agent
   is a `409`.

10. **Resolve the agent's effective configuration** (the runtime composes
    binding → resolution):

    ```bash
    curl -s "$BASE/agentModelBinding?agent=order-intake" -H "Authorization: Bearer $USER_TOKEN"
    # → the binding, profileName: "reasoning"
    curl -s "$BASE/modelProfileResolution/reasoning" -H "Authorization: Bearer $USER_TOKEN"
    # → the reasoning runtime configuration
    ```

11. **Rotate the secret reference** (store a fresh key under a new secret
    first, then point the profile at it — the audit records old/new reference
    identifiers only):

    ```bash
    aws secretsmanager create-secret --name galaxy-model-openai-demo-rotated \
      --secret-string '{"apiKey": "sk-demo-openai-rotated"}' \
      --profile aws-toolkit --region us-east-2
    curl -s -X PATCH "$BASE/modelProfile/<reasoning-id>" "${AUTH[@]}" -H "$KEY" \
      -H "Content-Type: application/merge-patch+json" \
      -d '{"secretReference": "arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-openai-demo-rotated"}'
    ```

    **Expected:** `200`; the next resolution returns the new ARN.

12. **Rebind `order-intake` from `reasoning` to `fast` — no deploy:**

    ```bash
    curl -s -X PATCH "$BASE/agentModelBinding/<binding-id>" "${AUTH[@]}" -H "$KEY" \
      -H "Content-Type: application/merge-patch+json" \
      -d '{"profileName": "fast"}'
    ```

    **Expected:** `200` with `profileName: "fast"`. The very next resolution of
    the agent's effective configuration returns the **fast** model — no
    redeploy, no restart:

    ```bash
    curl -s "$BASE/agentModelBinding?agent=order-intake" -H "Authorization: Bearer $USER_TOKEN"
    # → profileName: "fast"
    ```

## Act 4 — the audit trail, the events, and the 403

13. **Show the audit trail** (admin-only; newest first):

    ```bash
    curl -s "$BASE/registryAuditEntry?targetType=agentModelBinding" \
      -H "Authorization: Bearer $ADMIN_TOKEN"
    ```

    **Expected:** entries for `binding.create` and `binding.rebind` with the
    old/new profile names and the correlation id — and no secret value anywhere.

14. **Show the hub events.** Poll the listener queue (the hub provisions a
    per-registration SQS queue + DLQ + bus rule at registration):

    ```bash
    aws sqs receive-message --queue-url "$LISTENER_QUEUE_URL" \
      --profile aws-toolkit --region us-east-2 --max-number-of-messages 10
    ```

    **Expected:** `ModelProfileStateChangeEvent` envelopes for the create /
    deactivate / activate / update steps and an `AgentModelBindingChangeEvent`
    for the rebind — `type: galaxy.model-registry.<Event>`,
    `source: urn:galaxy:model-registry`, `correlationid` matching the request,
    no `orderid`, and no credential value in any body.

15. **The non-admin leg.** With `USER_TOKEN`:

    ```bash
    curl -s -X POST "$BASE/modelProfile" -H "Authorization: Bearer $USER_TOKEN" \
      -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
      -d '{"name": "rogue", "provider": "openai", "baseUrl": "https://api.openai.com/v1",
           "modelId": "gpt-4o", "authType": "apiKey",
           "secretReference": "arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-openai-demo"}'
    curl -s "$BASE/registryAuditEntry" -H "Authorization: Bearer $USER_TOKEN"
    ```

    **Expected:** both `403` (policy denial) with no side effect — no profile
    created, no audit records returned.

## Talking points

- **TMF standards:** TMF630 conventions throughout (identity fields, paging
  headers, `fields=`, merge-patch, TMF `Error`, idempotency keys) even though
  this is an internal capability with no TMF number; events follow the TMF688
  hub/listener model.
- **Bring-your-own-model, name-only:** agents and bindings reference a profile
  **name**; the provider, model id and endpoint are registry data, rebindable
  at runtime — swapping the model behind an agent is a data change, not a
  deploy (Act 3, step 12).
- **Secrets never enter Galaxy:** the registry stores secret **references**
  (ARNs), never values; the one value-touching path (the connectivity probe)
  holds the key in memory only, bounded and SSRF-guarded, and releases it
  after. Rotation is a reference update; the audit records identifiers only.
- **Fail-safe by design:** resolution failures are distinguishable (unknown /
  deactivated / dangling secret), fallback chains are cycle-safe, and
  authorization fails closed (`503`, never allow).
- **Everything is announced:** every mutation publishes a hub event through
  the transactional outbox (at-least-once, dedupe on `eventId`) and is audited
  in the same transaction — the runtime cache and the future Studio screen
  invalidate live from these events.
