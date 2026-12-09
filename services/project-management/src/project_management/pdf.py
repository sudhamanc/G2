"""The report PDF renderer (design › §7 Renderer choice, ADR-0019 — task
3.3): **fpdf2**, pure Python, no native dependencies, Lambda-bundle
friendly.

Security rules (threat-model R7/R11 — the renderer consumes untrusted
strings: participant names, place names, descriptions, RAID text and
jeopardy reasons are caller- or projection-supplied):

- **Plain-text APIs only** — ``cell`` / ``multi_cell`` with ``markdown``
  left at its default (off). **Never** ``write_html``, never template or
  markup interpretation of an untrusted string: a ``<b>``/``<script>``/
  ``{{...}}`` sequence renders as **inert literal text**, it cannot forge
  content or break rendering.
- **Control-character stripping** — every rendered string passes through
  :func:`sanitize_text`: control characters (C0/C1, DEL) are stripped
  (``\\n`` is kept as a line break, ``\\t`` becomes a space) and characters
  outside the core font's latin-1 range are replaced, so no input can
  inject terminal escapes or break the PDF structure.
- **Bounding** — input length is bounded by the task-1.3 Pydantic caps at
  the API boundary (``description`` 2000, ``category`` 128, participant
  ``name`` 200 / ``role`` 128, place ``name`` 200); the renderer relies on
  those caps and wraps text within the page width.
- **Contained errors** — any render failure raises :class:`PdfRenderError`
  with **no internal detail**; the handler maps it to a TMF 500
  (design › §9 error model). The exception text never carries the input,
  the snapshot or a stack trace.
"""

from __future__ import annotations

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from project_management.models import StatusReportSnapshot

__all__ = ["PdfRenderError", "render_status_report", "sanitize_text"]

#: The core font family (Helvetica — latin-1; fpdf2's built-in core font,
#: no font file to bundle).
_FONT_FAMILY = "helvetica"

#: Page geometry (A4 portrait, 15 mm margins — the showcase layout).
_MARGIN_MM = 15.0
_LINE_MM = 6.0
_TITLE_MM = 10.0
_SECTION_MM = 8.0


class PdfRenderError(Exception):
    """A contained render failure (R7): the handler maps it to a TMF 500
    with **no internal detail** — the message never carries the input, the
    snapshot or a stack trace."""


def sanitize_text(text: str) -> str:
    """Make one untrusted string safe to render:

    - strip control characters (C0 ``\\x00-\\x1f`` except ``\\n``/``\\t``,
      C1 ``\\x80-\\x9f``, DEL ``\\x7f``) — ``\\n`` is kept as a line break,
      ``\\t`` becomes a space;
    - replace characters outside the core font's latin-1 range (the core
      font cannot encode them — fpdf2 would raise), so the text renders as
      inert ``?`` instead of breaking the render.

    Markup sequences (``<b>``, ``{{...}}``, ``&amp;``) are **not**
    interpreted — they pass through as literal text (the plain-text APIs
    never parse them)."""
    cleaned: list[str] = []
    for char in text:
        code = ord(char)
        if code == 0x0A:  # \n — a line break inside multi_cell
            cleaned.append(char)
        elif code == 0x09:  # \t — becomes a space
            cleaned.append(" ")
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            continue  # strip every other control character
        else:
            cleaned.append(char)
    joined = "".join(cleaned)
    # The core font encodes latin-1 only: replace (never drop silently —
    # the reader sees a deterministic '?') the rest.
    return joined.encode("latin-1", "replace").decode("latin-1")


def _text(pdf: FPDF, text: str | None) -> str:
    """The sanitized text for one rendered value (``None`` → empty)."""
    if text is None:
        return ""
    return sanitize_text(str(text))


def _section(pdf: FPDF, heading: str) -> None:
    pdf.set_font(_FONT_FAMILY, "B", 12)
    pdf.multi_cell(
        0,
        _SECTION_MM,
        _text(pdf, heading),
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )
    pdf.set_font(_FONT_FAMILY, "", 10)


