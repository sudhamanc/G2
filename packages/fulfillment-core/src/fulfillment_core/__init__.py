"""galaxy-fulfillment-core — the shared fulfillment-simulator engine
(add-fulfillment-simulators, design §4).

The Cosmos and OSO simulators are thin shells over this library,
parameterized by a :class:`fulfillment_core.profile.VendorProfile`. One
suite, two voices: the conformance suite (``tests/conformance.py``) runs
against both profiles.
"""
