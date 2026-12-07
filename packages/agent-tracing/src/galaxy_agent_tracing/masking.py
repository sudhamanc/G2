"""Export-stage masking hook (design › Masking).

``galaxy_mask_otel_spans`` is the Python ``mask_otel_spans`` hook: it runs at
export on raw OTel span attributes (covering third-party ADK instrumentation
spans too). Fail-closed: an internal error RAISES and the SDK drops the batch
(lose observability, never leak). The pattern list MASK_PATTERNS is the shared
artifact mirrored verbatim in the factory plugin's masking.ts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult


def galaxy_mask_otel_spans(
    *, params: MaskOtelSpansParams
) -> MaskOtelSpansResult | None:
    """Mask every string attribute of every span in the batch (task 2.3)."""
    raise NotImplementedError