def _row(pdf: FPDF, text: str) -> None:
    pdf.multi_cell(
        0,
        _LINE_MM,
        text,
        align="L",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )


def render_status_report(snapshot: StatusReportSnapshot) -> bytes:
    """Render the report snapshot to PDF bytes (the export path, D5).

    Plain-text APIs only (R7): every string — project name, site names,
    milestone names, jeopardy reasons, RAID titles, participant/place
    names — goes through :func:`sanitize_text` and is written with
    ``cell``/``multi_cell``; no markup is ever interpreted. Any failure is
    contained in :class:`PdfRenderError` (no internal detail)."""
    try:
        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=_MARGIN_MM)
        pdf.set_margins(_MARGIN_MM, _MARGIN_MM, _MARGIN_MM)
        pdf.add_page()
        pdf.set_font(_FONT_FAMILY, "B", 16)
        pdf.multi_cell(
            0,
            _TITLE_MM,
            "Project Status Report",
            align="L",
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
        )
        pdf.set_font(_FONT_FAMILY, "", 10)

        project = snapshot.project
        if project is not None:
            _section(pdf, "Project")
            if project.name:
                _row(pdf, f"Name: {_text(pdf, project.name)}")
            if project.state:
                _row(pdf, f"State: {_text(pdf, project.state)}")

        if snapshot.sites:
            _section(pdf, "Sites")
            for site in snapshot.sites:
                parts = [
                    _text(pdf, site.siteCode),
                    _text(pdf, site.siteName),
                    f"status: {_text(pdf, site.rolledUpStatus)}",
                ]
                _row(pdf, " | ".join(part for part in parts if part))

        if snapshot.milestones:
            _section(pdf, "Milestones")
            for milestone in snapshot.milestones:
                parts = [_text(pdf, milestone.name)]
                if milestone.dueDate is not None:
                    parts.append(f"due: {milestone.dueDate.date().isoformat()}")
                if milestone.jeopardy:
                    parts.append(f"IN JEOPARDY: {_text(pdf, milestone.jeopardyReason)}")
                _row(pdf, " | ".join(part for part in parts if part))

        jeopardy = snapshot.jeopardySummary
        if jeopardy is not None and jeopardy.bySite:
            _section(pdf, "Jeopardy summary")
            for group in jeopardy.bySite:
                _row(pdf, f"Site {_text(pdf, group.siteCode)}: ")
                for at_risk in group.milestones:
                    _row(
                        pdf,
                        f"  - {_text(pdf, at_risk.name)}: "
                        f"{_text(pdf, at_risk.jeopardyReason)}",
                    )

        if snapshot.openRaItems:
            _section(pdf, "Open RAID items")
            for item in snapshot.openRaItems:
                parts = [
                    _text(pdf, item.raType),
                    _text(pdf, item.title),
                    f"owner: {_text(pdf, item.owner)}",
                    f"status: {_text(pdf, item.status)}",
                ]
                _row(pdf, " | ".join(part for part in parts if part))

        if snapshot.upcomingAppointments:
            _section(pdf, "Upcoming appointments")
            for appointment in snapshot.upcomingAppointments:
                window = appointment.validFor
                window_text = (
                    f"{window.start.isoformat()} - {window.end.isoformat()}"
                    if window is not None
                    else ""
                )
                parts = [
                    _text(pdf, appointment.category),
                    f"status: {_text(pdf, appointment.status)}",
                    window_text,
                ]
                _row(pdf, " | ".join(part for part in parts if part))

        return bytes(pdf.output())
    except Exception as exc:  # contained by design (R7)
        # The handler maps PdfRenderError to a TMF 500 with no internal
        # detail; the original exception text never escapes (it may carry
        # the input or internal state).
        raise PdfRenderError("the report could not be rendered") from exc
