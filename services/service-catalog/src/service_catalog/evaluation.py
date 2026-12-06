"""EvaluationService: read-only decomposition evaluation (ADR-0007).

Constructed with a ``Repository`` only — it can read the active rule and nothing
else (no client, outbox or publisher). Input is bounded (TM-SC-2) before any work;
the three outcomes are all HTTP 200 at the API.
"""

from __future__ import annotations

from typing import Any

from galaxy_common.db import Executor
from galaxy_fulfillment_dsl.conditions import load_condition
from galaxy_fulfillment_dsl.evaluate import (
    InvalidEvaluationInputError,
    Rule,
    RuleTarget,
    evaluate,
    validate_evaluation_input,
)

from service_catalog import repository as repo
from service_catalog.common import (
    Doc,
    canonical_uuid,
    invalid_input,
    parse_sites,
    reject_unknown_keys,
)
from service_catalog.repository import Repository

__all__ = ["EvaluationService", "to_rule"]

_KEYS = ("productSpecificationVersionId", "characteristics", "sites")


def to_rule(doc: Doc) -> Rule:
    """Stored rule document → the evaluator's immutable ``Rule``."""
    targets = tuple(
        RuleTarget(
            spec_id=t["spec_id"],
            service_role=t["service_role"],
            multiplicity=t["multiplicity"],
            mappings=tuple((m["from"], m["to"]) for m in t["mappings"]),
        )
        for t in doc["targets"]
    )
    return Rule(
        doc["id"], doc["version_number"], load_condition(doc["condition"]), targets
    )


class EvaluationService:
    def __init__(self, repository: Repository) -> None:
        self._repo = repository

    def evaluate(self, raw: object) -> Doc:
        if not isinstance(raw, dict):
            raise invalid_input("The request body must be a JSON object")
        reject_unknown_keys(raw, _KEYS, "decompositionEvaluation")
        psv = canonical_uuid(raw.get("productSpecificationVersionId"))
        if psv is None:
            raise invalid_input("productSpecificationVersionId must be a UUID")
        try:
            item = validate_evaluation_input(
                raw.get("characteristics"), parse_sites(raw.get("sites"))
            )
        except InvalidEvaluationInputError as exc:
            raise invalid_input(str(exc)) from exc

        def work(conn: Executor) -> Doc | None:
            return repo.find_active_rule(conn, psv)

        stored = self._repo.run(work)
        result = evaluate(to_rule(stored) if stored is not None else None, item)
        out: dict[str, Any] = {
            "productSpecificationVersionId": psv,
            "outcome": result.outcome,
            "results": [r.to_dict() for r in result.results],
        }
        if result.rule_id is not None:
            out["ruleVersionId"] = result.rule_id
            out["ruleVersionNumber"] = result.rule_version_number
        return out
