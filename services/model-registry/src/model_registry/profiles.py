"""The eight model-profile handlers (design §1/§9 — task 4.2).

``listModelProfile`` / ``getModelProfile`` (any authenticated),
``createModelProfile`` / ``patchModelProfile`` / ``deleteModelProfile`` /
``activateModelProfile`` / ``deactivateModelProfile`` / ``testModelProfile``
(admin, Cedar-gated). Every mutation writes the profile change, the audit row
and the outbox row in **one** DSQL transaction and publishes after commit.
"""
