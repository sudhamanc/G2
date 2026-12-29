"""Contract-test harness setup for tests/contract/.

The contract tests exercise the Lambda handler directly through a WSGI
adapter (no AWS, no network), so ``galaxy_health`` must be importable
without installation. The service source is added to ``sys.path`` here.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract-test helpers (health_wsgi) importable.
sys.path.insert(0, str(Path(__file__).resolve().parent))
# Make the galaxy_health package importable without `uv sync` in the service.
sys.path.insert(0, str(ROOT / "services" / "health" / "src"))


# ===========================================================================
# PM contract conformance pins — lifted by add-pm-assignment-and-checklists
# (task 12.2 / DEF-PM-08, board m-2010 / factory decision m-2015).
# ===========================================================================
# The integrated project-management contract once committed resource paths the
# delivered router did not implement yet; those conformance cases were xfail-ed
# as a temporary mitigation. The owning change's test stage lifts each pin.
#
# All project-management operations are now implemented: the add-entity-audit-
# trail auditRecord pin, the add-project-documents-and-notes document/note pins
# and the twelve add-pm-assignment-and-checklists operation pins
# (GET /unassignedQueue, GET/POST /projectAssignmentRule, GET/POST
# /projectChecklistTemplate, GET /projectChecklist, GET /projectChecklistItem,
# GET /projectAcceptance, PATCH/DELETE /projectAcceptance/{id}, GET
# /overdueTask, GET /myFollowUps) have been removed, so the Schemathesis
# conformance cases run as real gates. The set is intentionally empty; keep the
# hook so a future temporary pin has one documented place.
_PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL: frozenset[str] = frozenset()

_PM_CONTRACT_AHEAD_OF_ROUTER_REASON = (
    "contract committed ahead of the delivered router (board m-2010 / factory "
    "decision m-2015) — LIFT when the owning change implements the router"
)


def pytest_collection_modifyitems(config, items) -> None:
    """xfail any temporarily pinned PM contract conformance cases.

    Scoped by the Schemathesis ``operation.label`` (the ``METHOD /path`` item
    suffix), which is unique to the project-management contract, so no other
    component's contract cases are touched. The pin set is empty for this
    change (all PM operations are implemented and run as real conformance
    gates).
    """
    for item in items:
        label = getattr(item, "operation_label", None)
        if label in _PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL:
            item.add_marker(
                pytest.mark.xfail(reason=_PM_CONTRACT_AHEAD_OF_ROUTER_REASON)
            )
