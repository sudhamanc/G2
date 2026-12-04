"""Contract-test harness setup for tests/contract/.

The contract tests exercise the Lambda handler directly through a WSGI
adapter (no AWS, no network), so ``galaxy_health`` must be importable
without installation. The service source is added to ``sys.path`` here.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Make the contract-test helpers (health_wsgi) importable.
sys.path.insert(0, str(Path(__file__).resolve().parent))
# Make the galaxy_health package importable without `uv sync` in the service.
sys.path.insert(0, str(ROOT / "services" / "health" / "src"))
