"""Unit tests for the report PDF renderer (task 3.3 — design › §7 Renderer
choice, ADR-0019; threat-model R7/R11).

Render smoke (fpdf2 produces non-empty bytes starting with ``%PDF``), the
content-injection cases (markup/control characters in the rendered strings
stay inert and cannot forge content or break rendering), the length-cap
boundary (the task-1.3 caps bound the input; the renderer wraps, never
truncates) and the contained-error guarantee (a render failure raises
``PdfRenderError`` with no internal detail)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from project_management import pdf
from project_management.models import (
    CATEGORY_MAX_LEN,
    DESCRIPTION_MAX_LEN,
    PARTICIPANT_NAME_MAX_LEN,
    PLACE_NAME_MAX_LEN,
    JeopardyMilestone,
    JeopardySiteGroup,
    JeopardySummary,
    SnapshotMilestone,
    SnapshotProject,
    SnapshotRaItem,
    SnapshotSite,
    SnapshotUpcomingAppointment,
    StatusReportSnapshot,
    TimePeriod,
)

NOW = datetime(2027, 2, 10, tzinfo=UTC)


def _snapshot(**overrides: object) -> StatusReportSnapshot:
    payload: dict[str, object] = {
        "project": SnapshotProject(id="proj-1", name="Acme rollout", state="active"),
        "sites": [
            SnapshotSite(
                id="site-a",
                siteCode="site-a",
                siteName="Site A — HQ",
                rolledUpStatus="inProgress",
            )
        ],
        "milestones": [
            SnapshotMilestone(
                id="ms-2",
                name="Order completion",
                dueDate=datetime(2027, 3, 31, tzinfo=UTC),
                state="pending",
                jeopardy=True,
                jeopardyReason="order item oi-9 in jeopardy",
            )
        ],
        "jeopardySummary": JeopardySummary(
            customerProjectId="proj-1",
            bySite=[
                JeopardySiteGroup(
                    siteId="site-a",
                    siteCode="site-a",
                    siteName="Site A — HQ",
                    milestones=[
                        JeopardyMilestone(
                            id="ms-2",
                            name="Order completion",
                            jeopardyReason="order item oi-9 in jeopardy",
                            dueDate=datetime(2027, 3, 31, tzinfo=UTC),
                        )
                    ],
                )
            ],
        ),
        "openRaItems": [
            SnapshotRaItem(
                id="ra-1",
                raType="risk",
                title="Vendor delay",
                owner="pm-1",
                status="open",
                dueDate=None,
            )
        ],
        "upcomingAppointments": [
            SnapshotUpcomingAppointment(
                id="appt-1",
                siteId="site-a",
                category="siteSurvey",
                status="initialized",
                validFor=TimePeriod(
                    start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
                    end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
                ),
            )
        ],
    }
    payload.update(overrides)
    return StatusReportSnapshot.model_validate(payload)


# --------------------------------------------------------------------------
# Render smoke
# --------------------------------------------------------------------------


def test_render_smoke_produces_pdf_bytes() -> None:
    data = pdf.render_status_report(_snapshot())
    assert isinstance(data, bytes)
    assert len(data) > 0
    assert data.startswith(b"%PDF")
    assert data.rstrip().endswith(b"%%EOF")


def test_render_minimal_snapshot() -> None:
    """An empty snapshot still renders (the sections are optional)."""
    data = pdf.render_status_report(StatusReportSnapshot())
    assert data.startswith(b"%PDF")


# --------------------------------------------------------------------------
# Content injection (R7 — untrusted strings render as inert text)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "<b>bold</b> and <i>italic</i>",
        "<script>alert('xss')</script>",
        "{{7*7}} and ${7*7} and #{7*7}",
        "&amp; &lt;tag&gt; &#60;entity&#62;",
        "line\\none\\ttab",
        "back\\slash and 'quote' and \"dq\"",
        "unicode: café 中文 😀",
        "escapes: \\x00\\x1b[31mred\\x7f\\x85",
    ],
)
def test_markup_and_control_characters_render_inert(payload: str) -> None:
    """Markup/control characters in the rendered strings (site names — the
    place names, milestone names, jeopardy reasons, RAID text, categories)
    render as inert literal text: they cannot forge content (no HTML/markup
    interpretation) and cannot break rendering."""
    snapshot = _snapshot(
        sites=[
            SnapshotSite(
                id="site-a",
                siteCode="site-a",
                siteName=f"Site {payload}",
                rolledUpStatus="inProgress",
            )
        ],
        milestones=[
            SnapshotMilestone(
                id="ms-2",
                name=f"Milestone {payload}",
                dueDate=None,
                state="pending",
                jeopardy=True,
                jeopardyReason=f"reason {payload}",
            )
        ],
        openRaItems=[
            SnapshotRaItem(
                id="ra-1",
                raType="risk",
                title=f"Risk {payload}",
                owner=f"owner {payload}",
                status="open",
                dueDate=None,
            )
        ],
        upcomingAppointments=[
            SnapshotUpcomingAppointment(
                id="appt-1",
                siteId="site-a",
                category=f"cat {payload}"[:CATEGORY_MAX_LEN],
                status="initialized",
                validFor=TimePeriod(
                    start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
                    end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
                ),
            )
        ],
    )
    data = pdf.render_status_report(snapshot)
    assert data.startswith(b"%PDF")


def test_sanitize_text_strips_control_characters() -> None:
    """C0/C1/DEL control characters are stripped; ``\\n`` is kept as a line
    break and ``\\t`` becomes a space; non-latin-1 characters are replaced
    (the core font cannot encode them)."""
    # The ESC is stripped; the escape sequence's printable remainder stays
    # as INERT literal text (it can no longer act as a terminal escape).
    assert pdf.sanitize_text("a\x00b\x1b[31mc\x7fd\x85e") == "ab[31mcde"
    assert pdf.sanitize_text("keep\nnewline\ttab") == "keep\nnewline tab"
    assert pdf.sanitize_text("café") == "café"
    assert pdf.sanitize_text("中文") == "??"
    # Markup passes through as literal text (never interpreted).
    assert pdf.sanitize_text("<b>bold</b>") == "<b>bold</b>"


def test_renderer_never_uses_write_html() -> None:
    """The pin (R7): the renderer source never CALLS ``write_html`` (or
    enables ``markdown``) — plain-text APIs only. Checked on the AST, so
    the docstring's warning about write_html does not trip it."""
    import ast

    source = (
        Path(__file__).resolve().parent.parent / "src" / "project_management" / "pdf.py"
    ).read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else None
            assert name != "write_html", "pdf.py must never call write_html (R7)"
        if isinstance(node, ast.keyword) and node.arg == "markdown":
            raise AssertionError("pdf.py must never enable markdown (R7)")


