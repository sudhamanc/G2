# Demo: add-py-common-library — the shared library, proven end to end

**Act 2 of the platform-foundations roadmap** (`docs/roadmap/platform-foundations.md`).
~5 minutes. No deploy, no AWS: run the library's contract tests, then watch a
sample handler built on `galaxy_common` — one request arrives with a
correlation id, its structured JSON log line carries that same id, a
deliberately failing branch answers with a TMF-shaped error body instead of a
raw stack trace, the same command sent twice returns the original result with
the side effect happening exactly once, and the persisted outbox row shows the
state change and its event committed atomically in the CloudEvents envelope.
This is the proof that every later component inherits the platform's TMF,
correlation, idempotency and event conventions for free.

## Setup (before the demo)

- `npm install` and `uv sync` done at the repo root.
- No AWS credentials needed — every edge (DSQL, DynamoDB, publisher) is
  faked/moto'd, so the whole demo runs offline.

## Steps

### 1. The library contract tests (0:45)

```bash
uv run --project packages/py-common pytest -q
```

**Expected:** `98 passed`. These are the library's contract tests — one area
per guarantee: correlation inheritance/generation/validation, TMF resource and
error shapes with the standard status mapping, bounded jittered OCC retry,
outbox atomicity (committed → both rows, rolled back → neither), envelope
fields and extensions, idempotency (sequential duplicate, concurrent
duplicates executing once, natural key, different keys independent,
same-key-different-principals independent), and secret hygiene (credential
values absent from logs, error bodies and event payloads).

### 2. The sample handler suite (0:30)

```bash
cd services/sample-handler && uv run pytest -q
```

**Expected:** `6 passed` — the end-to-end scenarios below, as automated tests.

### 3. One request, end to end (2:30)

Run the walkthrough script (still in `services/sample-handler`):

```bash
uv run python - <<'PY'
"""Demo: the galaxy_common conventions, end to end (add-py-common-library)."""
import json, logging, os

# Environment the sample handler reads at import time (same as its conftest).
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")  # TM-05 test-only import
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "sample-idempotency-demo")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-sample-demo")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "Galaxy")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "demo")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "demo")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

from moto import mock_aws
from galaxy_common.observability import CorrelationFilter
from galaxy_common.testing import (
    FakeExecutor, InMemoryPublisher, create_idempotency_table, make_api_event,
)
import galaxy_sample_handler.app as sample

class FakeProvider:
    def __init__(self, conn): self.conn = conn
    def connect(self): return self.conn

class Capture(logging.Handler):
    def __init__(self): super().__init__(); self.records = []
    def emit(self, record): self.records.append(record)

class FakeContext:
    function_name = "sample-handler"
    def get_remaining_time_in_millis(self): return 300000

def command(body, headers=None):
    return make_api_event(method="POST", path="/sample-orders", headers=headers, body=body)

def show(record):
    """One captured log record as a compact JSON line (the real log line)."""
    line = {"level": record.levelname, "message": record.getMessage(),
            "correlation_id": getattr(record, "correlation_id", None)}
    if record.exc_info:
        line["exception"] = record.exc_info[0].__name__  # detail logged, not printed
    return json.dumps(line)

with mock_aws():
    create_idempotency_table(os.environ["IDEMPOTENCY_TABLE_NAME"])
    sample._provider = FakeProvider(FakeExecutor())
    sample._publisher = InMemoryPublisher()

    # Capture the handler's log records instead of printing them raw.
    capture = Capture(); capture.addFilter(CorrelationFilter())
    logger = logging.getLogger(os.environ["POWERTOOLS_SERVICE_NAME"])
    for handler in list(logger.handlers): logger.removeHandler(handler)
    logger.addHandler(capture)

    # 1. Correlation: inherited, on every log record, echoed on the response
    capture.records.clear()
    resp = sample.handler(command({"externalId": "ext-demo-1", "name": "Demo order"},
                                  {"X-Correlation-Id": "corr-demo-1"}), FakeContext())
    print("1) CORRELATION")
    print("   response status:           ", resp["statusCode"])
    print("   response X-Correlation-Id: ", resp["headers"]["X-Correlation-Id"])
    for rec in capture.records: print("   log line:", show(rec))

    # 2. TMF-shaped error: invalid body -> 400 with code/reason
    resp = sample.handler(command({"externalId": "ext-demo-2"}), FakeContext())
    print("\n2) TMF ERROR (invalid body)")
    print("   status:", resp["statusCode"], "| body:", resp["body"])

    # 3. Contained 500: unmapped exception, no internal detail
    capture.records.clear()
    resp = sample.handler(command({"externalId": "ext-demo-3", "name": "x", "boom": True}), FakeContext())
    print("\n3) CONTAINED 500 (forced failure)")
    print("   status:", resp["statusCode"], "| body:", resp["body"])
    for rec in capture.records: print("   log line:", show(rec))

    # 4. Duplicate submission: original result, one side effect
    executor2, publisher2 = FakeExecutor(), InMemoryPublisher()
    sample._provider, sample._publisher = FakeProvider(executor2), publisher2
    first = sample.handler(command({"externalId": "ext-demo-4", "name": "Order"},
                                   {"Idempotency-Key": "key-demo"}), FakeContext())
    second = sample.handler(command({"externalId": "ext-demo-4", "name": "Order"},
                                    {"Idempotency-Key": "key-demo"}), FakeContext())
    print("\n4) DUPLICATE SUBMISSION (same Idempotency-Key)")
    print("   statuses:              ", first["statusCode"], second["statusCode"])
    print("   identical bodies:      ", json.loads(first["body"]) == json.loads(second["body"]))
    print("   sample_order inserts:  ", len([s for s, _ in executor2.committed if "INSERT INTO sample_order" in s]))
    print("   outbox rows committed: ", len([s for s, _ in executor2.committed if "INSERT INTO outbox" in s]))
    print("   envelopes published:   ", len(publisher2.published))

    # 5. Atomic outbox + CloudEvents envelope
    env = publisher2.published[0]
    print("\n5) CLOUDEVENTS ENVELOPE (from the committed outbox row)")
    for key in ("specversion", "id", "source", "type", "subject", "correlationid", "orderid"):
        print(f"   {key:14s} {env.get(key)}")
    print("   data keys:         ", sorted(env["data"].keys()))
PY
```

