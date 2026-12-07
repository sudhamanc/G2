"""Mapping CRUD/lifecycle + the JSONata evaluation core (design §3.6, §7).

``createMapping`` (``proposed`` — the future agent's write path),
``createMappingVersion``, ``activateMapping`` (from ``proposed`` only),
``retireMapping``, list/get. Compile validation at save
(``400 InvalidMappingExpression``); evaluation at call time with
``timeout=GALAXY_MAPPING_TIMEOUT_MS``, ``stack=500``,
``sequence=100000``; data-only — secrets are injected at the transport
layer, never in the mapping input.
"""
