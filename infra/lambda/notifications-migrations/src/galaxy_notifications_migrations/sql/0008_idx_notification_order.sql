-- 0008 — the orderId filter on the owner-scoped list.
CREATE INDEX ASYNC idx_notification_order ON notification (order_id);