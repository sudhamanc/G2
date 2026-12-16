"""Template rendering — pure ``{{token}}`` string substitution (design ›
Handlers › Templates; threat-model T-5/E-2).

**The no-execution guarantee:** substitution is pure string replacement from
a fixed context map — no expressions, no functions, no lookups beyond the
map, no network/file/code access (the same stance as the JSONata mappings'
guardrails). There is no ``eval``/``exec``/expression engine anywhere in
this module (pinned by a grep test).

- an **unknown** token renders as the empty string;
- a **malformed** token (unbalanced ``{{``) is a 400 at rule-write time
  (:func:`validate_template` — the rules validation layer calls it);
- rendering is pure and runs before the commit transaction's input
  preparation — the **stored** strings are the rendered ones (the
  announcement and the list never re-render).

Context map (pinned — design › Templates): ``order.id``, ``order.state``
(when the event carried it), ``project.id``, ``project.name``, ``task.id``,
``task.title``, ``task.dueDate``, ``event.type``, ``event.time``,
``correlation.id``, ``recipient.name``, ``category.label``,
``severity.label``.
"""

from __future__ import annotations

import re

__all__ = [
    "CATEGORY_LABELS",
    "SEVERITY_LABELS",
    "TemplateTokenError",
    "render",
    "validate_template",
]

#: A well-formed token: ``{{`` + a dotted/word token name + ``}}``.
_TOKEN_RE = re.compile(r"\{\{([A-Za-z0-9._]+)\}\}")

#: The brace scanner (for the balance check — ``{{`` opens, ``}}`` closes).
_BRACE_RE = re.compile(r"\{\{|\}\}")

#: The category labels (``category.label`` — human-readable, for templates).
CATEGORY_LABELS: dict[str, str] = {
    "jeopardy": "Jeopardy",
    "milestone-reached": "Milestone reached",
    "po-sent": "Order sent",
    "task-due": "Task due",
    "overdue": "Overdue",
    "at-risk": "At risk",
}

#: The severity labels (``severity.label``).
SEVERITY_LABELS: dict[str, str] = {
    "info": "Info",
    "warning": "Warning",
    "critical": "Critical",
}


class TemplateTokenError(ValueError):
    """A malformed template token (unbalanced ``{{``) — the rules validation
    layer maps it to a TMF 400 naming the field (rule-write time only)."""


def validate_template(template: str, *, field: str = "template") -> None:
    """Reject a template whose ``{{``/``}}`` braces are unbalanced.

    Every ``{{`` must have a matching ``}}`` after it (with no intervening
    ``{{``), and no ``}}`` may appear without an open ``{{``. An empty token
    (``{{}}``) is malformed. Raises :class:`TemplateTokenError` naming the
    field — the message never echoes the template content (rule bodies can
    carry recipient rosters; TM-4 logs field names, not values).
    """
    depth = 0
    for match in _BRACE_RE.finditer(template):
        if match.group() == "{{":
            if depth > 0:
                raise TemplateTokenError(f"{field}: unbalanced '{{{{' token")
            depth += 1
        else:  # "}}"
            if depth == 0:
                raise TemplateTokenError(f"{field}: unbalanced '}}}}' token")
            depth -= 1
    if depth != 0:
        raise TemplateTokenError(f"{field}: unbalanced '{{{{' token (missing '}}}}')")
    # An empty token name ({{}}) is malformed even when balanced.
    if "{{}}" in template:
        raise TemplateTokenError(f"{field}: empty token name")


def render(template: str, context: dict[str, str]) -> str:
    """Substitute every well-formed ``{{token}}`` from the fixed context map.

    Unknown tokens render as the empty string. Pure — no I/O, no execution.
    """

    def replace(match: re.Match[str]) -> str:
        return context.get(match.group(1), "")

    return _TOKEN_RE.sub(replace, template)
