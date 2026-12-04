"""Test configuration for the identity-access test suite.

Sets ``GALAXY_ALLOW_TESTING_IMPORT`` so test modules may import
``galaxy_common.testing`` (the TM-05 guard accepts it inside pytest runs
too, but the explicit marker keeps collection-time imports warning-free).
"""

import os

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
