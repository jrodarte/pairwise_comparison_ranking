"""Native desktop navigation and the question-first planning canvas."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QDialog,
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QWidget,
)

from .core import METHODS, Session
from .desktop_ai import Copilot, SettingsDialog
from .desktop_editor import AnalysisEditor
from .desktop_model import is_reviewed, next_draft, pending_handoff
from .desktop_widgets import button, card, column, combo, disclosure, entry, label, row, scroll, stylesheet
from .planning import (
    GOALS,
    WORKFLOWS,
    begin_workflow,
    recommend,
    sensitivity_from_matrix,
    sensitivity_pair,
)
from .project_progress import checklist
from .reports import export, plain_result

GOAL_HINTS = {
    "Rank alternatives": "Make trade-offs visible, then check whether your ranking holds up.",
    "Choose between options": "Compare real options, test your reasoning, and record the decision.",
    "Understand a problem": "Separate plausible explanations from the evidence that tests them.",
    "Identify risks": "Anticipate failures and decide what to prevent or watch.",
    "Forecast an outcome": "Record your beliefs, explore uncertainty, and update as evidence arrives.",
    "Plan for uncertainty": "Build distinct futures and find signals that your strategy needs to change.",
    "Explore a complex system": "Map feedback, identify bottlenecks, and decide where to intervene.",
    "Challenge a plan": "Find fragile assumptions and prioritize what to learn next.",
}
ROLE = Qt.ItemDataRole.UserRole


class DesktopWindow(QMainWindow):
    database_errors = sqlite3.Error

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.project_id = None
        self.editor = None
        self.question = None
        self.canvas = None
        self.page = "home"
        self.goal_by_project = {}
        self.setWindowTitle("ThinkTUI · Planning Studio")
        self.resize(1380, 870)
        self.setMinimumSize(750, 560)
        self.question_timer = QTimer(self, singleShot=True, interval=420)
        self.question_timer.timeout.connect(self.save_question)
        self.splitter = QSplitter()
        self.splitter.setChildrenCollapsible(False)
        self.setCentralWidget(self.splitter)
        rail = QWidget()
        rail.setProperty("surface", "rail")
        rail.setMinimumWidth(166)
        rail.setMaximumWidth(258)
        rail_layout = column(rail, margin=13, spacing=8)
        rail_layout.addWidget(label("●  ThinkTUI", "heading"))
        rail_layout.addWidget(label("PLANNING STUDIO", "eyebrow"))
        rail_layout.addSpacing(12)
        rail_layout.addWidget(button("+  New project", self.new_project, primary=True))
        rail_layout.addWidget(button("Overview", self.home))
        rail_layout.addWidget(button("Method library", self.library))
        rail_layout.addWidget(button("Decision journal", self.journal))
        rail_layout.addSpacing(12)
        rail_layout.addWidget(label("YOUR PROJECTS", "eyebrow"))
        self.projects = QListWidget()
        self.projects.setAccessibleName("Projects")
        self.projects.itemActivated.connect(lambda item: self.open_project(item.data(ROLE)))
        self.projects.itemClicked.connect(lambda item: self.open_project(item.data(ROLE)))
        rail_layout.addWidget(self.projects, 1)
        rail_layout.addWidget(button("✦  Co-planner", self.toggle_ai))
        rail_layout.addWidget(button("Settings", self.settings))
        self.splitter.addWidget(rail)
        self.copilot = Copilot(self)
        self.dock = QDockWidget("Co-planner", self)
        self.dock.setObjectName("CopilotDock")
        self.dock.setMinimumWidth(268)
        self.dock.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        self.dock.setWidget(self.copilot)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.resizeDocks([self.dock], [340], Qt.Orientation.Horizontal)
        self.dock.setVisible(store.setting("coach_open", "yes") != "no")
        self.dock.visibilityChanged.connect(self.dock_visibility)
        self.menus()
        self.apply_theme(store.setting("theme", "thinktui"))
        self.reload_projects()
        self.home()
        self.splitter.setSizes([203, 820])

    def menus(self):
        def action(menu, name, method, shortcut=None):
            obj = menu.addAction(name)
            obj.triggered.connect(lambda: method())
            if shortcut:
                obj.setShortcut(QKeySequence(shortcut))
            return obj

        file = self.menuBar().addMenu("&File")
        action(file, "New project", self.new_project, "Ctrl+N")
        action(file, "Import project snapshot…", self.import_snapshot)
        action(file, "Export project snapshot…", self.export_snapshot)
        action(file, "Save work", self.flush, "Ctrl+S")
        action(file, "Export analysis…", lambda: self.export_analysis(self.editor) if self.editor else None, "Ctrl+E")
        action(file, "Quit", self.close, "Ctrl+Q")
        nav = self.menuBar().addMenu("&Navigate")
        action(nav, "Overview", self.home, "Ctrl+O")
        action(
            nav,
            "Project canvas",
            lambda: self.open_project(self.project_id) if self.project_id else self.home(),
            "Alt+Left",
        )
        action(nav, "Method library", self.library, "Ctrl+P")
        action(nav, "Decision journal", self.journal)
        action(nav, "Advanced JSON", lambda: self.editor.switch("json") if self.editor else None, "F6")
        action(
            nav,
            "Previous guided step",
            lambda: self.editor.previous() if self.editor and self.editor.mode == "guided" else None,
            "F7",
        )
        action(
            nav,
            "Validate guided step",
            lambda: self.editor.advance() if self.editor and self.editor.mode == "guided" else None,
            "F8",
        )
        ai = self.menuBar().addMenu("&AI")
        action(ai, "Show or hide co-planner", self.toggle_ai, "F10")
        action(ai, "Challenge analysis", lambda: self.copilot.request("challenge"), "Ctrl+K")
        action(ai, "Explain results", lambda: self.copilot.request("explain"), "F9")
        action(ai, "Stop AI", self.copilot.stop, "Ctrl+G")
        action(ai, "AI settings & appearance", self.settings, "F1")
        help_menu = self.menuBar().addMenu("&Help")
        action(help_menu, "Planning studio guide", self.help)

    def dock_visibility(self, visible):
        if self.isVisible():
            try:
                self.store.set_setting("coach_open", "yes" if visible else "no")
            except sqlite3.Error:
                pass

    def toggle_ai(self):
        self.dock.setVisible(not self.dock.isVisible())

    def reveal_ai(self):
        self.dock.show()
        self.dock.raise_()

    def apply_theme(self, theme):
        self.setStyleSheet(stylesheet(theme))

    def hint(self, text):
        self.statusBar().showMessage(text, 4500)

    def run(self, task):
        """Shared error boundary. Failed writes never discard the editor."""
        try:
            return task() is not False
        except (ValueError, ArithmeticError) as exc:
            QMessageBox.warning(self, "Check your inputs", str(exc))
        except (sqlite3.Error, KeyError, IndexError, TypeError):
            QMessageBox.warning(
                self,
                "ThinkTUI",
                "Could not complete the action. Check worksheet or database access; your saved work is unchanged.",
            )
        except FileExistsError:
            QMessageBox.warning(self, "File already exists", "Choose a different filename. Nothing was overwritten.")
        except OSError:
            QMessageBox.warning(self, "File unavailable", "Check the selected file or folder and its permissions.")
        return False

    def confirm(self, title, message):
        return (
            QMessageBox.question(
                self,
                title,
                message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def show_text(self, title, text):
        dialog = QDialog(self, windowTitle=title)
        layout = column(dialog, margin=15)
        layout.addWidget(label(title, "heading"))
        view = QPlainTextEdit(readOnly=True)
        view.setPlainText(text)
        layout.addWidget(view, 1)
        layout.addLayout(row(None, button("Close", dialog.accept, primary=True)))
        dialog.resize(730, 590)
        dialog.exec()

    def reload_projects(self):
        self.projects.clear()
        for project in self.store.projects():
            item = QListWidgetItem(project["name"], self.projects)
            item.setData(ROLE, project["id"])
            if project["id"] == self.project_id:
                self.projects.setCurrentItem(item)

    def flush(self):
        return self.save_question() and (not self.editor or self.editor.flush())

    def leave(self):
        if self.flush():
            return True
        return self.confirm(
            "Leave without the unsaved edits?",
            "Some edits are invalid or could not be saved. Stay to fix them, or discard just those unsaved edits.",
        )

    def replace_view(self, widget, *, page, project=None, editor=None):
        if self.editor:
            self.editor.close_editor()
        self.question_timer.stop()
        self.question = None
        self.page, self.project_id, self.editor = page, project, editor
        if self.canvas:
            old = self.splitter.replaceWidget(1, widget)
            old.hide()
            old.deleteLater()
        else:
            self.splitter.addWidget(widget)
            self.splitter.setStretchFactor(1, 1)
        self.canvas = widget
        self.copilot.navigation(project, editor.session.id if editor else None)
        self.reload_projects()

    def page_view(self, page, title, subtitle, *, project=None, top=None):
        outer = QWidget()
        pane = column(outer, margin=22, spacing=14)
        pane.addWidget(label(top or "THINK CLEARLY  /  WORK LOCALLY", "eyebrow"))
        pane.addWidget(label(title, "hero"))
        pane.addWidget(label(subtitle))
        self.replace_view(scroll(outer), page=page, project=project)
        return pane

    def home(self):
        if not self.leave():
            return
        pane = self.page_view(
            "home",
            "Make space to think.",
            "Turn a messy question into a decision you can explain, revisit, and act on.",
        )
        welcome, content = card()
        pane.addWidget(welcome)
        content.addWidget(label("Start with what you’re trying to decide", "heading"))
        content.addWidget(
            label("Frame the question, explore it with a structured method, then review what you learned.")
        )
        content.addLayout(
            row(
                button("Start a plan  →", self.new_project, primary=True),
                button("Import snapshot", self.import_snapshot),
                None,
            )
        )
        sessions = self.store.sessions()
        due = [
            s
            for s in sessions
            if s.method_id == "journal" and METHODS["journal"].calculate(s.method_state)["review_due"]
        ]
        if due:
            pane.addLayout(
                row(
                    label(f"{len(due)} decision review(s) due", "eyebrow"),
                    button("Review decisions", self.journal),
                    None,
                )
            )
        if sessions:
            pane.addWidget(label("Pick up where you left off", "heading"))
            for session in sessions[:5]:
                self.analysis_card(pane, session, show_project=True)
        pane.addStretch()

    def new_project(self):
        if not self.leave():
            return
        dialog = QDialog(self, windowTitle="Start a plan")
        body = column(dialog, margin=20)
        body.addWidget(label("What are you trying to figure out?", "heading"))
        question = entry(hint="e.g. Which launch approach best fits our constraints?", multiline=True)
        question.setAccessibleName("Planning question")
        body.addWidget(question)
        name = entry(hint="Project name (optional if you enter a question)")
        name.setAccessibleName("Project name")
        body.addWidget(name)
        body.addWidget(label("Start with a rough question. You can change it later."))
        body.addLayout(
            row(None, button("Cancel", dialog.reject), button("Create project", dialog.accept, primary=True))
        )
        dialog.resize(535, 275)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        text = question.toPlainText().strip()
        title = name.text().strip() or " ".join(text.split())[:78]
        self.run(lambda: self.create_project(title, text))

    def create_project(self, title, question=""):
        # Compose the initial question and its audit event in one transaction.
        project = self.store.new_project(title, planning_question=question)
        self.open_project(project, checked=True)
        return project

    def open_project(self, project, *, checked=False):
        if not checked and not self.leave():
            return
        self.run(lambda: self.project_view(project))

    def project_view(self, project):
        data = self.store.project(project)
        sessions = self.store.sessions(project)
        pane = self.page_view(
            "project",
            data["name"],
            "Frame the decision, choose how to explore it, and keep the record here.",
            project=project,
            top="PROJECT CANVAS  /  FRAME → EXPLORE → REVIEW",
        )
        pane.addLayout(
            row(
                button("Manage project", self.manage_project),
                button("History", self.history),
                button("New analysis", self.library),
                None,
            )
        )
        frame, fields = card()
        pane.addWidget(frame)
        fields.addWidget(label("01   Frame the question", "heading"))
        self.question = entry(
            data["planning_question"], hint="What are you trying to decide or understand?", multiline=True
        )
        self.question.setAccessibleName("Planning question")
        self.question.textChanged.connect(lambda: self.question_timer.start())
        fields.addWidget(self.question)

        def draft_frame():
            widget = self.question

            def accept(text):
                if widget is not self.question:
                    raise ValueError("This draft belongs to a different project view.")
                widget.setPlainText(text)
                return self.save_question()

            self.copilot.draft("the project planning question, as one clear and neutral question", accept)

        fields.addLayout(row(button("✦ Refine with AI", draft_frame), None, label("Autosaves locally")))
        choose, plan = card()
        pane.addWidget(choose)
        if sessions:
            self.next_action(plan, sessions)
            _, plan = disclosure(plan, "Explore a different route", opened=False)
        else:
            plan.addWidget(label("02   Pick a route", "heading"))
        goal = combo([(g, g) for g in GOALS], self.goal_by_project.get(project, "Choose between options"))
        goal.setAccessibleName("Planning goal")
        plan.addWidget(goal)
        purpose = label("")
        stages = label("", "field")
        plan.addWidget(purpose)
        plan.addWidget(stages)

        def update():
            choice = goal.currentData()
            self.goal_by_project[project] = choice
            purpose.setText(GOAL_HINTS[choice])
            stages.setText("   →   ".join(METHODS[m].name for m in WORKFLOWS[choice]))

        goal.currentIndexChanged.connect(update)
        update()
        plan.addLayout(
            row(
                button("Start this route  →", lambda: self.start_route(goal.currentData()), primary=True),
                button("Choose one method", lambda: self.recommendations(goal.currentData())),
                None,
            )
        )
        plan.addWidget(label("Creates one draft. You review the results before starting the next step."))
        progress, next_method = checklist(sessions)
        _, coverage = disclosure(pane, "Planning coverage · why, who, what, where, when, how", opened=False)
        coverage.addWidget(label("\n".join(progress)))
        if next_method:
            coverage.addLayout(
                row(button("Work on " + METHODS[next_method].name, lambda: self.resume_method(next_method)), None)
            )
        pane.addWidget(label("03   Your work", "heading"))
        if not sessions:
            pane.addWidget(label("No analyses yet. Try the route above or browse the method library."))
        else:
            self.show_work(pane, sessions)
        pane.addStretch()

    def next_action(self, layout, sessions):
        layout.addWidget(label("02   Next action", "heading"))
        if draft := next((s for s in sessions if not is_reviewed(s)), None):
            layout.addWidget(label(draft.title, "field"))
            layout.addLayout(row(button("Resume analysis  →", lambda: self.open_analysis(draft), primary=True), None))
            return

        for source in sessions:
            if target := pending_handoff(source, sessions):
                layout.addWidget(label(source.title, "field"))
                layout.addWidget(label("Reviewed. Your next step is " + METHODS[target].name + "."))
                layout.addLayout(
                    row(
                        button("Review next handoff  →", lambda s=source, m=target: self.handoff(s, m), primary=True),
                        None,
                    )
                )
                return

        latest = sessions[0]
        layout.addWidget(label(latest.title, "field"))
        layout.addLayout(row(button("Revisit results", lambda: self.open_analysis(latest), primary=True), None))

    def save_question(self):
        self.question_timer.stop()
        if self.question is None or self.project_id is None:
            return True
        try:
            self.store.set_planning_question(self.project_id, self.question.toPlainText())
            return True
        except (KeyError, sqlite3.Error):
            self.hint("The project question could not be saved. Retry before leaving.")
            return False

    def start_route(self, goal):
        if not self.save_question():
            return

        def start():
            text = self.store.project(self.project_id)["planning_question"]
            if not text:
                self.question.setFocus()
                raise ValueError("Write the planning question first. A rough sentence is enough.")
            existing = [
                s
                for s in self.store.sessions(self.project_id)
                if s.method_state.get("workflow_goal") == goal
                and s.problem_statement == text
                and s.method_state.get("workflow_id")
            ]
            if existing:
                route = existing[0].method_state["workflow_id"]
                current = max(
                    (s for s in existing if s.method_state["workflow_id"] == route),
                    key=lambda s: s.method_state["workflow_index"],
                )
                if not self.confirm(
                    "Start a separate route?",
                    "This question already has the same route. Choose No to resume it instead.",
                ):
                    self.open_analysis(current)
                    return
            session = begin_workflow(self.project_id, goal, text)
            self.store.save(session, f"Started linked workflow: {goal}")
            self.open_analysis(session)

        self.run(start)

    def show_work(self, pane, sessions):
        groups = {}
        for session in sessions:
            state = session.method_state
            if route := state.get("workflow_id"):
                groups.setdefault(route, []).append(session)
        for group in groups.values():
            group.sort(key=lambda s: s.method_state["workflow_index"])
            first, latest = group[0], group[-1]
            state = first.method_state
            tile, layer = card()
            pane.addWidget(tile)
            layer.addWidget(label(state["workflow_goal"], "heading"))
            existing = {s.method_state["workflow_index"]: s for s in group}
            for i, method in enumerate(state["workflow_steps"]):
                s = existing.get(i)
                title = f"{i + 1:02d}   {METHODS[method].name}"
                if s:
                    layer.addLayout(
                        row(
                            button(title, lambda s=s: self.open_analysis(s)),
                            label("Reviewed" if is_reviewed(s) else "In progress"),
                            None,
                        )
                    )
                else:
                    layer.addWidget(label(title + "   ·   Upcoming"))
            if target := pending_handoff(latest, group):
                layer.addLayout(
                    row(
                        button("Review next handoff  →", lambda s=latest, m=target: self.handoff(s, m), primary=True),
                        None,
                    )
                )
        for session in sessions:
            if not session.method_state.get("workflow_id"):
                self.analysis_card(pane, session)
        pane.addLayout(row(button("Manage analyses", self.manage_analyses), None))

    def analysis_card(self, pane, session, *, show_project=False, extra=""):
        tile, layout = card()
        pane.addWidget(tile)
        method = METHODS[session.method_id]
        project = self.store.project(session.project_id)["name"] + " · " if show_project else ""
        reviewed = is_reviewed(session)
        layout.addWidget(label(f"{project}{method.name} · {'Reviewed' if reviewed else 'Draft'}", "eyebrow"))
        layout.addWidget(label(session.title, "heading"))
        if extra:
            layout.addWidget(label(extra))
        layout.addLayout(
            row(
                label("Updated " + session.updated_at[:10]),
                None,
                button(
                    "Review" if reviewed else "Resume  →",
                    lambda: self.open_analysis(session),
                    primary=not reviewed,
                ),
            )
        )

    def library(self):
        project = self.project_id
        if not self.leave():
            return
        pane = self.page_view(
            "library",
            "Method library",
            f"{len(METHODS)} structured ways to make progress. Search by name, goal, or category.",
            project=project,
        )
        search = entry(hint="Search methods…")
        search.setAccessibleName("Search methods")
        pane.addWidget(search)
        library = QListWidget()
        library.setAccessibleName("Method catalog")
        pane.addWidget(library, 1)
        description = label("")
        pane.addWidget(description)

        def selected():
            item = library.currentItem()
            if item:
                self.new_analysis(item.data(ROLE))

        def filter_methods():
            query = search.text().casefold().split()
            library.clear()
            for method in sorted(METHODS.values(), key=lambda m: (m.category, m.name)):
                goals = " ".join(g for g, choices in GOALS.items() if method.id in choices)
                words = f"{method.name} {method.category} {method.id} {method.description} {goals}".casefold()
                if all(word in words for word in query):
                    item = QListWidgetItem(f"{method.name}   ·   {method.category}", library)
                    item.setData(ROLE, method.id)
            library.setCurrentRow(0)
            if not library.count():
                description.setText("No matching methods.")

        library.currentItemChanged.connect(
            lambda item, _prev: description.setText(METHODS[item.data(ROLE)].description if item else "")
        )
        library.itemActivated.connect(lambda _item: selected())
        search.textChanged.connect(filter_methods)
        search.returnPressed.connect(selected)
        pane.addLayout(row(button("Start selected method  →", selected, primary=True), None))
        filter_methods()
        search.setFocus()

    def recommendations(self, goal):
        options = recommend(goal)
        self.method_picker("Choose one method", "Rule-based recommendations for " + goal, options, self.new_analysis)

    def method_picker(self, title, subtitle, options, callback):
        dialog = QDialog(self, windowTitle=title)
        body = column(dialog, margin=18)
        body.addWidget(label(title, "heading"))
        body.addWidget(label(subtitle))
        pick = combo([(METHODS[m].name, m) for m, _ in options])
        body.addWidget(pick)
        reasons = dict(options)
        info = label(reasons[pick.currentData()])
        body.addWidget(info)
        pick.currentIndexChanged.connect(lambda: info.setText(reasons[pick.currentData()]))
        body.addLayout(row(None, button("Cancel", dialog.reject), button("Select", dialog.accept, primary=True)))
        dialog.resize(540, 230)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            callback(pick.currentData())

    def new_analysis(self, method):
        if not self.leave():
            return
        project = self.project_id
        dialog = QDialog(self, windowTitle="Start analysis")
        body = column(dialog, margin=18)
        info = METHODS[method]
        body.addWidget(label(info.name, "heading"))
        body.addWidget(label(info.description))
        title = entry(info.name)
        title.setAccessibleName("Analysis title")
        body.addWidget(title)
        question = entry(
            self.store.project(project)["planning_question"] if project else "",
            hint="Planning question (optional)",
            multiline=True,
        )
        question.setAccessibleName("Analysis planning question")
        body.addWidget(question)
        projects = combo(
            [("Create a new project", ""), *((p["name"], p["id"]) for p in self.store.projects())], project or ""
        )
        projects.setAccessibleName("Analysis project")
        body.addWidget(projects)
        name = entry(hint="Name your new project")
        name.setVisible(not projects.currentData())
        projects.currentIndexChanged.connect(lambda: name.setVisible(not projects.currentData()))
        body.addWidget(name)
        body.addLayout(
            row(None, button("Cancel", dialog.reject), button("Open worksheet  →", dialog.accept, primary=True))
        )
        dialog.resize(530, 315)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.run(
            lambda: self.create_analysis(
                method, projects.currentData(), title.text(), question.toPlainText(), name.text()
            )
        )

    def create_analysis(self, method, project, title, question="", new_project=""):
        if not title.strip():
            raise ValueError("Give the analysis a title.")
        project = project or self.store.new_project(new_project.strip() or title, planning_question=question)
        session = Session(project, method, title.strip(), problem_statement=question.strip())
        self.store.save(session, "Created desktop analysis")
        self.open_analysis(session, checked=True)
        return session

    def resume_method(self, method):
        existing = next(
            (s for s in self.store.sessions(self.project_id) if s.method_id == method and not s.completed_at), None
        )
        self.open_analysis(existing) if existing else self.new_analysis(method)

    def open_analysis(self, session, *, checked=False):
        if not checked and not self.leave():
            return

        def opened():
            editor = AnalysisEditor(self, self.store.load(session.id))
            self.replace_view(editor, page="analysis", project=session.project_id, editor=editor)

        self.run(opened)

    def followups(self, source):
        self.method_picker(
            "Suggested next methods",
            "Choose a handoff. Only the disclosed inputs are carried into a new draft.",
            recommend(source=source),
            lambda target: self.handoff(source, target),
        )

    def handoff(self, source, target):
        def start():
            draft, existing = next_draft(self.store, self.store.load(source.id), target)
            if existing:
                self.open_analysis(draft)
                return
            fields = {
                k: v
                for k, v in draft.method_state.items()
                if not k.startswith("workflow_") and k != "source_session_id"
            }
            preview = "Planning question and objective are retained. " + (
                "Selected inputs that will be copied:\n\n" + plain_result(fields)
                if fields
                else "No worksheet judgments are copied."
            )
            if self.confirm(
                "Start " + METHODS[target].name + "?",
                preview + "\n\nReview the new draft before entering new judgments.",
            ):
                self.store.save(draft, "Linked from analysis " + source.id)
                self.open_analysis(draft)

        self.run(start)

    def sensitivity(self, source):
        def choose():
            a, b = sensitivity_pair(source)
            dialog = QDialog(self, windowTitle="Choose sensitivity pair")
            layout = column(dialog, margin=18)
            layout.addWidget(label("Compare two scored options", "heading"))
            layout.addWidget(
                label("Copies your current scores and weights. Changes in the source won’t update this analysis.")
            )
            options = [(r["name"], i) for i, r in enumerate(source.method_state["alternatives"])]
            first, second = combo(options, a), combo(options, b)
            layout.addWidget(first)
            layout.addWidget(second)
            layout.addLayout(
                row(button("Cancel", dialog.reject), button("Create linked draft", dialog.accept, primary=True))
            )
            if dialog.exec() == QDialog.DialogCode.Accepted:
                session = sensitivity_from_matrix(source, (first.currentData(), second.currentData()))
                self.store.save(session, "Linked sensitivity from " + source.id)
                self.open_analysis(session)

        self.run(choose)

    def journal(self):
        if not self.leave():
            return
        pane = self.page_view(
            "journal",
            "Decision journal",
            "Review what you chose, what happened, and what you’d do differently.",
            project=self.project_id,
        )
        pane.addLayout(row(button("+ Record a decision", lambda: self.new_analysis("journal"), primary=True), None))
        records = [s for s in self.store.sessions() if s.method_id == "journal"]

        def due(session):
            return METHODS["journal"].calculate(session.method_state)["review_due"]

        for record in sorted(records, key=lambda s: not due(s)):
            state = record.method_state
            scheduled = state.get("review_date") or "No review date"
            self.analysis_card(
                pane,
                record,
                show_project=True,
                extra=f"{'REVIEW DUE · ' if due(record) else ''}{scheduled}   ·   Chosen: {state.get('chosen') or '—'}",
            )
        if not records:
            pane.addWidget(label("No decision records yet."))
        pane.addStretch()

    def manage_project(self):
        project = self.project_id
        if not project or not self.flush():
            return
        choice, ok = QInputDialog.getItem(
            self, "Manage project", "Action", ["Rename project", "Export snapshot", "Delete project"], 0, False
        )
        if not ok:
            return
        data = self.store.project(project)
        if choice == "Rename project":
            title, ok = QInputDialog.getText(self, "Rename project", "Project name", text=data["name"])
            if ok and self.run(lambda: self.store.rename_project(project, title)):
                self.open_project(project)
        elif choice == "Export snapshot":
            self.export_snapshot()
        elif self.confirm(
            "Delete project and its analyses?",
            f"{data['name']} and its analysis history will be permanently deleted. Export a snapshot first if you need a backup.",
        ):
            if self.run(lambda: self.store.delete_project(project)):
                self.question = None
                self.home()

    def manage_analyses(self):
        project = self.project_id
        if not self.flush():
            return
        sessions = self.store.sessions(project)
        dialog = QDialog(self, windowTitle="Manage analyses")
        layout = column(dialog, margin=18)
        layout.addWidget(label("Manage analyses", "heading"))
        pick = combo([(f"{s.title} · {s.updated_at[:10]}", s.id) for s in sessions])
        layout.addWidget(pick)
        action = combo([(name, name) for name in ("Rename", "Duplicate", "Move to project", "Delete")])
        layout.addWidget(action)
        layout.addLayout(row(button("Cancel", dialog.reject), button("Continue", dialog.accept, primary=True)))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        ident = pick.currentData()
        if not ident:
            return
        selected = self.store.load(ident)
        mode = action.currentData()
        if mode == "Rename":
            text, ok = QInputDialog.getText(self, "Rename analysis", "Title", text=selected.title)
            if ok and self.run(lambda: self.store.rename_session(ident, text)):
                self.open_project(project)
        elif mode == "Duplicate":
            self.run(lambda: self.open_analysis(self.store.duplicate_session(ident)))
        elif mode == "Move to project":
            destinations = [p for p in self.store.projects() if p["id"] != project]
            if not destinations:
                self.hint("Create a second project to move this analysis.")
                return
            names = {f"{p['name']} · {p['id'][:8]}": p["id"] for p in destinations}
            dest, ok = QInputDialog.getItem(self, "Move analysis", "Destination", list(names), 0, False)
            if ok and self.run(lambda: self.store.move_session(ident, names[dest])):
                self.open_project(project)
        elif self.confirm(
            "Delete analysis?", f"{selected.title} and its own event history will be permanently deleted."
        ):
            if self.run(lambda: self.store.delete_session(ident)):
                self.open_project(project)

    def history(self):
        if not self.project_id or not self.flush():
            return
        dialog = QDialog(self, windowTitle="Project history")
        body = column(dialog, margin=18)
        body.addWidget(label("Project history", "heading"))
        split = QSplitter()
        listing = QListWidget()
        details = QPlainTextEdit(readOnly=True)
        split.addWidget(listing)
        split.addWidget(details)
        body.addWidget(split, 1)
        events = []
        for event in self.store.project_events(self.project_id):
            events.append(
                (
                    event["timestamp"],
                    "Changed planning question",
                    f"Before\n{event['before']}\n\nAfter\n{event['after']}",
                )
            )
        for s in self.store.sessions(self.project_id):
            for event in self.store.events(s.id):
                changes = event["changes"]
                events.append(
                    (
                        event["timestamp"],
                        event["description"],
                        s.title
                        + "\n\n"
                        + (plain_result(json.loads(changes)) if changes else "No field-level details."),
                    )
                )
        events.sort(reverse=True)
        listing.addItems([f"{ts[:16].replace('T', ' ')} · {name}" for ts, name, _ in events])
        listing.currentRowChanged.connect(lambda i: details.setPlainText(events[i][2] if i >= 0 else "No events yet."))
        listing.setCurrentRow(0)
        body.addLayout(row(None, button("Done", dialog.accept)))
        dialog.resize(855, 570)
        dialog.exec()

    def export_snapshot(self):
        if not self.project_id:
            self.hint("Open a project first.")
            return
        if not self.flush():
            return
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Export project snapshot",
            "project-snapshot.json",
            "JSON snapshot (*.json)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if filename:
            path = Path(filename)
            if not path.suffix:
                path = path.with_suffix(".json")

            def save():
                if path.suffix.lower() != ".json":
                    raise ValueError("Use a .json filename for project snapshots.")
                content = json.dumps(
                    self.store.snapshot(self.project_id), ensure_ascii=False, indent=2, allow_nan=False
                )
                with path.open("x", encoding="utf-8") as file:
                    file.write(content)
                self.hint("Snapshot exported")

            self.run(save)

    def import_snapshot(self):
        if not self.leave():
            return
        name, _ = QFileDialog.getOpenFileName(self, "Import project snapshot", "", "JSON snapshot (*.json)")
        if name:

            def load():
                with Path(name).open("rb") as file:
                    content = file.read(10_000_001)
                if len(content) > 10_000_000:
                    raise ValueError("Snapshots must be no larger than 10 MB.")
                project = self.store.import_snapshot_text(content.decode("utf-8"))
                self.open_project(project, checked=True)
                self.hint("Imported as a new project")

            self.run(load)

    def export_analysis(self, editor):
        if not editor.flush():
            return
        name, filter_ = QFileDialog.getSaveFileName(
            self,
            "Export analysis",
            "decision-brief.md",
            "Markdown brief (*.md);;JSON analysis (*.json)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if name:
            path = Path(name)
            if not path.suffix:
                path = path.with_suffix(".json" if filter_.startswith("JSON") else ".md")
            if self.run(lambda: export(editor.session, path, store=self.store)):
                self.hint("Analysis exported")

    def settings(self):
        SettingsDialog(self).exec()

    def ai_context(self, mode):
        editor = self.editor
        if mode != "coach" and not editor and not (mode == "draft" and self.question):
            return None
        project = self.store.project(self.project_id) if self.project_id else None
        if mode != "coach":
            return (
                editor.ai_analysis(results=mode == "explain")
                if editor
                else {"planning_question": self.question.toPlainText()}
            )
        context = {
            "screen": self.page,
            "app_guide": "ThinkTUI Desktop: Overview → Start a plan → Project canvas (Frame, Route, Work). Worksheet → Validate & next or Review; mark reviewed and approve the next handoff. Use Method library for a single analysis. Settings configures AI. Do not suggest terminal menus or keys.",
        }
        if project:
            context["project"] = {
                "name": project["name"],
                "planning_question": self.question.toPlainText() if self.question else project["planning_question"],
                "analyses": [
                    {"title": s.title, "method": s.method_id, "reviewed": bool(s.completed_at)}
                    for s in self.store.sessions(self.project_id)
                ],
            }
        if editor:
            context["current_analysis"] = editor.ai_analysis(results=True)
            context["on_screen"] = editor.ai_fields()
        return context

    def help(self):
        self.show_text(
            "ThinkTUI Desktop",
            "Frame → Explore → Review\n\nStart with a question, not a tool. Choose a suggested route or one method. Review local results before approving handoffs.\n\nCtrl+N New project · Ctrl+O Overview · Ctrl+P Method library\nCtrl+S Save · Ctrl+E Export · F6 Advanced JSON · F7/F8 Guided back/next\nF10 Co-planner · F1 Settings · Ctrl+K Challenge · Ctrl+G Stop AI\n\nAI never changes your scores or decisions. Inspect the sharing notice before asking. Use private notes for material you do not want shared.\n\nDesktop and terminal clients share the same database. Avoid editing the same analysis in both simultaneously.",
        )

    def closeEvent(self, event):
        if not self.leave():
            event.ignore()
            return
        self.copilot.stop()
        if self.editor:
            self.editor.close_editor()
        event.accept()
