"""Onboarding-wizard backend (design §7, D14).

OpenAPI upload with the F-05 guards (1 MiB cap before parsing,
alias/depth guards, ``^3\\.`` + ``paths`` check), S3 storage with
per-system version assignment, safe retrieval (explicit content type +
``X-Content-Type-Options: nosniff``) and the test call through the
identical invoke pipeline with the F-08 audit (structured log +
``HubTestCall`` metric).
"""
