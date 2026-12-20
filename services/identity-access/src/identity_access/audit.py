"""Audit entry writer — the same DSQL transaction as the change it records.

Design › Audit design: role/role-assignment changes, user deactivation and
assignment changes are recorded in ``identity_audit_entry`` **in the same
transaction** as the change they record, carrying the actor, action, target,
outcome, the request's correlation id and a timestamp. Denied/failed entries
are written by :func:`galaxy_common.policy.authorize` (the decision helper),
not here. Append-only by convention — no update/delete surface exists.

The writer was **lifted into :mod:`galaxy_common.audit`** (add-pm-assignment-
and-checklists, design › Handlers › Audit helper, TM-5) so the project-
management rule/template CRUD and the supervision resource share the single
delivered implementation (no drift). This module re-exports it, preserving the
delivered ``identity_access.audit.write_audit_entry`` API.
"""

from __future__ import annotations

from galaxy_common.audit import write_audit_entry

__all__ = ["write_audit_entry"]
