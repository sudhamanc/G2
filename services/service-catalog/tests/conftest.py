"""Test configuration: opt in to the TEST-ONLY galaxy_common.testing fakes (TM-05)."""

from __future__ import annotations

import os

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
