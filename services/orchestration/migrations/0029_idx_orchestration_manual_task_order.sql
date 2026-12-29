-- 0029_idx_orchestration_manual_task_order.sql — async index for the
-- ``GET /manualTask?orderId=`` filter and the ``created_at DESC, id DESC``
-- list order (add-capability-registry, design › Detailed design §3.3).
CREATE INDEX ASYNC orchestration_manual_task_order_idx
ON orchestration_manual_task (product_order_id, created_at);
