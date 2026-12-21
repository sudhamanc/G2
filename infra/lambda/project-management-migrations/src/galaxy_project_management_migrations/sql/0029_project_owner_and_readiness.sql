-- 0029 (M01) — project ownership + execution readiness (add-pm-assignment-and-checklists,
-- design › Data model › M01, D1/D6). One ALTER, two actions:
-- ``owner_user_id`` is the nullable OCC-conditional claim key (the Cognito sub;
-- same convention as project_task.owner and identity_user.user_id — no
-- cross-component FK); ``execution_readiness`` is the new typed attribute
-- (the delivered state enum is untouched — D6 keeps the change strictly
-- additive). The pending|ready convention CHECK is the optional M22 (0050).
ALTER TABLE project_customer_project
  ADD COLUMN owner_user_id text,
  ADD COLUMN execution_readiness text NOT NULL DEFAULT 'pending';