"""The service-catalog client (published pattern resolution).

Resolves a service item's service spec → attached **published** fulfillment
pattern version (immutable; cached in-memory per execution environment — a
newly published version drives new plans with no redeployment, in-flight
plans keep their version, stamped at build time). M2M-authenticated read.
"""
