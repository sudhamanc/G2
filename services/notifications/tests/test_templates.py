"""Template tests (task 3.1 — design › Handlers › Templates; threat-model
T-5/E-2): substitution, unknown-token-empty, malformed-token rejection, and
the no-execution guarantee (a grep proving no eval/exec/expression engine
exists in the module)."""

from __future__ import annotations

from pathlib import Path

import pytest

from notifications import templates

SOURCE = Path(templates.__file__).read_text(encoding="utf-8")


def test_substitution_from_the_fixed_context_map() -> None:
    context = {
        "order.id": "po-1",
        "order.state": "acknowledged",
        "project.id": "proj-1",
        "project.name": "Site rollout",
        "task.id": "t-2",
        "task.title": "Cutover",
        "task.dueDate": "2026-12-20",
        "event.type": "PlanJeopardyRaisedEvent",
        "event.time": "2026-12-14T10:00:00Z",
        "correlation.id": "corr-abc-123",
        "recipient.name": "pm-1",
        "category.label": "Jeopardy",
        "severity.label": "Warning",
    }
    rendered = templates.render(
        "Order {{order.id}} ({{order.state}}) project {{project.id}}/{{project.name}} "
        "task {{task.id}} {{task.title}} due {{task.dueDate}} event {{event.type}} "
        "{{event.time}} corr {{correlation.id}} to {{recipient.name}} "
        "{{category.label}}/{{severity.label}}",
        context,
    )
    assert rendered == (
        "Order po-1 (acknowledged) project proj-1/Site rollout "
        "task t-2 Cutover due 2026-12-20 event PlanJeopardyRaisedEvent "
        "2026-12-14T10:00:00Z corr corr-abc-123 to pm-1 "
        "Jeopardy/Warning"
    )


def test_unknown_token_renders_empty() -> None:
    assert templates.render("Hello {{recipient.name}}!", {}) == "Hello !"
    assert templates.render("{{unknown.token}}", {"other": "x"}) == ""


def test_multiple_occurrences_all_substituted() -> None:
    assert (
        templates.render("{{order.id}}-{{order.id}}", {"order.id": "po-1"})
        == "po-1-po-1"
    )


def test_malformed_token_unbalanced_open() -> None:
    with pytest.raises(templates.TemplateTokenError):
        templates.validate_template(
            "Order {{order.id is due", field="inAppBodyTemplate"
        )


def test_malformed_token_unbalanced_close() -> None:
    with pytest.raises(templates.TemplateTokenError):
        templates.validate_template(
            "Order }} order.id {{", field="emailSubjectTemplate"
        )


def test_malformed_token_empty_name() -> None:
    with pytest.raises(templates.TemplateTokenError):
        templates.validate_template("Empty {{}} token")


def test_well_formed_templates_pass() -> None:
    templates.validate_template("Order {{order.id}} ({{event.time}})")
    templates.validate_template("No tokens at all")


def test_error_message_names_the_field_not_the_content() -> None:
    """TM-4 family: the rejection names the field; the message never echoes
    the template content (rule bodies can carry recipient rosters)."""
    with pytest.raises(templates.TemplateTokenError) as excinfo:
        templates.validate_template(
            "secret roster {{pm-1, pm-2 broken", field="inAppBodyTemplate"
        )
    assert "inAppBodyTemplate" in str(excinfo.value)
    assert "pm-1" not in str(excinfo.value)


def test_no_execution_engine_in_the_module() -> None:
    """The no-execution guarantee (T-5/E-2): no eval/exec/compile/expression
    engine anywhere in the module — pure string substitution only."""
    lowered = SOURCE.lower()
    for forbidden in ("eval(", "exec(", "jinja", "format_map", "subprocess"):
        assert forbidden not in lowered, forbidden
    # The only re usage is the token scanner + the brace balance scanner.
    assert SOURCE.count("re.compile") == 2


def test_render_is_pure_no_side_effects() -> None:
    """Rendering twice with the same context yields the same string (pure)."""
    context = {"order.id": "po-1"}
    first = templates.render("{{order.id}}", context)
    second = templates.render("{{order.id}}", context)
    assert first == second == "po-1"
    # The context is not mutated.
    assert context == {"order.id": "po-1"}
