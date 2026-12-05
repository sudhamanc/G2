"""The demonstration publisher/consumer pair (tasks 5.1/5.2 — second dispatch).

Sample data owned by this capability (not a simulator): the demo publisher
writes ``demo_outbox`` rows and publishes via the hub boundary as
``urn:galaxy:demo`` (D10); the demo consumer dedupes on ``eventId`` and
carries the controllable fault flag. Implemented in the second build
dispatch (tasks 3.5–5.2).
"""
