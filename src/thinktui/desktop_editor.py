"""Project analysis workbench: guided steps, forms, comparisons, and local review."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHeaderView,
    QInputDialog,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from pairwise_prioritizer.comparison_engine import create_project, decide, next_pair, skip, undo
from pairwise_prioritizer.models import Item, Outcome, Project

from . import issue_tree
from .context_offers import offers
from .core import METHODS, timestamp
from .desktop_ai import AsyncJob
from .desktop_form import Form, RiskNavigator, lookup
from .desktop_model import (
    JOURNAL_LATER,
    JOURNAL_NOW,
    discard_practice_inputs,
    state_with_draft,
    text_field,
    with_changes,
    worksheet_fields,
)
from .desktop_widgets import button, column, combo, disclosure, entry, label, row, scroll, set_value, value_of
from .explain import derived
from .form_model import ILLUSTRATIVE_JUDGMENTS_NOTICE, has_illustrative_judgments
from .guided_workflow import (
    GUIDED,
    QUADRANTS,
    LabelMappingRequired,
    MatrixMappingRequired,
    ScenarioMappingRequired,
    advance,
    definition,
    final_index,
    matrix_mapping,
    next_index,
    reachable_index,
)
from .planning import planned_next
from .reports import plain_result, render_export


class AnalysisEditor(QWidget):
    def __init__(self, window, session, mode=None):
        super().__init__()
        self.window, self.session = window, session
        self.method = method = session.method_id
        self.mode = mode or ("review" if session.completed_at else "guided" if method in GUIDED else "worksheet")
        self.index = self.saved_index()
        self.folded = {}
        self.form = None
        self.matrix_rows = None
        self.guide_fields = {}
        self.info_fields = {}
        self.json_editor = None
        self.result = None
        self.result_state = None
        self.guided_initial = {}
        self.guided_bulk = False
        self.last_focus = ""
        self.job = AsyncJob(self)
        self.timer = QTimer(self, singleShot=True, interval=420)
        self.timer.timeout.connect(lambda: self.flush(quiet=True))
        self.layout = column(self)
        self.render()

    def saved_index(self):
        if self.method not in GUIDED:
            return 0
        state = self.session.method_state
        furthest = reachable_index(self.method, state)
        saved = state.get("_guided_step", furthest)
        return min(saved, furthest) if type(saved) is int and saved >= 0 else furthest

    def render(self):
        self.job.stop()
        self.window.copilot.clear_analysis_scope()
        self.last_focus = ""
        # A streamed field suggestion is bound to the old widget, never the next view.
        self.form = self.json_editor = self.matrix_rows = self.pair_names = self.risk_navigator = None
        self.guide_fields = {}
        self.info_fields = {}
        old = self.layout.takeAt(0)
        if old:
            old.widget().hide()
            old.widget().deleteLater()
        pane = QWidget()
        body = column(pane, margin=22)
        self.body = body
        self.viewport = scroll(pane)
        self.layout.addWidget(self.viewport)
        method = METHODS[self.method]
        body.addLayout(row(button("← Project canvas", lambda: self.window.open_project(self.session.project_id)), None))
        body.addWidget(label(method.category.upper(), "eyebrow"))
        body.addWidget(label(self.session.title, "hero"))
        if self.session.problem_statement and self.session.problem_statement != self.session.title:
            body.addWidget(label(self.session.problem_statement, "field"))
        body.addWidget(label(method.description))
        state = self.session.method_state
        if state.get("workflow_id"):
            names = [METHODS[m].name for m in state["workflow_steps"]]
            body.addWidget(
                label(
                    "  →  ".join(f"[{name}]" if i == state["workflow_index"] else name for i, name in enumerate(names)),
                    "eyebrow",
                )
            )
        work = "guided" if self.method in GUIDED else "worksheet"
        body.addLayout(
            row(
                *[
                    button(title, lambda mode=mode: self.switch(mode), primary=mode == self.mode)
                    for title, mode in (
                        ("Worksheet", work),
                        ("Review", "review"),
                        ("Details", "details"),
                        ("Advanced JSON", "json"),
                    )
                ],
                None,
            )
        )
        self.message = label("")
        self.message.hide()
        body.addWidget(self.message)
        if state.get("_example_loaded"):
            body.addLayout(
                row(
                    label("This worksheet started from a practice example."),
                    button("Discard practice inputs", self.discard_practice),
                    None,
                )
            )
        if self.mode == "details":
            self.details(body)
        elif self.mode == "json":
            self.advanced(body)
        elif self.mode == "review":
            self.review(body)
        elif self.mode == "guided":
            self.guided(body)
        elif self.method == "pairwise":
            self.pairwise(body)
        elif self.method == "issue_tree":
            self.tree(body)
        else:
            self.worksheet(body)
        body.addStretch()

    def notice(self, text):
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def switch(self, mode):
        if mode != self.mode and self.flush():
            if mode == "guided" and self.session.completed_at:
                self.index = self.saved_index()
            self.mode = mode
            self.render()

    def discard_practice(self):
        if not self.window.confirm(
            "Start this worksheet blank?",
            "This removes all worksheet inputs, including any edits made since loading the example. "
            "The analysis framing, notes, history, and workflow links are kept.",
        ):
            return
        self.timer.stop()

        def reset():
            candidate = discard_practice_inputs(self.session)
            self.window.store.save(candidate, "Discarded practice inputs")
            self.session = candidate
            self.index = self.saved_index()
            self.mode = "guided" if self.method in GUIDED else "worksheet"
            self.render()

        self.window.run(reset)

    def eventFilter(self, widget, event):
        if event.type() == QEvent.Type.FocusIn and self.mode in {"guided", "worksheet"}:
            self.last_focus = widget.accessibleName()
        return super().eventFilter(widget, event)

    def track(self, widget):
        widget.installEventFilter(self)
        if isinstance(widget, QComboBox):
            widget.currentIndexChanged.connect(lambda: self.timer.start())
        else:
            widget.textChanged.connect(lambda: self.timer.start())

    def save_state(self, state, reason):
        if state == self.session.method_state:
            return True
        state = state_with_draft(self.session, state)
        candidate = with_changes(self.session, method_state=state)
        if candidate.method_state == self.session.method_state:
            return True
        self.window.store.save(candidate, reason)
        self.session = candidate
        return True

    def flush(self, *, quiet=False):
        self.timer.stop()
        try:
            if self.form:
                self.save_state(self.form.collect(), "Autosaved desktop worksheet")
                self.form.state = self.session.method_state
                entries = self.session.method_state.get("entries", [])
                if self.risk_navigator and entries != self.risk_navigator.entries:
                    self.risk_navigator.refresh(entries)
                self.form.fields = {
                    path: (spec, widget, value_of(widget)) for path, (spec, widget, _) in self.form.fields.items()
                }
            if self.guide_fields or self.matrix_rows is not None:
                current = self.guided_values()
                if current != self.guided_initial:
                    state = {**self.session.method_state, "_guided_step": self.index, "_draft_fields": current}
                    self.save_state(state, "Autosaved guided inputs")
                    self.guided_initial = current
            if self.pair_names is not None:
                raw = self.pair_names.toPlainText()
                state = dict(self.session.method_state)
                if raw:
                    state["_draft_fields"] = {"items": raw}
                else:
                    state.pop("_draft_fields", None)
                self.save_state(state, "Autosaved comparison items")
            if self.info_fields:
                self.save_details()
            if self.json_editor and self.json_editor.document().isModified():
                data = json.loads(self.json_editor.toPlainText(), parse_constant=lambda _v: self.invalid_number())
                self.save_state(data, "Edited advanced worksheet")
                self.json_editor.document().setModified(False)
                self.index = self.saved_index()
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            self.notice(f"Not saved · {exc}")
            return False
        except self.window.database_errors:
            self.notice("Could not write to the database. Your edits are still here; retry before leaving.")
            return False
        self.notice("")
        if not quiet:
            self.window.hint("Saved locally")
        return True

    @staticmethod
    def invalid_number():
        raise ValueError("Use finite JSON numbers.")

    def details(self, layout):
        layout.addWidget(label("Framing & private notes", "heading"))
        for key, name, is_list in (
            ("title", "Analysis title", False),
            ("problem_statement", "Planning question", False),
            ("objective", "Objective", False),
            ("context", "Context (kept local)", False),
            ("stakeholders", "Stakeholders (one per line, kept local)", True),
            ("constraints", "Constraints (one per line, kept local)", True),
            ("notes", "Private notes", False),
        ):
            current = getattr(self.session, key)
            widget = entry("\n".join(current) if is_list else current, multiline=key != "title")
            widget.setAccessibleName(name)
            layout.addWidget(label(name, "field"))
            layout.addWidget(widget)
            self.info_fields[key] = widget, is_list
            self.track(widget)
        self.form = Form(self)
        self.form.field(layout, text_field("change_mind", "What would change your mind?"))

    def save_details(self):
        fields = {
            key: (
                [s.strip() for s in value_of(widget).splitlines() if s.strip()] if items else value_of(widget).strip()
            )
            for key, (widget, items) in self.info_fields.items()
        }
        if not fields["title"]:
            raise ValueError("Give the analysis a title.")
        candidate = with_changes(self.session, **fields)
        if candidate != self.session:
            self.window.store.save(candidate, "Autosaved analysis framing")
            self.session = candidate

    def advanced(self, layout):
        layout.addWidget(label("Advanced JSON", "heading"))
        layout.addWidget(
            label("Edit raw worksheet input. Source and workflow links are protected. Only valid JSON is saved.")
        )
        self.json_editor = entry(json.dumps(self.session.method_state, ensure_ascii=False, indent=2), multiline=True)
        self.json_editor.setMaximumHeight(10000)
        self.json_editor.setMinimumHeight(370)
        self.json_editor.document().setModified(False)
        self.track(self.json_editor)
        layout.addWidget(self.json_editor)
        layout.addLayout(row(button("Save JSON", self.flush, primary=True), None))

    def worksheet(self, layout):
        self.form = Form(self)
        self.form.toggles(layout)
        if self.method in {"assumptions", "premortem"}:
            self.risk_navigator = RiskNavigator(self.form, layout)
        if self.method == "journal":
            for name, fields in (("Record the decision now", JOURNAL_NOW), ("At the review date", JOURNAL_LATER)):
                _, section = disclosure(layout, name)
                for spec in fields:
                    self.form.field(section, spec)
        else:
            if hasattr(METHODS[self.method], "example"):
                layout.addLayout(row(button("See example", self.example), None))
            if self.method == "assumptions":
                choices = offers(self.method, self.window.store.sessions(self.session.project_id), self.session.id).get(
                    "statements", []
                )
                if choices:

                    def reuse():
                        choice, ok = QInputDialog.getItem(
                            self, "Reuse question", "From a finished issue tree", choices, 0, False
                        )
                        if ok:
                            self.edit_form(
                                lambda state: state.setdefault("entries", []).append(
                                    {"statement": choice, "source": "USER"}
                                )
                            )

                    layout.addWidget(button("Reuse an issue-tree question", reuse))
            saved_group = {"ach": "evidence", "scenarios": "strategies", "forecasting": "forecasts"}.get(self.method)
            for spec in worksheet_fields(self.method):
                if not saved_group or spec.key == saved_group:
                    self.form.field(layout, spec)
            if self.method in GUIDED:
                layout.addLayout(row(button("← Guided steps", lambda: self.switch("guided")), None))
        layout.addLayout(row(button("Review results  →", lambda: self.switch("review"), primary=True), None))

    def example(self):
        method = METHODS[self.method]
        dialog = QDialog(self, windowTitle="Practice with an example")
        layout = column(dialog, margin=20)
        layout.addWidget(label("Practice with an example", "heading"))
        layout.addWidget(
            label("Try edits and calculate again. Nothing in this practice worksheet is saved or sent to AI.")
        )
        sample = json.dumps(method.example, indent=2, ensure_ascii=False)
        inputs = QPlainTextEdit(sample)
        inputs.setAccessibleName("Practice inputs in JSON")
        results = QPlainTextEdit(readOnly=True)
        results.setAccessibleName("Practice results")
        from PySide6.QtWidgets import QSplitter

        split = QSplitter()
        split.addWidget(inputs)
        split.addWidget(results)
        layout.addWidget(split, 1)

        def calculate():
            try:
                data = json.loads(inputs.toPlainText(), parse_constant=lambda _v: self.invalid_number())
                if not isinstance(data, dict):
                    raise ValueError("Inputs must be a JSON object.")
                results.setPlainText(plain_result(method.calculate(data)))
            except (ValueError, KeyError, IndexError, TypeError, ArithmeticError) as exc:
                results.setPlainText(str(exc))

        calculate()
        layout.addLayout(
            row(
                button("Reset example", lambda: inputs.setPlainText(sample)),
                button("Calculate locally", calculate, primary=True),
                None,
                button("Done", dialog.accept),
            )
        )
        dialog.resize(820, 510)
        dialog.exec()

    def refresh_form(self):
        if self.flush(quiet=True):
            position = self.viewport.verticalScrollBar().value()
            self.render()
            self.viewport.verticalScrollBar().setValue(position)

    def edit_form(self, edit):
        if not self.flush(quiet=True):
            return False

        def commit():
            state = deepcopy(self.session.method_state)
            edit(state)
            self.save_state(state, "Edited worksheet rows")
            self.refresh_form()

        return self.window.run(commit)

    def move_row(self, path, index, direction):
        def edit(state):
            rows = lookup(state, path)
            other = index + direction
            rows[index], rows[other] = rows[other], rows[index]
            if self.method == "sensitivity" and path == ("criteria",):
                for option in state.get("alternatives", []):
                    scores = option.setdefault("scores", [])
                    while len(scores) <= max(index, other):
                        scores.append("")
                    scores[index], scores[other] = scores[other], scores[index]

        self.edit_form(edit)

    def remove_row(self, path, index):
        def edit(state):
            lookup(state, path).pop(index)
            if self.method == "sensitivity" and path == ("criteria",):
                for option in state.get("alternatives", []):
                    if index < len(option.get("scores", [])):
                        option["scores"].pop(index)

        if self.window.confirm(
            "Remove this row?",
            "Its saved fields and any linked sensitivity scores will be removed from this worksheet.",
        ):
            self.edit_form(edit)

    def draft_field(self, path, title, widget):
        form = self.form
        self.window.copilot.draft(title, lambda value: form.apply_text(path, widget, value))

    def guided(self, layout):
        state = self.session.method_state
        step = definition(self.method, state, self.index)
        layout.addWidget(label(f"STEP {self.index + 1:02} / {final_index(self.method, state) + 1:02}", "eyebrow"))
        layout.addWidget(label(step.title, "heading"))
        layout.addWidget(label(step.help))
        draft = state.get("_draft_fields", {}) if state.get("_guided_step") == self.index else {}
        if self.method == "matrix" and self.index < 2 and not self.guided_bulk:
            self.matrix_setup(layout, step, draft)
        elif self.method == "matrix" and self.index == 2:
            criteria, alternatives = state["criteria"], state["alternatives"]
            table = QTableWidget(len(alternatives), len(criteria))
            table.setHorizontalHeaderLabels([r["name"] for r in criteria])
            table.setVerticalHeaderLabels([r["name"] for r in alternatives])
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            table.setMinimumHeight(min(330, 60 + 38 * len(alternatives)))
            for index, f in enumerate(step.fields):
                widget = self.guided_entry(f, draft)
                table.setCellWidget(index // len(criteria), index % len(criteria), widget)
            layout.addWidget(table)
        else:
            for field in step.fields:
                widget = self.guided_entry(field, draft)
                layout.addWidget(label(field.label, "field"))
                text_keys = {
                    "alternatives",
                    "hypotheses",
                    "question",
                    "rationale",
                    "narrative",
                    "implications",
                    "indicators",
                    "name",
                    "drivers",
                    "axes",
                }
                if (
                    field.key in text_keys
                    or field.key.startswith("action_")
                    or self.method == "ahp"
                    and field.key == "criteria"
                ):
                    layout.addLayout(row(widget, button("✦ Draft", lambda f=field, w=widget: self.guided_draft(f, w))))
                else:
                    layout.addWidget(widget)
        if self.method == "matrix" and self.index < 2:
            layout.addLayout(
                row(button("Use row editor" if self.guided_bulk else "Bulk paste", self.toggle_bulk), None)
            )
            self.reuse_matrix(layout)
        if hasattr(METHODS[self.method], "example"):
            layout.addLayout(row(button("See example", self.example), None))
        if self.method in {"ach", "forecasting", "scenarios"}:
            layout.addLayout(row(button("Edit saved entries", lambda: self.switch("worksheet")), None))
        back = button("← Previous step", self.previous)
        back.setEnabled(self.index > 0)
        next_button = button("Review results  →" if step.review else "Validate & next  →", self.advance, primary=True)
        layout.addLayout(row(back, None, next_button))
        if not step.review and self.can_review_saved():
            self.add_saved_review_action(layout)
        self.guided_initial = self.guided_values()

    def guided_entry(self, field, draft):
        value = draft.get(field.key, field.value)
        if self.method == "ach" and field.key.startswith("rating_"):
            widget = combo([("— Choose —", ""), *((s, s) for s in ("++", "+", "0", "-", "--", "?"))], value)
        elif self.method == "forecasting" and field.key == "outcome":
            widget = combo([("Unresolved", "?"), ("Occurred", "yes"), ("Did not occur", "no")], value)
        else:
            if not value and field.key == "question" and field.key not in draft:
                value = self.session.problem_statement
            widget = entry(value, multiline=field.multiline)
        widget.setAccessibleName(field.label)
        self.guide_fields[field.key] = widget
        self.track(widget)
        return widget

    def guided_draft(self, field, widget):
        def apply(value):
            if self.guide_fields.get(field.key) is not widget:
                raise ValueError("This suggestion belongs to an earlier planning step.")
            set_value(widget, value if field.multiline else " ".join(value.splitlines()))
            if not self.flush():
                raise ValueError("Review the worksheet before saving the draft.")

        self.window.copilot.draft(field.label, apply, rows=field.key in {"alternatives", "hypotheses", "drivers"})

    def matrix_setup(self, layout, step, draft):
        field = step.fields[0]
        self.matrix_rows = []
        for line in draft.get(field.key, field.value).splitlines() or [""]:
            parts = line.split("|") if self.index == 1 else [line]
            parts = [p.strip() for p in parts]
            name = entry(parts[0], hint="Criterion name" if self.index else "Option name")
            name.setAccessibleName("Criterion name" if self.index else "Option name")
            cells = [name]
            if self.index == 1:
                weight = entry(parts[1] if len(parts) > 1 else "", hint="Weight")
                weight.setAccessibleName("Importance weight")
                direction = combo(
                    [("Higher is better", "benefit"), ("Lower is better", "cost")],
                    parts[2] if len(parts) > 2 else "benefit",
                )
                direction.setAccessibleName("Criterion direction")
                cells.extend((weight, direction))
            for widget in cells:
                self.track(widget)
            self.matrix_rows.append(cells)
            index = len(self.matrix_rows) - 1
            layout.addLayout(row(*cells, button("Remove", lambda i=index: self.matrix_row(i))))

        def draft_options():
            def accept(text):
                key = "criteria" if self.index else "alternatives"
                existing = [line for line in self.guided_values()[key].splitlines() if line.split("|", 1)[0].strip()]
                proposed = [s.strip(" -•") for s in text.splitlines() if s.strip(" -•") and "|" not in s]
                if not proposed:
                    raise ValueError("No usable labels were proposed.")
                return self.set_guided_draft(
                    {key: "\n".join(existing + [f"{s} |  | benefit" if self.index else s for s in proposed])}
                )

            self.window.copilot.draft(
                "candidate criteria names only" if self.index else "distinct alternatives to consider",
                accept,
                rows=True,
            )

        layout.addLayout(
            row(
                button("+ Add criterion" if self.index else "+ Add option", self.matrix_row),
                button("✦ Suggest criteria" if self.index else "✦ Suggest options", draft_options),
                None,
            )
        )

    def matrix_row(self, remove=None):
        key = "criteria" if self.index else "alternatives"
        lines = self.guided_values().get(key, "").split("\n")
        if remove is None:
            lines.append(" |  | benefit" if self.index else "")
        else:
            lines.pop(remove)
        self.set_guided_draft({key: "\n".join(lines)})

    def reuse_matrix(self, layout):
        key = "criteria" if self.index else "alternatives"
        options = offers(self.method, self.window.store.sessions(self.session.project_id), self.session.id).get(key, [])
        if options:

            def reuse():
                text, ok = QInputDialog.getItem(
                    self, "Reuse an earlier label", "From finished Value-Focused Thinking analyses", options, 0, False
                )
                if ok:
                    current = self.guided_values().get(key, "").rstrip()
                    line = text if self.index == 0 else f"{text} |  | benefit"
                    self.set_guided_draft({key: "\n".join(filter(None, (current, line)))})

            layout.addWidget(button("Reuse an earlier label", reuse))

    def add_guided_entry(self):
        if not self.flush():
            return
        state = deepcopy(self.session.method_state)
        if state.get("_draft_fields") and not self.window.confirm(
            "Discard unvalidated inputs?",
            "Starting another entry keeps validated inputs but replaces this unfinished step.",
        ):
            return
        state.pop("_draft_fields", None)
        if self.method == "forecasting":
            index = 0
            state.pop("_draft", None)
            state.pop("_forecast_edit_index", None)
        elif self.method == "ach":
            index = 1
        else:
            index = 6
        state["_guided_step"] = index
        if self.window.run(lambda: self.save_state(state, "Opened next guided entry")):
            self.mode, self.index = "guided", index
            self.render()

    def can_review_saved(self):
        if self.method not in {"ach", "scenarios", "forecasting"}:
            return False
        return not METHODS[self.method].validate(self.session.method_state)

    def add_saved_review_action(self, layout):
        title = "Review saved evidence" if self.method == "ach" else "Return to saved review"
        action = button(title, self.return_to_saved_review)
        action.setToolTip("Discard this step's edits and keep validated records.")
        layout.addLayout(row(action, None))

    def return_to_saved_review(self):
        if not self.can_review_saved() or not self.window.confirm(
            "Discard this step's edits?",
            "Return to review using only saved evidence, scenarios or forecasts. Validated records will not change.",
        ):
            return
        state = dict(self.session.method_state)
        state.pop("_draft_fields", None)
        if self.method == "forecasting":
            state.pop("_draft", None)
            state.pop("_forecast_edit_index", None)
        index = final_index(self.method, state)
        state["_guided_step"] = index
        self.timer.stop()
        if self.window.run(lambda: self.save_state(state, "Returned to review using saved records")):
            self.mode, self.index = "review", index
            self.render()

    def set_guided_draft(self, fields):
        def update():
            self.save_state(
                {**self.session.method_state, "_guided_step": self.index, "_draft_fields": fields},
                "Updated guided draft",
            )
            self.render()

        return self.window.run(update)

    def toggle_bulk(self):
        if self.flush(quiet=True):
            self.guided_bulk = not self.guided_bulk
            self.render()

    def guided_values(self):
        if self.matrix_rows is not None:
            return {
                "criteria" if self.index else "alternatives": "\n".join(
                    " | ".join(value_of(w) for w in cells) for cells in self.matrix_rows
                )
            }
        return {key: value_of(widget) for key, widget in self.guide_fields.items()}

    def previous(self):
        if self.index and self.flush(quiet=True):
            if self.session.method_state.get("_draft_fields") and not self.window.confirm(
                "Leave this step?",
                "Unvalidated edits for this step will be discarded. Previously validated judgments are kept.",
            ):
                return
            state = {**self.session.method_state, "_guided_step": self.index - 1}
            state.pop("_draft_fields", None)
            if self.window.run(lambda: self.save_state(state, "Revisited guided step")):
                self.index -= 1
                self.render()

    def advance(self):
        values = self.guided_values()
        if self.matrix_rows is not None and any(
            not cells[0].text().strip() or "|" in cells[0].text() for cells in self.matrix_rows
        ):
            self.notice("Give every row a name without |, or remove unused rows.")
            return
        self.window.run(lambda: self.commit_step(values))

    def commit_step(self, values):
        state = self.session.method_state
        try:
            updated = advance(self.method, state, self.index, values)
        except (MatrixMappingRequired, LabelMappingRequired, ScenarioMappingRequired) as request:
            selection = self.map_labels(request)
            if selection is None:
                return
            mapping, drop = selection
            updated = advance(
                self.method, state, self.index, values, mapping=mapping, discard_scores=drop, discard_judgments=drop
            )
        index = next_index(self.method, updated, self.index)
        updated["_guided_step"] = index
        updated.pop("_draft_fields", None)
        self.timer.stop()
        self.save_state(updated, "Validated guided step")
        if index == final_index(self.method, updated):
            self.mode = "review"
        self.index = index
        self.render()

    def map_labels(self, request):
        dialog = QDialog(self, windowTitle="Review saved judgments")
        body = column(dialog, margin=18)
        body.addWidget(label(str(request), "heading"))
        picks = []
        for name, guess in zip(request.proposed, matrix_mapping(request.previous, request.proposed), strict=True):
            pick = combo(
                [("New · leave judgments blank", None), *((old, i) for i, old in enumerate(request.previous))], guess
            )
            body.addWidget(label(name, "field"))
            body.addWidget(pick)
            picks.append(pick)
        body.addLayout(row(button("Cancel", dialog.reject), button("Apply mapping", dialog.accept, primary=True)))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        indices = [pick.currentData() for pick in picks]
        lost = [old for i, old in enumerate(request.previous) if i not in indices]
        if lost and not self.window.confirm(
            "Discard unmapped judgments?", "These saved labels are not mapped: " + ", ".join(lost)
        ):
            return None
        return indices, bool(lost)

    def pairwise(self, layout):
        state = self.session.method_state
        if "ranking" not in state:
            names = entry(state.get("_draft_fields", {}).get("items", ""), hint="One option per line…", multiline=True)
            names.setAccessibleName("Comparison items")
            self.pair_names = names
            self.track(names)
            layout.addWidget(label("What are you ranking?", "heading"))
            layout.addWidget(names)
            count = label("Enter at least two options.")
            layout.addWidget(count)

            def names_list():
                return [n.strip() for n in names.toPlainText().splitlines() if n.strip()]

            def workload():
                n = len(names_list())
                count.setText(
                    f"{n} options · {n * (n - 1) // 2} comparisons"
                    + (" · Consider narrowing your list." if n > 30 else "")
                )

            def start():
                ranking = create_project(self.session.title, [Item(name=n) for n in names_list()])
                state = {**self.session.method_state, "ranking": ranking.to_dict()}
                state.pop("_draft_fields", None)
                self.timer.stop()
                self.save_state(state, "Started pairwise comparisons")
                self.render()

            names.textChanged.connect(workload)
            if names.toPlainText():
                workload()
            layout.addLayout(row(button("Start comparisons", lambda: self.window.run(start), primary=True), None))
            return
        ranking = Project.from_dict(state["ranking"])
        layout.addWidget(
            label(f"{ranking.total - ranking.remaining} / {ranking.total} comparisons complete", "eyebrow")
        )
        if pair := next_pair(ranking):
            layout.addWidget(label("Which matters more?", "heading"))
            names = {item.id: item.name for item in ranking.items}
            for index, action in enumerate((Outcome.A_WINS, Outcome.B_WINS)):
                layout.addWidget(button(names[pair[index]], lambda a=action: self.compare(a), primary=True))
            layout.addLayout(
                row(
                    button("Tie", lambda: self.compare(Outcome.TIE)),
                    button("Skip for now", lambda: self.compare("skip")),
                    None,
                )
            )
        layout.addLayout(
            row(
                button("Undo last decision", lambda: self.compare("undo")),
                button("Review ranking", lambda: self.switch("review")),
                None,
            )
        )

    def compare(self, action):
        def commit():
            state = self.session.method_state
            ranking = Project.from_dict(state["ranking"])
            pair = next_pair(ranking)
            if action == "undo":
                undo(ranking)
            elif pair:
                skip(ranking, pair) if action == "skip" else decide(ranking, pair, action)
            candidate = replace(
                self.session,
                method_state={**state, "ranking": ranking.to_dict()},
                completed_at=None if ranking.remaining else timestamp(),
            )
            self.window.store.save(candidate, f"Pairwise: {getattr(action, 'value', action)}")
            self.session = candidate
            if not ranking.remaining:
                self.mode = "review"
            self.render()

        self.window.run(commit)

    def tree(self, layout):
        layout.addWidget(
            label("Break the problem into branches. Ending leaf questions with ? makes them reusable as assumptions.")
        )
        widget = QTreeWidget()
        widget.setHeaderLabels(["Issue branches"])
        widget.setMinimumHeight(260)
        widget.setWordWrap(True)
        layout.addWidget(widget)
        key = Qt.ItemDataRole.UserRole

        def render(parent, nodes):
            for node in nodes:
                item = QTreeWidgetItem(parent, [node["label"]])
                item.setData(0, key, node["id"])
                render(item, node.get("children", []))
                item.setExpanded(not node.get("collapsed", False))

        nodes = issue_tree.nodes_for(self.session.method_state)
        folded = {node["id"] for node in nodes if node.get("collapsed")}

        def nested_with_folds(children):
            return [
                {**node, "collapsed": node["id"] in folded, "children": nested_with_folds(node.get("children", []))}
                for node in children
            ]

        render(widget, nested_with_folds(issue_tree.nested(self.session.method_state)))

        def apply(operation):
            current = widget.currentItem()
            ident = current.data(0, key) if current else None
            if not ident and operation != "root":
                self.notice("Select a branch first.")
                return
            if operation == "delete":
                if not self.window.confirm("Delete this branch and its descendants?", current.text(0)):
                    return
                text = ""
            else:
                text, ok = QInputDialog.getText(
                    self, "Issue tree", "Branch label", text=current.text(0) if operation == "edit" else ""
                )
                if not ok:
                    return

            def commit():
                state = deepcopy(self.session.method_state)
                if operation == "delete":
                    issue_tree.delete(state, ident)
                elif operation == "edit":
                    issue_tree.edit(state, ident, text)
                else:
                    parent = current.parent() if current and operation == "sibling" else None
                    issue_tree.add(
                        state,
                        text,
                        ident if operation == "child" else parent.data(0, key) if parent else None,
                        ident if operation == "sibling" else None,
                    )
                self.save_state(state, "Edited issue tree")
                self.render()

            self.window.run(commit)

        def fold(item):
            def persist():
                state = deepcopy(self.session.method_state)
                issue_tree.toggle(state, item.data(0, key))
                checked = state_with_draft(self.session, state)
                candidate = replace(self.session, method_state=checked)
                self.window.store.save(candidate, "Changed branch visibility")
                self.session = candidate

            self.window.run(persist)

        widget.itemExpanded.connect(fold)
        widget.itemCollapsed.connect(fold)
        widget.itemDoubleClicked.connect(lambda *_: apply("edit"))
        layout.addLayout(
            row(
                button("+ Root", lambda: apply("root")),
                button("+ Child", lambda: apply("child")),
                button("+ Sibling", lambda: apply("sibling")),
                None,
            )
        )
        layout.addLayout(
            row(button("Edit branch", lambda: apply("edit")), button("Delete branch", lambda: apply("delete")), None)
        )

    def review(self, layout):
        method = METHODS[self.method]
        state = deepcopy(self.session.method_state)
        illustrative = has_illustrative_judgments(self.method, state)
        layout.addWidget(label("Review & decide", "heading"))
        layout.addWidget(label("Results are calculated locally from your inputs. You choose what to do next."))
        ranking = QTableWidget()
        ranking.setAccessibleName("Calculated ranking")
        ranking.hide()
        layout.addWidget(ranking)
        output = QPlainTextEdit(readOnly=True)
        output.setMinimumHeight(270)
        layout.addWidget(output)
        mark = button("Mark reviewed", self.mark_reviewed, primary=True)
        mark.setEnabled(False)
        layout.addLayout(
            row(
                mark,
                button("✦ Explain", lambda: self.window.copilot.request("explain")),
                button("✦ Challenge", lambda: self.window.copilot.request("challenge")),
                None,
            )
        )
        brief = button("Preview decision brief", self.brief)
        followups = button("Recommended follow-ups", lambda: self.window.followups(self.session))
        for action in (brief, followups):
            action.setEnabled(not illustrative)
            if illustrative:
                action.setToolTip("Replace or discard the illustrative inputs first.")
        layout.addLayout(row(brief, button("Export…", lambda: self.window.export_analysis(self)), followups, None))
        if target := planned_next(self.session):
            handoff = button(
                f"Continue plan  →  {METHODS[target].name}",
                lambda: self.window.handoff(self.session, target),
                primary=True,
            )
            handoff.setEnabled(bool(self.session.completed_at) and not illustrative)
            handoff.setToolTip("Mark reviewed to approve the next step in this plan.")
            layout.addWidget(handoff)
        if self.method == "matrix":
            layout.addWidget(
                button("Compare sensitivity for two options", lambda: self.window.sensitivity(self.session))
            )
        if state.get("_draft_fields") and self.can_review_saved():
            self.add_saved_review_action(layout)
        if self.method == "forecasting":
            layout.addLayout(row(button("+ New guided forecast", self.add_guided_entry), None))
        elif self.method == "ach" and len(state.get("hypotheses", [])) >= 2:
            layout.addLayout(row(button("+ Another evidence item", self.add_guided_entry), None))
        elif self.method == "scenarios" and all(key in state.get("scenarios", {}) for key in QUADRANTS):
            layout.addLayout(row(button("+ Another strategy", self.add_guided_entry), None))
        if illustrative:
            output.setPlainText(ILLUSTRATIVE_JUDGMENTS_NOTICE)
            return
        if self.result_state == state and self.result is not None:
            self.show_result(output, mark, ranking, self.result)
            return
        output.setPlainText("Checking inputs and calculating locally…")
        self.job.stop()

        async def work(_emit):
            def calculate():
                try:
                    if issues := method.validate(state):
                        return None, "\n".join(f"• {issue}" for issue in issues)
                    return method.calculate(state), ""
                except (ValueError, KeyError, IndexError, TypeError, ArithmeticError):
                    return None, "The current inputs could not be calculated. Review the worksheet."

            return await asyncio.to_thread(calculate)

        def handle(kind, data):
            if self.mode != "review" or self.session.method_state != state:
                return
            if kind == "done" and data[0] is not None:
                self.result, self.result_state = data[0], state
                self.show_result(output, mark, ranking, self.result)
            else:
                output.setPlainText(data[1] if kind == "done" else "The calculation could not be completed.")

        self.job.start(work, handle)

    def show_result(self, output, mark, ranking, result):
        ranked = result.get("ranking")
        if (
            isinstance(ranked, list)
            and ranked
            and all(isinstance(r, dict) and "name" in r and "score" in r for r in ranked)
        ):
            keys = [k for k in ("name", "score", "wins", "losses", "ties") if k in ranked[0]]
            ranking.setColumnCount(len(keys))
            ranking.setHorizontalHeaderLabels([{"name": "Option"}.get(k, k.title()) for k in keys])
            ranking.setRowCount(len(ranked))
            ranking.setMinimumHeight(min(220, 36 + 30 * len(ranked)))
            ranking.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            ranking.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            for i, result_row in enumerate(ranked):
                for j, key in enumerate(keys):
                    value = result_row.get(key, "")
                    ranking.setItem(i, j, QTableWidgetItem(f"{value:.4g}" if isinstance(value, float) else str(value)))
            ranking.show()
        output.setPlainText(plain_result(result))
        pending = bool(self.session.method_state.get("_draft_fields"))
        mark.setEnabled(not self.session.completed_at and not pending and not result.get("remaining"))
        if pending:
            instruction = (
                "Validate them in the worksheet, or discard this step to review the saved records."
                if self.can_review_saved()
                else "Return to the worksheet and choose Validate & next."
            )
            self.notice("Some guided inputs are still unvalidated. " + instruction)
        if self.session.completed_at:
            mark.setText("✓ Reviewed")

    def mark_reviewed(self):
        if (
            self.result is None
            or self.result_state != self.session.method_state
            or self.session.method_state.get("_draft_fields")
            or self.result.get("remaining")
            or has_illustrative_judgments(self.method, self.session.method_state)
        ):
            return

        def save():
            state = {key: value for key, value in self.session.method_state.items() if key != "_example_loaded"}
            candidate = replace(self.session, method_state=state, completed_at=timestamp())
            self.window.store.save(candidate, "Reviewed results (calculated locally)")
            self.session = candidate
            self.render()

        self.window.run(save)

    def brief(self):
        self.window.run(
            lambda: self.window.show_text("Decision brief", render_export(self.session, ".md", store=self.window.store))
        )

    def ai_analysis(self, *, results):
        from .ai import context_for

        context = context_for(self.session)
        state = dict(context["state"])
        state.pop("_draft_fields", None)
        context["state"] = state
        if results:
            context.update(
                method_name=METHODS[self.method].name,
                method_description=METHODS[self.method].description,
                results=self.result if self.result_state == self.session.method_state else None,
                derived_locally=derived(self.session),
            )
        return context

    def ai_fields(self):
        if self.pair_names is not None:
            return {"Comparison items": self.pair_names.toPlainText()}
        if self.form and self.mode == "worksheet":
            return {
                "focused_field": self.last_focus,
                "validation": self.message.text(),
                "inputs": {
                    f"{spec.label} ({'/'.join(map(str, path))})": value_of(widget)
                    for path, (spec, widget, _) in self.form.fields.items()
                },
            }
        if self.mode == "guided":
            return {"step": self.index + 1, "focused_field": self.last_focus, "inputs": self.guided_values()}
        return {}

    def close_editor(self):
        self.timer.stop()
        self.job.stop()
