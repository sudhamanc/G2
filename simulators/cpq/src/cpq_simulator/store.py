"""The ``cpq-simulator-state`` DynamoDB store (design §2a).

Single on-demand table, PK ``pk`` (S) / SK ``sk`` (S), GSI ``gsi1``
(``entity`` + ``created_at`` epoch millis), TTL on ``ttl`` (submissions only):

| ``pk``            | ``sk``        | ``entity``    | Contents                          | TTL |
|-------------------|---------------|---------------|-----------------------------------|-----|
| ``CONFIG#current``| ``META``      | ``CONFIG``    | run config + ``submissionCounter``| —   |
| ``TEMPLATE#<id>`` | ``TEMPLATE``  | ``TEMPLATE``  | a seeded order template           | —   |
| ``SCENARIO#<n>``  | ``SCENARIO``  | ``SCENARIO``  | a seeded scenario script          | —   |
| ``SUBMISSION#<id>``| ``SUBMISSION``| ``SUBMISSION``| a submission record               | 30 d|
| ``AGREEMENT#<id>``| ``AGREEMENT`` | ``AGREEMENT`` | a TMF651 agreement (read surface) | —   |

**Atomic partial updates, no OCC:** ``PUT /config`` issues an ``UpdateExpression``
setting only the config fields (never touching ``submissionCounter``); the
submission trigger issues ``SET submissionCounter =
if_not_exists(submissionCounter, :zero) + :one`` with ``ReturnValues = ALL_NEW``
— an atomic DynamoDB counter that returns the new value, so concurrent triggers
cannot lose an increment.

``X-Total-Count`` is a second query on the same GSI with ``Select = COUNT`` (an
indexed count — no drift against a stored counter). ``offset``/``limit`` are
applied in code after the query (demo-scale volumes, ≤ 10,000 records).
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal, Overflow, Underflow
from typing import Any

__all__ = ["SUBMISSION_TTL_SECONDS", "CpqSimulatorStore"]

#: Submissions expire 30 days after write (design §2a).
SUBMISSION_TTL_SECONDS = 30 * 24 * 3600

#: The mutable config fields ``PUT /config`` may write (T-7 closed payload).
CONFIG_MUTABLE_FIELDS = (
    "scenario",
    "seed",
    "latencyMs",
    "failureRate",
    "readTimeoutMs",
    "retryPolicy",
    "targetUrl",
    "channel",
    "agreementReads",
)

#: The submission fields the per-attempt update may write.
SUBMISSION_MUTABLE_FIELDS = (
    "externalId",
    "idempotencyKey",
    "templateId",
    "scenario",
    "channel",
    "status",
    "request",
    "responseStatus",
    "responseBody",
    "orderId",
    "attempts",
    "attemptLog",
    "updatedAt",
)

#: Submission-list filters (exact match, contract parameters).
SUBMISSION_FILTER_FIELDS = ("scenario", "channel", "status", "externalId")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _ddb_value(value: Any) -> Any:
    """One value for DynamoDB: floats become Decimal (no float type there).

    Recurses into dicts and lists so a nested map (e.g. a retry policy's
    ``backoffCoefficient``) is converted too.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return _ddb_decimal(value)
    if isinstance(value, dict):
        return {key: _ddb_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_ddb_value(item) for item in value]
    return value


#: The largest number DynamoDB can represent (38 significant digits,
#: ≈ 9.99…×10^125 — the documented maximum).
_DDB_MAX = Decimal("9." + "9" * 37 + "E+125")


def _ddb_decimal(value: float) -> Decimal:
    """A float as a Decimal DynamoDB can store (TEST-CPQ-2).

    DynamoDB numbers cannot represent denormalized doubles (below ~1e-130) or
    values above ~1e126: boto3's ``DYNAMODB_CONTEXT`` traps ``Underflow`` /
    ``Overflow`` when it serializes the Decimal, so a schema-valid
    ``failureRate`` like ``2.2250738585072014e-308`` would answer 500 on the
    write. Clamp to the nearest representable boundary instead — a
    denormalized probability is effectively zero — so valid input is accepted
    and the write never fails on the number's magnitude.
    """
    dec = Decimal(str(value))
    if dec == 0:
        return dec
    from boto3.dynamodb.types import DYNAMODB_CONTEXT

    try:
        # boto3 ships no type information; create_decimal returns a Decimal.
        return Decimal(DYNAMODB_CONTEXT.create_decimal(dec))
    except Underflow:
        return Decimal(0)
    except Overflow:
        return _DDB_MAX


