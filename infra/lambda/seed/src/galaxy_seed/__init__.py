"""Galaxy seed custom resource (add-identity-access task 5.6).

Idempotent (get-or-create everywhere) seed of the demo environment: the
``admin`` and ``customerProjectManager`` groups, an admin user and a PM user
(generated passwords → Secrets Manager, status mirrored in DSQL), customers A and
B, demo records for both, and the PM→customer-A assignment. Standalone: it does
not import ``galaxy_common`` (its own :mod:`galaxy_seed.secrets_guard` mirrors
the py-common redaction + ``assert_no_secrets`` behaviour).
"""
