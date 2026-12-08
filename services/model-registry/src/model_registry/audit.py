"""The two audit handlers (design §8, D10 — task 4.4).

``listRegistryAuditEntry`` / ``getRegistryAuditEntry`` — Cedar
``readModelRegistryAudit``, **admin-only** (a non-admin is ``403`` and no
records are returned — T-7). Newest first; filters ``targetType`` /
``targetId`` / ``action``; paging + totals headers. Entries show actor, actor
kind, action, target, changed fields (old/new stringified — a
``secretReference`` change records the old/new **reference identifiers**,
never a value — T-6) and the correlation id.
"""
