"""Native Linux client tests use Qt offscreen, the real repository and fake providers."""

import asyncio
import json
import os
from time import monotonic, sleep

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_PLATFORMTHEME", "none")
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtGui import QAction  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QInputDialog,
    QLabel,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
)

from thinktui import ai  # noqa: E402
from thinktui.core import METHODS, Session, timestamp  # noqa: E402
from thinktui.desktop_ai import SettingsDialog  # noqa: E402
from thinktui.desktop_model import next_draft, state_with_draft  # noqa: E402
from thinktui.desktop_widgets import set_value  # noqa: E402
from thinktui.desktop_window import DesktopWindow  # noqa: E402
from thinktui.form_model import draft_from_example  # noqa: E402
from thinktui.planning import begin_workflow, continue_workflow  # noqa: E402
from thinktui.reports import export  # noqa: E402
from thinktui.storage import Store  # noqa: E402


@pytest.fixture(scope="module")
def qt():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def studio(qt, tmp_path, monkeypatch):
    store = Store(tmp_path / "workspace.db")
    window = DesktopWindow(store)
    window.show()
    qt.processEvents()

    def unexpected(_parent, title, body):
        pytest.fail(f"Unexpected dialog: {title} - {body}")

    monkeypatch.setattr("thinktui.desktop_window.QMessageBox.warning", unexpected)
    yield window, store
    window.close()
    qt.processEvents()
    window.deleteLater()
    store.close()


def until(qt, predicate):
    deadline = monotonic() + 4
    while not predicate() and monotonic() < deadline:
        qt.processEvents()
        sleep(0.008)
    assert predicate()


def shown_button(parent, text):
    QApplication.processEvents()
    match = [b for b in parent.findChildren(QPushButton) if b.text() == text and b.isVisible()]
    assert len(match) == 1, text
    return match[0]


def click(parent, text):
    control = shown_button(parent, text)
    assert control.isEnabled(), text
    control.click()


def test_question_first_route_resume_review_and_handoff(studio, qt, tmp_path, monkeypatch):
    window, store = studio
    project = window.create_project("Launch plan", "Which launch route fits?")
    assert store.project_events(project)[0]["after"] == "Which launch route fits?"
    window.question.setPlainText("Which release approach fits our team?")
    click(window, "Start this route  →")
    editor = window.editor
    analysis = editor.session.id
    assert editor.method == "matrix"
    assert editor.session.problem_statement == "Which release approach fits our team?"
    assert len(store.sessions(project)) == 1
    editor.set_guided_draft({"alternatives": "Pilot\nFull release"})
    click(editor, "Validate & next  →")
    editor.set_guided_draft({"criteria": "Learning | 2 | benefit\nEffort | 1 | cost"})
    window.open_project(project)
    window.open_analysis(store.load(analysis))
    editor = window.editor
    assert editor.index == 1
    assert editor.guided_values()["criteria"] == "Learning | 2 | benefit\nEffort | 1 | cost"
    click(editor, "Validate & next  →")
    for score, widget in zip(("8", "2", "4", "7"), editor.guide_fields.values(), strict=True):
        set_value(widget, score)
    click(editor, "Validate & next  →")
    assert editor.mode == "review"
    until(qt, lambda: editor.result is not None)
    assert editor.result["ranking"][0]["name"] == "Pilot"
    assert store.load(analysis).completed_at is None
    click(editor, "Mark reviewed")
    source = store.load(analysis)
    assert source.completed_at
    assert len(store.sessions(project)) == 1
    monkeypatch.setattr(window, "confirm", lambda *_: True)
    click(editor, "Continue plan  →  Analytic Hierarchy Process")
    companion = window.editor.session
    assert companion.method_id == "ahp"
    assert companion.method_state["source_session_id"] == analysis
    assert companion.method_state["alternatives"] == ["Pilot", "Full release"]
    assert "criteria_matrix" not in companion.method_state
    window.handoff(source, "ahp")
    assert window.editor.session.id == companion.id
    assert len(store.sessions(project)) == 2
    cloned = store.import_snapshot(store.snapshot(project))
    copied = {s.method_id: s for s in store.sessions(cloned)}
    assert copied["ahp"].method_state["source_session_id"] == copied["matrix"].id
    export(source, tmp_path / "brief.md", store=store)
    assert "Pilot" in (tmp_path / "brief.md").read_text()


