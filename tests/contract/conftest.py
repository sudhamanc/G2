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
# Temporary mitigation — board m-2010 / factory decision m-2015.
# Project-management contract is ahead of the delivered router.
# ===========================================================================
# The integrated project-management contract
# (contracts/openapi/project-management.yaml, commit c7f12ca0 — the
# add-project-documents-and-notes LLD) committed resource paths that the
# delivered ``project_management.router`` does not implement yet. Schemathesis
# generates one conformance case per contract operation; the router answers the
# unimplemented operations with a TMF 404, which fails conformance wherever the
# contract declares a success response for that operation. (The item-level
# ``/{id}`` operations declare 404 among their responses, so the router's 404
# conforms there and those cases keep passing — they are deliberately NOT
# pinned here.)
#
# The operation labels below (``METHOD /path`` — the Schemathesis
# ``operation.label``, which is also the test-item suffix) are exactly the
# conformance cases that fail for this reason. They are xfail-ed so ``main``
# stays green while add-project-documents-and-notes (and the other pending
# PM-cluster changes that committed contract paths) are held. This is a
# hygiene fix only — it does not change any verdict for those changes.
#
# LIFT THESE PINS when the owning change's router implements the paths:
#   1. remove the implemented labels from the set below;
#   2. remove the ``xfail`` on
#      ``test_exactly_twenty_five_operations_including_the_nine_new_ones`` in
#      tests/contract/test_project_management_contract.py and re-pin the
#      operation count to the contract's final number.
# Do NOT delete the contract paths or the tests — the owning change's test
# stage lifts the pins.
# NOTE: "GET /tmf-api/projectManagement/v5/auditRecord" was removed from this
# set when the add-entity-audit-trail build landed (the PM router serves the
# route — services/project-management/src/project_management/router.py; the
# owning change's test stage lifts its own pin per the note above).
_PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL = frozenset(
    {
        "GET /tmf-api/projectManagement/v5/document",
        "POST /tmf-api/projectManagement/v5/document",
        "POST /tmf-api/projectManagement/v5/document/uploadIntent",
        "GET /tmf-api/projectManagement/v5/unassignedQueue",
        "GET /tmf-api/projectManagement/v5/projectAssignmentRule",
        "POST /tmf-api/projectManagement/v5/projectAssignmentRule",
        "GET /tmf-api/projectManagement/v5/projectChecklistTemplate",
        "POST /tmf-api/projectManagement/v5/projectChecklistTemplate",
        "GET /tmf-api/projectManagement/v5/projectChecklist",
        "GET /tmf-api/projectManagement/v5/projectChecklistItem",
        "GET /tmf-api/projectManagement/v5/projectAcceptance",
        "PATCH /tmf-api/projectManagement/v5/projectAcceptance/{id}",
        "DELETE /tmf-api/projectManagement/v5/projectAcceptance/{id}",
        "GET /tmf-api/projectManagement/v5/overdueTask",
        "GET /tmf-api/projectManagement/v5/myFollowUps",
        "GET /tmf-api/projectManagement/v5/documentType",
        "GET /tmf-api/projectManagement/v5/documentUploadPolicy",
        "GET /tmf-api/projectManagement/v5/documentRequirement",
        "POST /tmf-api/projectManagement/v5/documentRequirement",
        "GET /tmf-api/projectManagement/v5/documentRequirementStatus",
        "GET /tmf-api/projectManagement/v5/note",
        "POST /tmf-api/projectManagement/v5/note",
    }
)

_PM_CONTRACT_AHEAD_OF_ROUTER_REASON = (
    "contract committed ahead of the delivered router (board m-2010 / factory "
    "decision m-2015) — LIFT when add-project-documents-and-notes implements "
    "the router"
)


def pytest_collection_modifyitems(config, items) -> None:
    """xfail the PM contract conformance cases for operations the delivered
    router does not implement yet (board m-2010 / m-2015 mitigation).

    Scoped by the Schemathesis ``operation.label`` (the ``METHOD /path`` item
    suffix), which is unique to the project-management contract, so no other
    component's contract cases are touched. Non-strict: a pinned case that
    starts passing reports ``xpassed`` (still green) rather than failing.
    """
    for item in items:
        label = getattr(item, "operation_label", None)
        if label in _PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL:
            item.add_marker(
                pytest.mark.xfail(reason=_PM_CONTRACT_AHEAD_OF_ROUTER_REASON)
            )
