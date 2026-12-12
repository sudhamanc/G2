"""The M2M client-credentials seam (client-credentials grant).

Fetches the orchestration M2M token from the Cognito token endpoint using
``GALAXY_M2M_CLIENT_ID`` + the secret at ``GALAXY_M2M_SECRET_NAME``
(Secrets Manager only — never in code, env, logs or step results), with
in-memory caching and refresh. Used by the hub, upstream and catalog
clients.
"""