# --------------------------------------------------------------------------
# Length-cap boundary (R11 — the task-1.3 caps bound the input)
# --------------------------------------------------------------------------


def test_length_cap_boundary_renders() -> None:
    """Strings at the task-1.3 caps (description 2000, category 128,
    participant name 200, place name 200) render without breaking: the
    caps bound the input at the API boundary; the renderer wraps within the
    page width and never truncates."""
    long_text = "x" * DESCRIPTION_MAX_LEN
    snapshot = _snapshot(
        sites=[
            SnapshotSite(
                id="site-a",
                siteCode="site-a",
                siteName="p" * PLACE_NAME_MAX_LEN,
                rolledUpStatus="inProgress",
            )
        ],
        milestones=[
            SnapshotMilestone(
                id="ms-2",
                name=long_text,  # the longest free-text field the snapshot carries
                dueDate=None,
                state="pending",
                jeopardy=True,
                jeopardyReason=long_text,
            )
        ],
        upcomingAppointments=[
            SnapshotUpcomingAppointment(
                id="appt-1",
                siteId="site-a",
                category="c" * CATEGORY_MAX_LEN,
                status="initialized",
                validFor=TimePeriod(
                    start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
                    end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
                ),
            )
        ],
    )
    data = pdf.render_status_report(snapshot)
    assert data.startswith(b"%PDF")
    # The caps themselves (the boundary models enforce them — the renderer
    # relies on them; pin the constants so a cap change is deliberate).
    assert (DESCRIPTION_MAX_LEN, CATEGORY_MAX_LEN) == (2000, 128)
    assert (PARTICIPANT_NAME_MAX_LEN, PLACE_NAME_MAX_LEN) == (200, 200)


# --------------------------------------------------------------------------
# Contained errors (R7 — a render failure carries no internal detail)
# --------------------------------------------------------------------------


def test_render_failure_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    """A render failure raises ``PdfRenderError`` with the fixed message —
    the original exception (which may carry the input or internal state)
    never escapes into the message."""

    def _boom(self: object) -> bytearray:
        raise RuntimeError("secret internal detail: snapshot payload here")

    monkeypatch.setattr(pdf.FPDF, "output", _boom, raising=True)
    with pytest.raises(pdf.PdfRenderError) as exc_info:
        pdf.render_status_report(_snapshot())
    assert str(exc_info.value) == "the report could not be rendered"
    assert "secret internal detail" not in str(exc_info.value)
    assert "snapshot payload" not in str(exc_info.value)