def test_project_hero_prioritizes_pending_route_over_newer_reviewed_independent_work(studio, qt, monkeypatch):
    window, store = studio
    project = window.create_project("Mixed project")
    source = begin_workflow(project, "Choose between options", "Which route fits?")
    source.method_state.update(
        criteria=[{"name": "Reach", "weight": 2, "direction": "benefit"}],
        alternatives=[{"name": "Pilot", "scores": [8]}, {"name": "Launch", "scores": [6]}],
    )
    source.completed_at = timestamp()
    store.save(source)
    independent = Session(
        project,
        "journal",
        "Independent record",
        method_state={"decision": "Lunch", "chosen": "Soup"},
        completed_at=timestamp(),
    )
    store.save(independent)
    assert store.sessions(project)[0].id == independent.id

    def hero():
        qt.processEvents()
        return next(
            w for w in window.findChildren(QLabel) if w.text() == "02   Next action" and w.isVisible()
        ).parentWidget()

    window.open_project(project)
    monkeypatch.setattr(window, "confirm", lambda *_: True)
    click(hero(), "Review next handoff  →")
    assert window.editor.session.method_id == "ahp"
    assert window.editor.session.method_state["source_session_id"] == source.id
    draft_id = window.editor.session.id
    window.open_project(project)
    click(hero(), "Resume analysis  →")
    assert window.editor.session.id == draft_id
    assert len(store.sessions(project)) == 3


def test_tui_example_cannot_be_reviewed_until_judgments_are_replaced(studio, qt):
    window, store = studio
    project = window.create_project("Capacity estimate")
    state = {**draft_from_example("fermi"), "_example_loaded": True}
    session = Session(project, "fermi", "Estimate capacity", method_state=state)
    store.save(session)
    window.open_analysis(session)
    click(window.editor, "Review")
    until(qt, lambda: not window.editor.job.active)
    assert not shown_button(window.editor, "Mark reviewed").isEnabled()
    assert store.load(session.id).completed_at is None

    # Renaming the example or removing its flag in JSON does not make its numbers user judgments.
    state.pop("_example_loaded")
    for replace_numbers in (False, True):
        click(window.editor, "Advanced JSON")
        state["question"] = "How many work orders can a crew close per shift?"
        if replace_numbers:
            for factor, name in zip(state["factors"], ("Clinicians per shift", "Visits per clinician"), strict=True):
                factor["name"] = name
                for key in ("low", "estimate", "high"):
                    factor[key] += 3
        window.editor.json_editor.setPlainText(json.dumps(state))
        window.editor.json_editor.document().setModified(True)
        click(window.editor, "Review")
        until(qt, lambda: not window.editor.job.active)
        assert shown_button(window.editor, "Mark reviewed").isEnabled() is replace_numbers
        assert store.load(session.id).method_state["_example_loaded"]
    click(window.editor, "Mark reviewed")
    saved = store.load(session.id)
    assert saved.completed_at
    assert "_example_loaded" not in saved.method_state


def test_mixed_example_requires_replacing_evidence_and_provenance_not_just_reliability(studio, qt):
    window, store = studio
    project = window.create_project("Investigate delays")
    session = Session(
        project,
        "evidence_matrix",
        "Review delays",
        method_state={**draft_from_example("evidence_matrix"), "_example_loaded": True},
    )
    store.save(session)
    window.open_analysis(session)
    editor = window.editor
    set_value(editor.form.fields[("evidence", 0, "reliability")][1], "0.9")
    click(editor, "Review")
    until(qt, lambda: not editor.job.active)
    assert not shown_button(editor, "Mark reviewed").isEnabled()
    assert store.load(session.id).completed_at is None

    # Evidence titles and source claims must each be replaced. Standard rating choices remain reusable.
    ratings = {"Staff shortage": "+", "Booking error": "?"}
    state = {"hypotheses": list(ratings)}
    for title, source in (
        ("Connection count rose", "Shift ledger"),
        ("Clinician callouts doubled", "Telemetry"),
        ("Clinician callouts doubled", "Shift ledger"),
    ):
        click(editor, "Advanced JSON")
        state["evidence"] = [{"title": title, "source": source, "reliability": 0.9, "ratings": ratings}]
        editor.json_editor.setPlainText(json.dumps(state))
        editor.json_editor.document().setModified(True)
        click(editor, "Review")
        until(qt, lambda: not editor.job.active)
        assert shown_button(editor, "Mark reviewed").isEnabled() is (
            title == "Clinician callouts doubled" and source == "Shift ledger"
        )
    click(editor, "Mark reviewed")
    saved = store.load(session.id)
    assert saved.completed_at
    assert "_example_loaded" not in saved.method_state
    assert saved.method_state["evidence"] == state["evidence"]