def _decode(value: Any) -> Any:
    """The inverse of :func:`_ddb_value` on read: Decimal → int/float.

    boto3 deserializes DynamoDB numbers as ``Decimal``; the API responses are
    JSON, so every read converts them back (integral values stay ints).
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def _clean(item: dict[str, Any]) -> dict[str, Any]:
    """Strip ``None`` values recursively (DynamoDB has no null type).

    A nullable field set to ``null`` is represented by the attribute being
    absent; readers use ``.get(...)`` and treat absence as ``None``.
    """
    cleaned: dict[str, Any] = {}
    for key, value in item.items():
        if value is None:
            continue
        if isinstance(value, bool):
            cleaned[key] = value
        elif isinstance(value, float):
            # DynamoDB has no float type — Decimal(str(...)) is the exact
            # representation (e.g. a retry policy's backoffCoefficient),
            # clamped to the representable range (TEST-CPQ-2).
            cleaned[key] = _ddb_decimal(value)
        elif isinstance(value, dict):
            cleaned[key] = _clean(value)
        elif isinstance(value, list):
            cleaned[key] = [
                _clean(entry) if isinstance(entry, dict) else entry for entry in value
            ]
        else:
            cleaned[key] = value
    return cleaned


class CpqSimulatorStore:
    """The simulator's run-state store (one boto3 DynamoDB resource)."""

    def __init__(self, table_name: str, *, resource: Any | None = None) -> None:
        if resource is None:
            import boto3

            resource = boto3.resource("dynamodb")
        self._resource = resource
        self._table = resource.Table(table_name)
        # Serialises the counter update on the shared boto3 table object (the
        # DynamoDB expression itself is atomic, but the client is not safe for
        # concurrent request handlers sharing one instance).
        self._counter_lock = threading.Lock()

    # -- keys ---------------------------------------------------------------

    @staticmethod
    def config_key() -> dict[str, str]:
        return {"pk": "CONFIG#current", "sk": "META"}

    @staticmethod
    def template_key(template_id: str) -> dict[str, str]:
        return {"pk": f"TEMPLATE#{template_id}", "sk": "TEMPLATE"}

    @staticmethod
    def scenario_key(name: str) -> dict[str, str]:
        return {"pk": f"SCENARIO#{name}", "sk": "SCENARIO"}

    @staticmethod
    def submission_key(submission_id: str) -> dict[str, str]:
        return {"pk": f"SUBMISSION#{submission_id}", "sk": "SUBMISSION"}

    @staticmethod
    def agreement_key(agreement_id: str) -> dict[str, str]:
        """The TMF651 agreement key (design › Handlers: ``pk = AGREEMENT#<id>``,
        ``sk = AGREEMENT``)."""
        return {"pk": f"AGREEMENT#{agreement_id}", "sk": "AGREEMENT"}

    # -- config ---------------------------------------------------------------

    def get_config(self) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.config_key())
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_config(self, fields: dict[str, Any]) -> None:
        """Atomic partial update: sets only the given config fields.

        Never touches ``submissionCounter`` (T-7); stamps ``updatedAt``. A
        field set to ``None`` is REMOVEd (DynamoDB has no null type — absence
        is the null representation).
        """
        names: dict[str, str] = {"#updatedAt": "updatedAt"}
        values: dict[str, Any] = {":updatedAt": _now_iso()}
        expressions: list[str] = ["#updatedAt = :updatedAt"]
        removals: list[str] = []
        for field in CONFIG_MUTABLE_FIELDS:
            if field not in fields:
                continue
            placeholder = f"#{field}"
            names[placeholder] = field
            if fields[field] is None:
                removals.append(f"{placeholder}")
                continue
            values[f":{field}"] = _ddb_value(fields[field])
            expressions.append(f"{placeholder} = :{field}")
        expression = "SET " + ", ".join(expressions)
        if removals:
            expression += " REMOVE " + ", ".join(removals)
        self._table.update_item(
            Key=self.config_key(),
            UpdateExpression=expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def increment_submission_counter(self) -> int:
        """The atomic counter (design §2a): returns the new value.

        ``SET submissionCounter = if_not_exists(submissionCounter, :zero) + :one``
        with ``ReturnValues = ALL_NEW`` — concurrent triggers cannot lose an
        increment and no read-modify-write race exists.
        """
        with self._counter_lock:
            response: dict[str, Any] = self._table.update_item(
                Key=self.config_key(),
                UpdateExpression=(
                    "SET submissionCounter = if_not_exists(submissionCounter, :zero) + :one"
                ),
                ExpressionAttributeValues={":zero": 0, ":one": 1},
                ReturnValues="ALL_NEW",
            )
        item = response.get("Attributes") or {}
        return int(item.get("submissionCounter", 1))

    def restore_config(self, defaults: dict[str, Any]) -> None:
        """Put the seeded config item (reset): overwrites, counter back to 0."""
        item = _clean(
            {
                **self.config_key(),
                "entity": "CONFIG",
                **defaults,
                "submissionCounter": 0,
                "updatedAt": _now_iso(),
            }
        )
        self._table.put_item(Item=item)

    def put_config_if_absent(self, defaults: dict[str, Any]) -> bool:
        """Get-or-create the config (seed): False when one already exists."""
        try:
            self._table.put_item(
                Item=_clean(
                    {
                        **self.config_key(),
                        "entity": "CONFIG",
                        **defaults,
                        "submissionCounter": 0,
                        "updatedAt": _now_iso(),
                    }
                ),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    # -- templates and scenarios ----------------------------------------------

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.template_key(template_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_template_if_absent(self, item: dict[str, Any]) -> bool:
        """Get-or-create a template (seed): never overwrites an existing row."""
        try:
            self._table.put_item(
                Item=_clean({**item, "entity": "TEMPLATE"}),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def list_templates(self) -> list[dict[str, Any]]:
        return self._query_entity("TEMPLATE")

    def get_scenario(self, name: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.scenario_key(name))
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_scenario_if_absent(self, item: dict[str, Any]) -> bool:
        try:
            self._table.put_item(
                Item=_clean({**item, "entity": "SCENARIO"}),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def list_scenarios(self) -> list[dict[str, Any]]:
        return self._query_entity("SCENARIO")

    # -- agreements (TMF651 read surface; design › Handlers) -------------------

    def get_agreement(self, agreement_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.agreement_key(agreement_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_agreement(self, item: dict[str, Any]) -> None:
        """PutItem an agreement (the control surface's seedAgreement). The
        caller pre-checks for a duplicate id (→ 409); this write is unconditional
        so a state change can also reuse it."""
        self._table.put_item(Item=_clean({**item, "entity": "AGREEMENT"}))

    def put_agreement_if_absent(self, item: dict[str, Any]) -> bool:
        """Get-or-create an agreement (the deploy/``/seed`` path): never
        overwrites an existing row. False when one already exists."""
        try:
            self._table.put_item(
                Item=_clean({**item, "entity": "AGREEMENT"}),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def list_agreements(self) -> list[dict[str, Any]]:
        return self._query_entity("AGREEMENT")

    def update_agreement_status(self, agreement_id: str, status: str) -> None:
        """The state-control write: set an agreement's ``status`` (the
        ``setAgreementState`` control endpoint). Stamps ``updatedAt``."""
        self._table.update_item(
            Key=self.agreement_key(agreement_id),
            UpdateExpression="SET #status = :status, #updatedAt = :updatedAt",
            ExpressionAttributeNames={"#status": "status", "#updatedAt": "updatedAt"},
            ExpressionAttributeValues={":status": status, ":updatedAt": _now_iso()},
        )

    def _query_entity(
        self, entity: str, *, newest_first: bool = False
    ) -> list[dict[str, Any]]:
        """All items of one entity via the GSI (templates/scenarios: few).

        ``newest_first`` names the **intended** order; DynamoDB's
        ``ScanIndexForward`` polarity is inverted (``True`` = ascending /
        oldest first), so the mapping negates it (RC-1 — the filtered
        ``GET /submissions`` path must page newest-first like the contract
        ``SubmissionCollection`` and the unfiltered query).
        """
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": "gsi1",
            "KeyConditionExpression": "#entity = :entity",
            "ExpressionAttributeNames": {"#entity": "entity"},
            "ExpressionAttributeValues": {":entity": entity},
            "ScanIndexForward": not newest_first,
        }
        while True:
            response: dict[str, Any] = self._table.query(**kwargs)
            items.extend(_decode(response.get("Items", [])))
            if "LastEvaluatedKey" not in response:
                return items
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    # -- submissions -----------------------------------------------------------

    def write_submission(self, record: dict[str, Any]) -> None:
        """PutItem the record (``status: pending``) **before** the first attempt.

        Carries the GSI sort key (``created_at``, epoch millis) and the TTL
        (30 days) — the only items with a TTL.
        """
        now_ms = int(time.time() * 1000)
        item = _clean(
            {
                **self.submission_key(str(record["id"])),
                "entity": "SUBMISSION",
                "created_at": now_ms,
                "ttl": int(time.time()) + SUBMISSION_TTL_SECONDS,
                **record,
            }
        )
        self._table.put_item(Item=item)

    def update_submission(self, submission_id: str, fields: dict[str, Any]) -> None:
        """UpdateExpression per attempt / finalisation (single writer)."""
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        expressions: list[str] = []
        for field in SUBMISSION_MUTABLE_FIELDS:
            if field in fields and fields[field] is not None:
                placeholder = f"#{field}"
                names[placeholder] = field
                values[f":{field}"] = _ddb_value(fields[field])
                expressions.append(f"{placeholder} = :{field}")
        if not expressions:
            return
        self._table.update_item(
            Key=self.submission_key(submission_id),
            UpdateExpression="SET " + ", ".join(expressions),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def get_submission(self, submission_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.submission_key(submission_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def list_submissions(
        self,
        *,
        offset: int = 0,
        limit: int = 50,
        filters: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest-first page + the total count (design §2a).

        No filters: ``Select = COUNT`` for ``X-Total-Count`` and a bounded
        query (``limit = offset + limit``) with the offset skipped in code.
        With filters: the full collection is queried and filtered in code
        (demo-scale volumes), so the total reflects the filter.
        """
        active = {k: v for k, v in (filters or {}).items() if v is not None}
        if not active:
            total = self._count_submissions()
            response: dict[str, Any] = self._table.query(
                IndexName="gsi1",
                KeyConditionExpression="#entity = :entity",
                ExpressionAttributeNames={"#entity": "entity"},
                ExpressionAttributeValues={":entity": "SUBMISSION"},
                ScanIndexForward=False,
                Limit=offset + limit,
            )
            items = _decode(list(response.get("Items", [])))
            return items[offset : offset + limit], total
        items = [
            item
            for item in self._query_entity("SUBMISSION", newest_first=True)
            if all(item.get(field) == value for field, value in active.items())
        ]
        return items[offset : offset + limit], len(items)

    def _count_submissions(self) -> int:
        response: dict[str, Any] = self._table.query(
            IndexName="gsi1",
            KeyConditionExpression="#entity = :entity",
            ExpressionAttributeNames={"#entity": "entity"},
            ExpressionAttributeValues={":entity": "SUBMISSION"},
            Select="COUNT",
        )
        return int(response.get("Count", 0))

    def latest_submission(self) -> dict[str, Any] | None:
        """The most recent submission (the ``repeat-last`` identity source)."""
        response: dict[str, Any] = self._table.query(
            IndexName="gsi1",
            KeyConditionExpression="#entity = :entity",
            ExpressionAttributeNames={"#entity": "entity"},
            ExpressionAttributeValues={":entity": "SUBMISSION"},
            ScanIndexForward=False,
            Limit=1,
        )
        items = response.get("Items", [])
        return _decode(items[0]) if items else None

    def delete_all_submissions(self) -> int:
        """Reset: delete every ``SUBMISSION`` item; returns how many."""
        deleted = 0
        kwargs: dict[str, Any] = {
            "IndexName": "gsi1",
            "KeyConditionExpression": "#entity = :entity",
            "ExpressionAttributeNames": {"#entity": "entity"},
            "ExpressionAttributeValues": {":entity": "SUBMISSION"},
        }
        while True:
            response: dict[str, Any] = self._table.query(**kwargs)
            for item in response.get("Items", []):
                self._table.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
                deleted += 1
            if "LastEvaluatedKey" not in response:
                return deleted
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
