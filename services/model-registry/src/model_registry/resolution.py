"""``resolveModelProfile`` — the agent-facing resolution operation (design
§3/§6, D2/D3 — task 4.3).

``GET /modelProfileResolution/{name}``: Cedar ``readModelRegistry`` (any
authenticated ``User``/``Client`` — D11/R3), then the D3 sequence — look up
by name, the three distinguishable failures (``404 ProfileNotFound`` /
``409 ProfileDeactivated`` / ``409 SecretReferenceMissing``), and the
runtime configuration. Resolution **never** returns a credential value,
never mutates the profile and never attempts a model call; the ``DescribeSecret``
existence check never fetches the value (R1/R3).
"""

from __future__ import annotations

from galaxy_common import TmfRequest, TmfResponse, db, tmf_handler
from galaxy_common.policy import authorize

from model_registry import config, deps, domain, repository, tmf_helpers

__all__ = ["resolve_model_profile", "resolve_model_profile_handler"]

_READ_ACTION = "readModelRegistry"
# The identity-stack schema's entity type for a profile (readModelRegistry
# appliesTo ModelProfile/AgentModelBinding — review-code-3; the schema
# declares no "ModelRegistry" type).
_REGISTRY_RESOURCE = "ModelProfile"

#: The contract's ``ModelProfileName`` bounds (minLength 1, maxLength 128).
_NAME_MAX_LEN = 128


def resolve_model_profile(request: TmfRequest) -> TmfResponse:
    """``GET /modelProfileResolution/{name}``."""
    name = tmf_helpers.path_segment(request, "modelProfileResolution")
    if name is None or not name or len(name) > _NAME_MAX_LEN:
        raise domain.invalid_input(
            "a profile name path segment (1-128 characters) is required"
        )
    # Any authenticated caller (User or Client) — the agents resolve through
    # the runtime's service identity (D11/R3).
    authorize(
        action=_READ_ACTION,
        resource=_REGISTRY_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    row = db.transaction(
        lambda conn: repository.get_profile_by_name(conn, name),
        provider=deps.get_provider(),
    )

    def describe(reference: str) -> None:
        # Existence/readability only — never the value (R1/R3).
        deps.get_secrets().describe_secret(SecretId=reference)

    configuration = domain.resolve_runtime_configuration(
        name, row, describe_secret=describe
    )
    return TmfResponse(200, configuration)


resolve_model_profile_handler = tmf_handler(
    resolve_model_profile,
    handler_name="modelProfileResolution.resolve",
    auth=config.auth_config(),
)