def test_desktop_reordered_example_factors_cannot_be_marked_reviewed(studio, qt):
    window, store = studio
    project = window.create_project("Plan staffing")
    example = draft_from_example("fermi")
    session = Session(project, "fermi", "Estimate workload", method_state={**example, "_example_loaded": True})
    store.save(session)
    window.open_analysis(session)
    qt.processEvents()
    editor = window.editor
    move = next(
        b for b in editor.findChildren(QPushButton) if b.isVisible() and b.isEnabled() and b.text() == "↓ Move down"
    )
    move.click()
    assert store.load(session.id).method_state["factors"] == list(reversed(example["factors"]))
    click(editor, "Review")
    until(qt, lambda: not editor.job.active)
    assert not shown_button(editor, "Mark reviewed").isEnabled()
    assert store.load(session.id).completed_at is None

    # Replace one factor and move the other to a different position. That remaining example still blocks review.
    click(editor, "Advanced JSON")
    edited = store.load(session.id).method_state
    edited["factors"] = [{"name": "Shift hours", "low": 3, "estimate": 5, "high": 7}, edited["factors"][0]]
    editor.json_editor.setPlainText(json.dumps(edited))
    editor.json_editor.document().setModified(True)
    click(editor, "Review")
    until(qt, lambda: not editor.job.active)
    assert not shown_button(editor, "Mark reviewed").isEnabled()


def test_previously_marked_example_cannot_start_a_planned_handoff(studio, qt):
    window, store = studio
    project = window.create_project("Uncertain launch")
    source = begin_workflow(project, "Plan for uncertainty", "What could change?")
    source.method_state.update(draft_from_example("scenarios"), _example_loaded=True)
    source.completed_at = timestamp()  # Simulate the previous desktop bug.
    store.save(source)
    window.open_analysis(source)
    until(qt, lambda: not window.editor.job.active)
    assert not shown_button(window.editor, "Continue plan  →  Indicators & Signposts").isEnabled()
    with pytest.raises(ValueError, match="illustrative"):
        continue_workflow(store.load(source.id))
    assert len(store.sessions(project)) == 1


def test_independent_handoff_rejects_practice_and_accepts_clean_drafts(studio):
    window, store = studio
    project = window.create_project("Watch for changes")
    example = Session(
        project, "scenarios", "Practice", method_state={**draft_from_example("scenarios"), "_example_loaded": True}
    )
    store.save(example)
    with pytest.raises(ValueError, match="illustrative"):
        next_draft(store, example, "signposts")
    assert len(store.sessions(project)) == 1

    source = Session(
        project,
        "scenarios",
        "Adoption",
        method_state={
            "scenarios": {"low_low": {"name": "Slow adoption", "indicators": ["Waitlist growth"]}},
        },
    )
    store.save(source)
    assert source.completed_at is None
    draft, existing = next_draft(store, source, "signposts")
    assert not existing
    assert draft.method_state["indicators"][0]["name"] == "Waitlist growth"
    assert draft.method_state["source_session_id"] == source.id
    assert draft.method_state["indicators"][0]["threshold"] is None


