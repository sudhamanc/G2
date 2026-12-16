"""Shared fixtures for the email-capture simulator tests."""

from __future__ import annotations

import os

# The Powertools Metrics namespace (the project-management conftest pattern —
# the global Metrics singleton serializes on add_metric and requires it; the
# tmf_handler factory emits HandlerInvocation on every request).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")
