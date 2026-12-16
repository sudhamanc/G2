"""The OSO vendor profile (design §4, §7 — task 6.1).

Everything that differs between the two voices: the ``provisioningJobs``
resource (``pj-`` ids), the OSO status vocabulary
(``pending → accepted → designed → in-progress → …``), the
``PROVISIONING_FAILED`` in-flight failure code and the 9 seeded work types
(DIA, SD-WAN, broadband × activation/termination/amend). Demo pacing: the
full progression completes in ~9–13 s.
"""

from __future__ import annotations

from fulfillment_core.profile import VendorProfile, WorkTypeDef

__all__ = ["OSO_PROFILE"]

OSO_PROFILE = VendorProfile(
    system_id="oso",
    resource_name="provisioningJob",
    collection_key="provisioningJobs",
    cancel_collection_key="provisioningJobCancellations",
    id_prefix="pj-",
    status_vocabulary=(
        "pending",
        "accepted",
        "designed",
        "in-progress",
        "completed",
        "failed",
        "cancelled",
    ),
    failure_error_code="PROVISIONING_FAILED",
    work_types=(
        WorkTypeDef(
            name="dia-activation",
            kind="activate",
            service_category="dia",
            status_progression=(
                "pending",
                "accepted",
                "designed",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 2000, 4500, 8000, 11000),
            description="DIA circuit activation per site.",
        ),
        WorkTypeDef(
            name="dia-termination",
            kind="terminate",
            service_category="dia",
            status_progression=("pending", "accepted", "in-progress", "completed"),
            step_durations_ms=(0, 2500, 6000, 9500),
            description="DIA circuit termination per site.",
        ),
        WorkTypeDef(
            name="dia-amend",
            kind="amend",
            service_category="dia",
            status_progression=(
                "pending",
                "accepted",
                "designed",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 2000, 5000, 9000, 12000),
            description="DIA circuit amendment per site.",
        ),
        WorkTypeDef(
            name="sdwan-activation",
            kind="activate",
            service_category="sdwan",
            status_progression=(
                "pending",
                "accepted",
                "designed",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 2500, 5000, 8500, 11500),
            description="SD-WAN service activation per site.",
        ),
        WorkTypeDef(
            name="sdwan-termination",
            kind="terminate",
            service_category="sdwan",
            status_progression=("pending", "accepted", "in-progress", "completed"),
            step_durations_ms=(0, 2000, 5500, 9000),
            description="SD-WAN service termination per site.",
        ),
        WorkTypeDef(
            name="sdwan-amend",
            kind="amend",
            service_category="sdwan",
            status_progression=(
                "pending",
                "accepted",
                "designed",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 3000, 6000, 9500, 12500),
            description="SD-WAN service amendment per site.",
        ),
        WorkTypeDef(
            name="broadband-activation",
            kind="activate",
            service_category="broadband",
            status_progression=("pending", "accepted", "in-progress", "completed"),
            step_durations_ms=(0, 2000, 6500, 10000),
            description="Broadband circuit activation per site.",
        ),
        WorkTypeDef(
            name="broadband-termination",
            kind="terminate",
            service_category="broadband",
            status_progression=("pending", "accepted", "in-progress", "completed"),
            step_durations_ms=(0, 2500, 6000, 9500),
            description="Broadband circuit termination per site.",
        ),
        WorkTypeDef(
            name="broadband-amend",
            kind="amend",
            service_category="broadband",
            status_progression=(
                "pending",
                "accepted",
                "designed",
                "in-progress",
                "completed",
            ),
            step_durations_ms=(0, 2000, 5500, 9000, 13000),
            description="Broadband circuit amendment per site.",
        ),
    ),
)

# Validated at import (design §4): every progression starts pending, ends
# terminal and stays inside the vocabulary.
OSO_PROFILE.validate()
