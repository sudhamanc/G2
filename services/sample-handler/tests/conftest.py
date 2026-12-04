"""Test configuration for the sample-handler suite.

Sets the environment the sample-handler module reads at import time (it builds
its idempotent handler on import) and allows the test-only ``galaxy_common.testing``
import (TM-05). pytest imports conftest.py before test modules, so these are in
place before ``galaxy_sample_handler`` is imported.
"""

import os

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "sample-idempotency-test")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-sample-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "Galaxy")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