def test_discard_practice_inputs_preserves_project_framing_and_route(studio, monkeypatch):
    window, store = studio
    project = window.create_project("Contingency plan")
    session = begin_workflow(project, "Plan for uncertainty", "How should the clinic prepare?")
    session.notes = "Private planning notes"
    session.method_state["change_mind"] = "Review after the staffing audit"
    framing = dict(session.method_state)
    session.method_state.update(draft_from_example("scenarios"), _example_loaded=True, _guided_step=6)
    store.save(session)
    window.open_analysis(session)
    editor = window.editor
    answers = iter((False, True))
    monkeypatch.setattr(window, "confirm", lambda *_: next(answers))

    click(editor, "Discard practice inputs")
    assert store.load(session.id).method_state["_example_loaded"]
    click(editor, "Discard practice inputs")
    saved = store.load(session.id)
    assert saved.method_state == framing
    assert saved.completed_at is None
    assert saved.problem_statement == "How should the clinic prepare?"
    assert saved.notes == "Private planning notes"
    assert editor.index == 0


def test_all_catalog_methods_open_without_example_data(studio, qt):
    window, store = studio
    project = window.create_project("Catalog smoke test")
    assert len(METHODS) == 40
    for method in METHODS.values():
        item = window.create_analysis(method.id, project, method.name)
        qt.processEvents()
        assert window.editor.session.id == item.id
        assert window.editor.flush()
        assert window.editor.session.completed_at is None
        assert store.load(item.id).method_state == {}


def test_repeatable_fields_autosave_and_allow_reverting(studio, qt):
    window, store = studio
    session = window.create_analysis("premortem", window.create_project("A plan"), "Failure review")
    editor = window.editor
    click(editor, "+ Add failure mode")
    qt.processEvents()
    fields = editor.form.fields
    statement = fields[("entries", 0, "statement")][1]
    impact = fields[("entries", 0, "impact")][1]
    set_value(statement, "The supplier is unavailable")
    set_value(impact, "9")
    assert editor.flush()
    set_value(statement, "The supplier is late")
    assert editor.flush()
    set_value(statement, "The supplier is unavailable")
    assert editor.flush()
    assert store.load(session.id).method_state["entries"][0]["statement"] == "The supplier is unavailable"
    set_value(impact, "99")
    assert not editor.flush()
    assert store.load(session.id).method_state["entries"][0]["impact"] == 9
    set_value(impact, "8")
    window.open_project(session.project_id)
    assert store.load(session.id).method_state["entries"][0]["impact"] == 8


@pytest.mark.parametrize(
    ("method", "rating", "low", "high", "lower"),
    [
        ("assumptions", "confidence", 99, 0, "100"),
        ("premortem", "likelihood", 5, 95, "0"),
    ],
)
def test_risk_navigator_ranks_and_targets_the_saved_row(studio, qt, monkeypatch, method, rating, low, high, lower):
    window, store = studio
    project = window.create_project("Risk register")
    high_text = "High risk: the pilot depends on a single supplier.\n" + "We have no alternative. " * 5 + "Full detail."
    low_entry = {"statement": "Low risk", rating: low, "impact": 2}
    unfinished = {"statement": "Unrated draft"}
    entries = [low_entry, {"statement": high_text, rating: high, "impact": 10}, unfinished]
    session = Session(project, method, "Review risks", method_state={"entries": entries})
    store.save(session)
    window.open_analysis(session)
    qt.processEvents()
    editor = window.editor
    risks = next(w for w in editor.findChildren(QListWidget) if w.accessibleName() == "Risk-ranked entries")
    assert risks.count() == 3
    assert "High risk" in risks.item(0).text()
    assert "Low risk" in risks.item(1).text()
    assert "Unrated draft" in risks.item(2).text()
    assert store.load(session.id).method_state["entries"] == entries

    risks.setCurrentRow(0)
    click(editor, "Show full text")
    preview = next(w for w in editor.findChildren(QLabel) if high_text in w.text() and w.isVisible())
    assert preview.wordWrap()
    click(editor, "Collapse sections")
    click(editor, "Edit selected")
    assert QApplication.focusWidget().toPlainText() == high_text
    set_value(editor.form.fields[("entries", 1, rating)][1], lower)
    assert editor.flush()
    assert "Low risk" in risks.item(0).text()
    assert "High risk" in risks.currentItem().text()
    assert store.load(session.id).method_state["entries"][1][rating] == int(lower)

    monkeypatch.setattr(window, "confirm", lambda *_: True)
    click(editor, "Remove selected")
    assert store.load(session.id).method_state["entries"] == [low_entry, unfinished]


