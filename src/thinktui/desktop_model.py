"""Desktop planning operations shared by the project and analysis views."""

from copy import deepcopy
from dataclasses import replace

from . import methods as _methods  # noqa: F401 -- register the complete method catalog
from .core import ASSUMPTION_STATUSES, METHODS, Session
from .form_model import FormField, has_illustrative_judgments, normalize_ids, schema_for
from .planning import continue_workflow, planned_next, transfer
from .snapshot_validation import validate_state

LINK_KEYS = ("source_session_id", "workflow_id", "workflow_goal", "workflow_steps", "workflow_index")


def is_reviewed(session):
    return bool(session.completed_at) and not has_illustrative_judgments(session.method_id, session.method_state)


def pending_handoff(source, sessions):
    """Find a route's next actionable step, never duplicating an already-started stage."""
    target = planned_next(source)
    if not target or not source.method_state.get("workflow_id") or not is_reviewed(source):
        return None
    state = source.method_state
    if any(
        saved.method_state.get("workflow_id") == state["workflow_id"]
        and saved.method_state.get("workflow_index", -1) > state["workflow_index"]
        for saved in sessions
    ):
        return None
    try:
        continue_workflow(source)  # Check the real handoff requirements without saving a draft.
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None
    return target


def next_draft(store, source, target):
    """Return an existing linked draft, or prepare a new one for explicit confirmation."""
    candidates = store.sessions(source.project_id)
    if target == planned_next(source):
        draft = continue_workflow(source)
        existing = next(
            (
                s
                for s in candidates
                if s.method_state.get("workflow_id") == draft.method_state["workflow_id"]
                and s.method_state.get("workflow_index") == draft.method_state["workflow_index"]
            ),
            None,
        )
    else:
        existing = next(
            (
                s
                for s in candidates
                if target == "sensitivity"
                and s.method_id == target
                and s.method_state.get("source_session_id") == source.id
            ),
            None,
        )
        draft = (
            None
            if existing
            else Session(
                project_id=source.project_id,
                method_id=target,
                title=f"{source.title} · {METHODS[target].name}",
                problem_statement=source.problem_statement,
                objective=source.objective,
                method_state=transfer(source, target),
            )
        )
    return existing or draft, bool(existing)


def text_field(key, title, *, long=True):
    return FormField(key, title, kind="long_text" if long else "text", multiline=long)


JOURNAL_NOW = (
    text_field("decision", "Decision to make"),
    FormField("decision_date", "Decision date (YYYY-MM-DD)", kind="date", optional=True),
    text_field("context", "Decision context"),
    text_field("alternatives", "Alternatives considered"),
    text_field("chosen", "Chosen option", long=False),
    text_field("rationale", "Why this choice?"),
    text_field("expected_outcome", "Expected outcome"),
    FormField("confidence", "Confidence (0–100)", kind="int", minimum=0, maximum=100, optional=True),
    text_field("assumptions", "Important assumptions"),
    text_field("risks", "Risks"),
    FormField("review_date", "Review date (YYYY-MM-DD)", kind="date", optional=True),
)
JOURNAL_LATER = (text_field("actual_outcome", "Actual outcome"), text_field("lessons", "Lessons learned"))


def worksheet_fields(method):
    if method in ("assumptions", "premortem"):
        assumption = method == "assumptions"
        children = (
            text_field("statement", "Assumption" if assumption else "What went wrong?"),
            FormField(
                "confidence" if assumption else "likelihood",
                "Confidence (0–100)" if assumption else "Likelihood (0–100)",
                kind="int",
                minimum=0,
                maximum=100,
            ),
            FormField("impact", "Impact (1–10)", kind="int", minimum=1, maximum=10),
        )
        if assumption:
            children += (
                text_field("basis", "Why do you believe it?"),
                text_field("action", "Validation test"),
                text_field("change_mind", "Disproved if…"),
                FormField("status", "Test result", kind="choice", choices=ASSUMPTION_STATUSES),
            )
        else:
            children += (
                text_field("category", "Cause cluster", long=False),
                text_field("action", "Preventive action"),
                text_field("owner", "Owner", long=False),
                text_field("warning_sign", "Early warning sign"),
            )
        return (
            FormField(
                "entries",
                "Assumptions" if assumption else "Failure modes",
                kind="rows",
                children=children,
                item_label="assumption" if assumption else "failure mode",
            ),
        )
    return schema_for(method)


def ranked_risk_entries(method_id, entries):
    """Return source row indices in local risk order, then unrated drafts in saved order."""
    method = METHODS[method_id]
    positions = {id(entry): index for index, entry in enumerate(entries)}
    rated = [entry for entry in entries if not method.validate({"entries": [entry]})]
    result_key = "priorities" if method_id == "assumptions" else "risks"
    ranked = method.calculate({"entries": rated})[result_key] if rated else []
    indices = [positions[id(entry)] for entry in ranked]
    rated_indices = set(indices)
    return [(i, True) for i in indices] + [(i, False) for i in range(len(entries)) if i not in rated_indices]


def state_with_draft(session, state):
    """Validate shape and protect handoff identity before any draft is committed."""
    if not isinstance(state, dict):
        raise ValueError("Worksheet data must be a JSON object.")
    if any(session.method_state.get(k) != state.get(k) for k in LINK_KEYS):
        raise ValueError("Keep source and workflow links unchanged. Duplicate this analysis to work independently.")
    state = normalize_ids(deepcopy(state))
    if session.method_state.get("_example_loaded"):
        state["_example_loaded"] = True  # Only successful review may clear example provenance.
    validate_state(session.method_id, state)
    return state


def discard_practice_inputs(session):
    """Build a blank worksheet without removing its framing or workflow identity."""
    if not session.method_state.get("_example_loaded"):
        raise ValueError("This worksheet was not loaded from a practice example.")
    state = {
        key: deepcopy(session.method_state[key]) for key in (*LINK_KEYS, "change_mind") if key in session.method_state
    }
    return replace(session, method_state=state, completed_at=None)


def with_changes(session, **changes):
    """Reopen changed worksheets without discarding the previous saved version on failure."""
    candidate = replace(session, **changes)
    before = {key: value for key, value in session.method_state.items() if key != "_guided_step"}
    after = {key: value for key, value in candidate.method_state.items() if key != "_guided_step"}
    if before != after or candidate.problem_statement != session.problem_statement:
        candidate.completed_at = None
    return candidate
