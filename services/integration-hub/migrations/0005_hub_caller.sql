-- 0005_hub_caller.sql — CDK-seeded caller registry (D3/ADR-0012): caller
-- component → completion mode + delivery target. Deploy-time configuration,
-- never runtime data (a runtime caller registry would be an unauthenticated
-- redirect surface). inventory-sync is seeded by this change (http mode);
-- orchestration's durable row arrives with change 6. The seam's hub_caller
-- gate reads this table by client_id (enabled=true).
CREATE TABLE hub_caller (
  component           text PRIMARY KEY,            -- 'inventory-sync', 'orchestration' (change 6)
  client_id           text NOT NULL,               -- Cognito M2M client id (audience gate + principal)
  mode                text NOT NULL CHECK (mode IN ('durable','http')),
  callback_url        text,                        -- http mode: the caller's receiver URL (e.g. .../callbacks/inventory-sync)
  receiver_secret_arn text,                        -- http mode: ARN of galaxy/dev/<caller>/callback-hmac
  function_arn        text,                        -- durable mode: the caller's durable function ARN (change 6 seeds it)
  enabled             boolean NOT NULL DEFAULT true,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);