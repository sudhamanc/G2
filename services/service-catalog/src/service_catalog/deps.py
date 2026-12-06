"""Injectable dependency seams (design › Handlers — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, the
product-catalog client, the known-systems registry, the transition sink (events,
task 5.1) and the hub publisher (task 5.2) — is reached through a module-level
seam that unit tests replace with a fake. In production the seams are ``None``
and the real implementation is built lazily on first use (``None`` for the DSQL
provider makes :func:`galaxy_common.db.transaction` read ``GALAXY_DSQL_*``).
"""

from __future__ import annotations

import os
from typing import Any

from galaxy_common.db import ConnectionProvider
from galaxy_common.events import HubPublisher, Publisher
from galaxy_common.policy import PolicyClient

from service_catalog import config
from service_catalog.common import TransitionSink
from service_catalog.evaluation import EvaluationService
from service_catalog.known_systems import ConfigKnownSystems, KnownSystems
from service_catalog.patterns import DryRunService, PatternService
from service_catalog.product_catalog_client import (
    ProductCatalogClient,
    ProductCatalogPort,
    ProductSpecView,
)
from service_catalog.repository import Repository
from service_catalog.rules import RuleService
from service_catalog.specs import SpecService

__all__ = [
    "dry_run_service",
    "evaluation_service",
    "get_catalog",
    "get_known_systems",
    "get_provider",
    "get_publisher",
    "get_secrets",
    "get_sink",
    "get_vp_client",
    "pattern_service",
    "repository",
    "reset",
    "rule_service",
    "set_catalog",
    "set_known_systems",
    "set_provider",
    "set_publisher",
    "set_secrets",
    "set_sink",
    "set_vp_client",
    "spec_service",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_catalog: ProductCatalogPort | None = None
_known: KnownSystems | None = None
_sink: TransitionSink | None = None
_publisher: Publisher | None = None
_secrets: Any | None = None


def get_provider() -> ConnectionProvider | None:
    return _provider


def set_provider(provider: ConnectionProvider | None) -> None:
    global _provider
    _provider = provider


def get_vp_client() -> PolicyClient | None:
    return _vp_client


def set_vp_client(client: PolicyClient | None) -> None:
    global _vp_client
    _vp_client = client


def get_catalog() -> ProductCatalogPort:
    """The product-catalog client (fixed ``GALAXY_PRODUCT_CATALOG_URL``)."""
    global _catalog
    if _catalog is None:
        _catalog = ProductCatalogClient(config.product_catalog_url())
    return _catalog


def set_catalog(catalog: ProductCatalogPort | None) -> None:
    global _catalog
    _catalog = catalog


def get_known_systems() -> KnownSystems:
    global _known
    if _known is None:
        _known = ConfigKnownSystems.from_env()
    return _known


def set_known_systems(known: KnownSystems | None) -> None:
    global _known
    _known = known


def get_sink() -> TransitionSink | None:
    """The injected transition sink override (tests); ``None`` → the real outbox sink."""
    return _sink


def set_sink(sink: TransitionSink | None) -> None:
    global _sink
    _sink = sink


def get_publisher() -> Publisher | None:
    """The hub publisher: the injected one, else a lazy :class:`HubPublisher` (M2M token)
    when ``GALAXY_HUB_PUBLISH_URL`` is set, else ``None`` (the sweeper publishes)."""
    global _publisher
    if _publisher is None:
        url = os.environ.get("GALAXY_HUB_PUBLISH_URL", "")
        if url:
            from service_catalog import m2m

            _publisher = HubPublisher(token_provider=m2m.m2m_token_provider(), url=url)
    return _publisher


def set_publisher(publisher: Publisher | None) -> None:
    global _publisher
    _publisher = publisher


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3; reads the M2M client secret)."""
    global _secrets
    if _secrets is None:
        import boto3

        _secrets = boto3.client("secretsmanager", region_name="us-east-2")
    return _secrets


def set_secrets(client: Any | None) -> None:
    global _secrets
    _secrets = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    set_provider(None)
    set_vp_client(None)
    set_catalog(None)
    set_known_systems(None)
    set_sink(None)
    set_publisher(None)
    set_secrets(None)


# -- service factories (cheap; one set per invocation) --------------------------


def repository() -> Repository:
    return Repository(get_provider())


def _sink_for(unit_of_work: Repository) -> TransitionSink:
    """The injected sink, else a per-request :class:`OutboxSink` listening to ``unit_of_work``."""
    if _sink is not None:
        return _sink
    from service_catalog.events import OutboxSink

    outbox = OutboxSink(publisher=get_publisher, provider=get_provider())
    unit_of_work.add_listener(outbox)
    return outbox


def spec_service() -> SpecService:
    unit_of_work = repository()
    return SpecService(unit_of_work, sink=_sink_for(unit_of_work))


def pattern_service() -> PatternService:
    unit_of_work = repository()
    return PatternService(
        unit_of_work, get_known_systems(), sink=_sink_for(unit_of_work)
    )


def dry_run_service() -> DryRunService:
    return DryRunService(repository(), get_known_systems())


class _LazyCatalog:
    """Resolves the product-catalog client on first use (reads never need it)."""

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        return get_catalog().get_product_spec(
            spec_id,
            authorization=authorization,
            correlation_id=correlation_id,
            traceparent=traceparent,
        )


def rule_service() -> RuleService:
    unit_of_work = repository()
    return RuleService(unit_of_work, _LazyCatalog(), sink=_sink_for(unit_of_work))


def evaluation_service() -> EvaluationService:
    return EvaluationService(repository())
