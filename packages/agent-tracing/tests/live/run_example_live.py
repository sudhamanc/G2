"""Live self-audit runner (task 4.1): the reference adoption example against
the real Langfuse Cloud project.

Test tooling (test-engineer, change ``add-langfuse-observability``) — NOT
part of the pytest suite (the file name does not match ``test_*``; the
offline integration test ``tests/test_example_integration.py`` remains the
automated coverage). Requires a valid AWS credential chain that can read the
``galaxy/langfuse`` secret (``aws-toolkit`` profile on this machine) and
network access to the Langfuse Cloud US project.

The runner takes the REAL adoption path — ``build_handle()`` (which is
``setup_tracing()`` with real credential resolution from Secrets Manager) —
then answers "what is the status of order po-1?" through ``run_agent`` and
flushes. It prints one JSON line with the deterministic trace id
(``create_trace_id(seed=correlation_id)``, recomputable) so the trace can be
fetched with ``@langfuse/cli``. No credential value is ever printed.

Usage::

    AWS_PROFILE=aws-toolkit uv run python \
        packages/agent-tracing/tests/live/run_example_live.py \
        [--correlation-id ID] [--user-id ID] [--session-id ID]

Exit codes: 0 emitted, 1 tracing disabled (fail-open path — see the WARNING
above; no values), 2 usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from galaxy_agent_tracing_example.agent import answer_order_status, build_handle
from langfuse import Langfuse

QUESTION = "what is the status of order po-1?"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Live-run the reference adoption example."
    )
    parser.add_argument("--correlation-id", default="corr-selfaudit-python-001")
    parser.add_argument("--user-id", default="u-selfaudit")
    parser.add_argument("--session-id", default="sess-selfaudit-001")
    args = parser.parse_args()

    # Surface the foundation's fail-open WARNINGs (they carry no values).
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )

    # The reference adoption: setup_tracing() with real credential resolution.
    handle = build_handle()
    if not handle.enabled:
        print(
            json.dumps(
                {
                    "status": "disabled",
                    "reason": "tracing handle disabled (fail-open; see the WARNING above — no values)",
                }
            )
        )
        return 1

    async def go() -> list[object]:
        return await answer_order_status(
            handle,
            correlation_id=args.correlation_id,
            user_id=args.user_id,
            session_id=args.session_id,
            order_id="po-1",
            model_profile="fast",
            question=QUESTION,
        )

    events = asyncio.run(go())
    trace_id = Langfuse.create_trace_id(seed=args.correlation_id)
    handle.flush()
    handle.shutdown()
    print(
        json.dumps(
            {
                "status": "emitted",
                "trace_id": trace_id,
                "correlation_id": args.correlation_id,
                "user_id": args.user_id,
                "session_id": args.session_id,
                "answer": [str(event.text) for event in events],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
