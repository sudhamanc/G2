"""Test configuration for the galaxy_common test suite.

Sets ``GALAXY_ALLOW_TESTING_IMPORT`` so test modules may import
``galaxy_common.testing`` without tripping the TM-05 import-time warning.
(The warning is still exercised explicitly in ``test_testing.py`` via a
subprocess with a clean environment.)
"""

import os

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