def test_linked_identity_is_protected():
    linked = Session("project", "fermi", "Estimate", method_state={"source_session_id": "source"})
    with pytest.raises(ValueError, match="source and workflow"):
        state_with_draft(linked, {})


def test_ai_opt_in_context_isolation_and_explicit_accept(studio, qt, monkeypatch):
    window, store = studio
    other = store.new_project("Different project")
    store.add_coach_exchange("Private other project question", "Private reply", other)
    project = window.create_project("Planning", "Should we pilot?")
    session = Session(project, "premortem", "Release risk", notes="PRIVATE NOTES", problem_statement="Should we pilot?")
    store.save(session)
    window.open_analysis(session)
    store.set_setting("ai_provider", "openai")
    requests = []

    class Provider(ai.FakeAIProvider):
        async def stream(self, prompt):
            requests.append(prompt)
            yield "What would make a pilot reversible?\nConfidence: 87%."

    provider = Provider()

    async def connect(settings):
        return provider, ai.config_for(settings, "openai")

    monkeypatch.setattr(ai, "connect", connect)
    dock = window.copilot
    dock.prompt.setPlainText("What do I do next?")
    dock.ask()
    until(qt, lambda: not dock.job.active)
    assert "consent required" in dock.status.text()
    assert requests == []
    assert dock.prompt.toPlainText() == "What do I do next?"

    store.set_setting("ai.openai.consent", "yes")
    dock.ask()
    until(qt, lambda: not dock.job.active)
    assert len(requests) == 1
    assert "87" not in dock.transcript.toPlainText()
    assert "PRIVATE" not in str(requests[0].context)
    assert "Private other" not in str(requests[0].context)
    assert store.coach_messages_for_project(project)[0]["text"] == "What do I do next?"
    assert store.load(session.id).method_state == {}

    click(window.editor, "✦ Suggest rows")
    until(qt, lambda: not dock.job.active)
    assert dock.suggestion.toPlainText() == "What would make a pilot reversible?"
    assert store.load(session.id).method_state == {}
    click(dock, "Apply text draft")
    row = store.load(session.id).method_state["entries"][0]
    assert row["source"] == "AI_ACCEPTED"
    assert row["impact"] == row["likelihood"] == ""

    async def wait_forever(prompt):
        requests.append(prompt)
        yield "Partial answer only\n"
        await asyncio.sleep(30)

    monkeypatch.setattr(provider, "stream", wait_forever)
    dock.prompt.setPlainText("Keep this draft")
    dock.ask()
    until(qt, lambda: "Partial answer" in dock.transcript.toPlainText())
    dock.stop()
    assert not dock.job.active
    assert dock.prompt.toPlainText() == "Keep this draft"
    assert len(store.coach_messages_for_project(project)) == 2


def test_explain_tutors_incomplete_worksheet_after_local_check(studio, qt, monkeypatch):
    window, store = studio
    project = window.create_project("Estimate capacity")
    session = Session(project, "fermi", "Staffing", notes="PRIVATE STAFFING NOTES")
    store.save(session)
    window.open_analysis(session)
    store.set_setting("ai_provider", "openai")
    requests = []

    class Provider(ai.FakeAIProvider):
        async def stream(self, request):
            requests.append(request)
            yield "Start by naming the factors you can estimate.\nYour estimate is 87%."

    async def connect(settings):
        return Provider(), ai.config_for(settings, "openai")

    monkeypatch.setattr(ai, "connect", connect)
    f9 = next(a for a in window.findChildren(QAction) if a.text() == "Explain results")
    f9.trigger()
    dock = window.copilot
    assert "wait" in dock.status.text().lower()
    until(qt, lambda: not window.editor.job.active)
    dock.prompt.setPlainText("What fields am I missing?")
    dock.ask()
    until(qt, lambda: not dock.job.active)
    assert "consent required" in dock.status.text()
    assert not requests

    store.set_setting("ai.openai.consent", "yes")
    dock.ask()
    until(qt, lambda: not dock.job.active)
    (request,) = requests
    assert request.context["results"] is None
    assert "PRIVATE" not in str(request.context)
    assert "If 'results' is null, explain what is missing" in request.question
    assert "naming the factors" in dock.transcript.toPlainText()
    assert "87%" not in dock.transcript.toPlainText()
    assert store.load(session.id).method_state == {}
    assert store.coach_messages_for_project(project) == []