**Expected** (uuids and timestamps vary):

```text
1) CORRELATION
   response status:            201
   response X-Correlation-Id:  corr-demo-1
   log line: {"level": "INFO", "message": "request received", "correlation_id": "corr-demo-1"}

2) TMF ERROR (invalid body)
   status: 400 | body: {"code": "400", "reason": "InvalidInput", "status": "400"}

3) CONTAINED 500 (forced failure)
   status: 500 | body: {"code": "500", "reason": "InternalServerError", "message": "Internal service error"}
   log line: {"level": "INFO", "message": "request received", "correlation_id": "<generated>"}
   log line: {"level": "ERROR", "message": "unhandled exception", "correlation_id": "<generated>", "exception": "RuntimeError"}

4) DUPLICATE SUBMISSION (same Idempotency-Key)
   statuses:               201 201
   identical bodies:       True
   sample_order inserts:   1
   outbox rows committed:  1
   envelopes published:    1

5) CLOUDEVENTS ENVELOPE (from the committed outbox row)
   specversion    1.0
   id             <eventId>
   source         urn:galaxy:sample
   type           galaxy.sample.SampleOrderCreateEvent
   subject        <new sample_order id>
   correlationid  <the request's correlation id>
   orderid        ext-demo-4
   data keys:         ['correlationId', 'event', 'eventId', 'eventTime', 'eventType']
```

Walk through the five sections:

1. **Correlation** — the inbound `X-Correlation-Id` is inherited, appears on
   the log record, and is echoed on the response.
2. **TMF error** — an invalid body answers `400` with the TMF `Error` shape
   (`code`/`reason`), never a raw validation dump.
3. **Contained 500** — a forced unmapped exception answers a generic TMF-shaped
   `500`; the full traceback is logged **with the correlation id** (visible in
   the log line) but never returned.
4. **Duplicate** — the second submission returns the original result; the side
   effect happened exactly once (one insert, one outbox row, one envelope).
5. **Envelope** — the published CloudEvents envelope carries the platform
   convention: `galaxy.<component>.<TmfEventType>`, `subject` = resource id,
   `correlationid`/`orderid` extensions, and the TMF payload fields.

## Talking points

- **TMF standards, inherited:** every error is the TMF `Error` shape; resources
  carry `id`/`href`/`@type` (TMF630); events follow the TMF688 payload
  conventions inside a CloudEvents 1.0 envelope.
- **One library, ~15 components:** every later change depends on
  `galaxy_common` through the uv workspace — the conventions cannot drift,
  because there is only one implementation.
- **RC-02 closed as a library guarantee:** unexpected failures are contained
  as TMF-shaped 500s; no handler can leak a stack trace by accident.
- **Atomic outbox:** the state change and its event commit in one transaction —
  no event without its state change, and vice versa. The envelope shape is the
  contract `add-event-hub` (Act 4) formalizes as AsyncAPI channels.
- **Idempotency with teeth:** at-most-once side effects per key — including
  concurrent duplicates — with principal-scoped keys so callers never see each
  other's stored responses.
- **Zero-config tooling:** both new workspaces were picked up by `npm run check`
  with no tooling change (verified in the test report).
- **This is Act 2.** Act 3 (identity-access) makes principal scoping live;
  Act 4 (event-hub) adds the bus the outbox publishes to.

## Cleanup

None — this change deploys nothing. The demo runs entirely against fakes.