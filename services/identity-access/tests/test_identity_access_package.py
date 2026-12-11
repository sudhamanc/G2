"""Skeleton smoke test: the package imports cleanly (task 1.1 of add-identity-access)."""

import identity_access


def test_package_imports() -> None:
    assert identity_access.__doc__ is not None
    assert "identity-access" in identity_access.__doc__
