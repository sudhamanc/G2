"""The Cosmos vendor profile (design §4, §7 — task 6.1).

Everything that differs between the two voices: the ``workOrders`` resource
(``wo-`` ids), the Cosmos status vocabulary, the ``FULFILLMENT_FAILED``
in-flight failure code and the 6 seeded work types (OTT-security and
third-party × activation/termination/amend). Demo pacing: the full
progression completes in ~9–13 s.
"""

from __future__ import annotations

from fulfillment_core.profile import VendorProfile, WorkTypeDef

__all__ = ["COSMO_PROFILE"]

COSMO_PROFILE = VendorProfile(
    system_id="cosmos",
    resource_name="workOrder",
    collection_key="workOrders",
    cancel_collection_key="workOrderCancellations",
    id_prefix="wo-",
    status_vocabulary=(
        "pending",
        "received",
        "scheduled",
        "in-progress",
        "completed",
        "failed",
        "cancelled",
    ),
    failure_error_code="FULFILLMENT_FAILED",
    work_types=(
        WorkTypeDef(
            name="ott-security-activation",
            kind="activate",
            service_category="ott-security",
            status_progression=(
                "pending",
                "received",
                "scheduled",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 2000, 4000, 7000, 10000),
            description="OTT security package activation per site.",
        ),
        WorkTypeDef(
            name="ott-security-termination",
            kind="terminate",
            service_category="ott-security",
            status_progression=("pending", "received", "in-progress", "completed"),
            step_durations_ms=(0, 2500, 5500, 9000),
            description="OTT security package termination per site.",
        ),
        WorkTypeDef(
            name="ott-security-amend",
            kind="amend",
            service_category="ott-security",
            status_progression=(
                "pending",
                "received",
                "scheduled",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 2000, 6000, 8000, 11000),
            description="OTT security package amendment per site.",
        ),
        WorkTypeDef(
            name="third-party-activation",
            kind="activate",
            service_category="third-party",
            status_progression=("pending", "received", "in-progress", "completed"),
            step_durations_ms=(0, 2500, 6000, 9000),
            description="Third-party product activation per site.",
        ),
        WorkTypeDef(
            name="third-party-termination",
            kind="terminate",
            service_category="third-party",
            status_progression=("pending", "received", "in-progress", "completed"),
            step_durations_ms=(0, 2000, 5500, 9000),
            description="Third-party product termination per site.",
        ),
        WorkTypeDef(
            name="third-party-amend",
            kind="amend",
            service_category="third-party",
            status_progression=(
                "pending",
                "received",
                "scheduled",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 3000, 7000, 9000, 12000),
            description="Third-party product amendment per site.",
        ),
    ),
)

# Validated at import (design §4): every progression starts pending, ends
# terminal and stays inside the vocabulary.
COSMO_PROFILE.validate()