def test_native_pairwise_and_issue_tree_roundtrip(studio, qt, monkeypatch, tmp_path):
    window, store = studio
    project = window.create_project("Break the problem down")
    ranking = window.create_analysis("pairwise", project, "Prioritize options")
    names = next(w for w in window.editor.findChildren(QPlainTextEdit) if w.accessibleName() == "Comparison items")
    names.setPlainText("Pilot\nFull rollout")
    click(window.editor, "Start comparisons")
    click(window.editor, "Skip for now")
    assert not store.load(ranking.id).completed_at
    click(window.editor, "Tie")
    assert store.load(ranking.id).completed_at
    window.editor.switch("worksheet")
    click(window.editor, "Undo last decision")
    assert not store.load(ranking.id).completed_at

    tree_session = window.create_analysis("issue_tree", project, "Explore constraints")
    entries = iter(("Operational readiness", "Can the team support the pilot?"))
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: (next(entries), True))
    click(window.editor, "+ Root")
    qt.processEvents()
    tree = next(w for w in window.editor.findChildren(QTreeWidget) if w.isVisible())
    tree.setCurrentItem(tree.topLevelItem(0))
    click(window.editor, "+ Child")
    qt.processEvents()
    tree = next(w for w in window.editor.findChildren(QTreeWidget) if w.isVisible())
    tree.topLevelItem(0).setExpanded(False)
    saved = store.load(tree_session.id)
    assert saved.method_state["nodes"][0]["collapsed"]
    assert saved.method_state["nodes"][1]["parent_id"] == saved.method_state["nodes"][0]["id"]
    export(saved, tmp_path / "tree.md", store=store)
    assert "Can the team support the pilot?" in (tmp_path / "tree.md").read_text()


@pytest.mark.parametrize(
    ("method", "step", "saved_records", "unfinished", "action"),
    [
        ("ach", 1, "evidence", {"title": "Unfinished extra evidence"}, "Review saved evidence"),
        ("scenarios", 6, "strategies", {"name": "Unfinished strategy"}, "Return to saved review"),
        ("forecasting", 1, "forecasts", {"probability": "92"}, "Return to saved review"),
    ],
)
def test_discard_guided_step_preserves_saved_records(
    studio, qt, monkeypatch, method, step, saved_records, unfinished, action
):
    window, store = studio
    project = window.create_project("Planning")
    state = draft_from_example(method)
    # Use known-good saved ratings/outcomes, but don't submit the unchanged practice example.
    state[saved_records][0][("title" if method == "ach" else "name" if method == "scenarios" else "question")] = (
        "Validated record"
    )
    state.update(_guided_step=step, _draft_fields=unfinished)
    if method == "forecasting":
        state.update(_draft={"question": "Unfinished follow-up"}, _forecast_edit_index=0)
    session = Session(project, method, "Validated records", method_state=state)
    store.save(session)
    window.open_analysis(session)
    if method == "ach":
        click(window.editor, "Review")
        until(qt, lambda: not window.editor.job.active)
        assert not shown_button(window.editor, "Mark reviewed").isEnabled()
    answers = iter((False, True))
    monkeypatch.setattr(window, "confirm", lambda *_: next(answers))
    click(window.editor, action)
    assert store.load(session.id).method_state == state
    click(window.editor, action)
    until(qt, lambda: not window.editor.job.active)
    click(window.editor, "Mark reviewed")
    completed = store.load(session.id)
    assert completed.completed_at
    assert completed.method_state[saved_records] == state[saved_records]
    assert not {"_draft_fields", "_draft", "_forecast_edit_index"} & completed.method_state.keys()


def test_review_saved_ach_evidence_after_remapping(studio, qt, monkeypatch):
    window, store = studio
    project = window.create_project("Hypotheses")
    state = draft_from_example("ach")
    state["evidence"][0]["title"] = "Measured during the pilot"
    state["_guided_step"] = 0
    session = Session(project, "ach", "Review competing hypotheses", method_state=state)
    store.save(session)
    window.open_analysis(session)
    set_value(window.editor.guide_fields["hypotheses"], "H2\nH1")
    validate = shown_button(window.editor, "Validate & next  →")
    QTimer.singleShot(0, lambda: click(QApplication.activeModalWidget(), "Apply mapping"))
    validate.click()
    monkeypatch.setattr(window, "confirm", lambda *_: True)
    click(window.editor, "Review saved evidence")
    until(qt, lambda: not window.editor.job.active)
    click(window.editor, "Mark reviewed")
    saved = store.load(session.id)
    assert saved.completed_at
    assert saved.method_state["hypotheses"] == ["H2", "H1"]
    assert saved.method_state["evidence"] == state["evidence"]


def test_forecast_guided_draft_survives_restart_and_can_add_another(studio, qt):
    window, store = studio
    project = window.create_project("Outcomes")
    session = window.create_analysis("forecasting", project, "Forecasts")
    editor = window.editor
    set_value(editor.guide_fields["question"], "Will the partner accept the pilot?")
    click(editor, "Validate & next  →")
    set_value(editor.guide_fields["probability"], "65")
    window.open_project(project)
    window.open_analysis(store.load(session.id))
    editor = window.editor
    assert editor.index == 1 and editor.guided_values()["probability"] == "65"
    click(editor, "Validate & next  →")
    outcome = editor.guide_fields["outcome"]
    outcome.setCurrentIndex(outcome.findData("yes"))
    click(editor, "Validate & next  →")
    until(qt, lambda: editor.result is not None)
    saved = store.load(session.id).method_state["forecasts"]
    assert saved[0]["probability"] == 0.65 and saved[0]["outcome"] == 1
    click(editor, "+ New guided forecast")
    set_value(editor.guide_fields["question"], "Will they ask for a second pilot?")
    click(editor, "Validate & next  →")
    set_value(editor.guide_fields["probability"], "20")
    click(editor, "Validate & next  →")
    records = store.load(session.id).method_state["forecasts"]
    assert records[0] == saved[0]
    assert records[1]["probability"] == 0.2


def test_sensitivity_reordering_keeps_scores_with_criteria(studio):
    window, store = studio
    project = window.create_project("Sensitivity")
    state = {
        "criteria": [{"name": "Reach", "weight": 2}, {"name": "Clarity", "weight": 1}],
        "alternatives": [{"name": "A", "scores": [8, 2]}, {"name": "B", "scores": [4, 6]}],
        "vary": "Reach",
        "range": [0, 1],
    }
    session = Session(project, "sensitivity", "Check trade-offs", method_state=state)
    store.save(session)
    window.open_analysis(session)
    window.editor.move_row(("criteria",), 0, 1)
    result = store.load(session.id).method_state
    assert [row["name"] for row in result["criteria"]] == ["Clarity", "Reach"]
    assert [row["scores"] for row in result["alternatives"]] == [[2, 8], [6, 4]]
    assert result["vary"] == "Reach"


def test_provider_settings_keep_api_keys_out_of_sqlite(studio):
    window, store = studio
    dialog = SettingsDialog(window)
    dialog.provider.setCurrentIndex(dialog.provider.findData("openai"))
    dialog.key.setText("sentinel-api-key")
    dialog.remember.setChecked(False)
    dialog.consent.setChecked(True)
    dialog.save()
    assert store.setting("ai_provider") == "openai"
    assert store.setting("ai.openai.consent") == "yes"
    assert ai.credentials.get_key("openai", "OPENAI_API_KEY") == ("sentinel-api-key", "session")
    assert "sentinel-api-key" not in "\n".join(store.db.iterdump())
