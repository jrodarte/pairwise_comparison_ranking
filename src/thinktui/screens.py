"""Keyboard-first workspace screens. Every change is persisted immediately."""

from __future__ import annotations

import asyncio
import json
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Footer,
    Input,
    TextArea,
)

from pairwise_prioritizer.comparison_engine import create_project, decide, next_pair, skip, undo
from pairwise_prioritizer.models import Item, Outcome, Project

from . import credentials
from .ai import (
    AUTO_NOTE,
    EFFORT_PROVIDERS,
    PRESETS,
    AIRequest,
    ProviderConfig,
    SubscriptionCLI,
    config_for,
    connect,
    context_for,
    create,
    describe,
    effort_levels,
    key_status,
    parse_json_object,
    public_error,
    selected_provider,
    sharing_destination,
    status_label,
    visible_text,
)
from .ai_setup import AISetupRequired, prompt_ai_setup, prompt_missing_key, require_ai_setup
from .coach import CoachHost
from .context_offers import offers
from .core import ASSUMPTION_STATUSES, METHODS, Session, ThinkingMethod, assumption_status_label, timestamp
from .explain import ExplainDialog
from .field_ai import FieldHelpMixin, text_only
from .form_model import ILLUSTRATIVE_JUDGMENTS_NOTICE, has_illustrative_judgments
from .guided_workflow import GUIDED
from .issue_tree import add as tree_add
from .issue_tree import delete as tree_delete
from .issue_tree import edit as tree_edit
from .issue_tree import toggle as tree_toggle
from .issue_tree import visible as tree_visible
from .path_picker import ExportPicker, suggested_filename, user_path
from .planning import planned_next, sensitivity_from_matrix, sensitivity_pair
from .planning_screen import PlanningScreen
from .presentation import command_label, instructions, touch_ui
from .project_progress import checklist
from .reports import export
from .safe_widgets import DataTable, Header, Label, Select, Static
from .text_field import TextField
from .themes import THEME_CHOICES
from .workspace_layout import WorkspaceLayout, ai_pane_header, reveal_touch_ai


class AIStatus(Static):
    """Animated progress line so a slow AI request (e.g. a cold local model) visibly keeps working."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    SLOW_AFTER = 15

    def on_mount(self) -> None:
        self.started = 0.0
        self.label = ""
        self.phase = ""
        self.frame = 0
        self.timer = None

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def running(self) -> bool:
        return self.timer is not None

    def start(self, label: str, phase: str) -> None:
        self.started, self.label, self.phase, self.frame = time.monotonic(), label, phase, 0
        if self.timer is None:
            self.timer = self.set_interval(0.25, self.tick)
        self.tick()

    def set_phase(self, phase: str, label: str | None = None) -> None:
        self.phase = phase
        self.label = label or self.label
        self.tick()

    def tick(self) -> None:
        self.frame = (self.frame + 1) % len(self.FRAMES)
        waiting = self.phase.startswith(("waiting", "loading", "connecting", "sending"))
        hint = (
            " · still working; local models can be slow on first use"
            if waiting and self.elapsed >= self.SLOW_AFTER
            else ""
        )
        desktop_hint = instructions(self, "  (Ctrl+G stops)", "")
        self.update(f"{self.FRAMES[self.frame]} {self.label} · {self.phase} · {self.elapsed:.0f}s{hint}{desktop_hint}")

    def finish(self, message: str) -> None:
        if self.timer is not None:
            self.timer.stop()
            self.timer = None
        self.update(f"{message} · {self.elapsed:.0f}s" if self.started else message)


class Base(CoachHost, Screen):
    def chrome(self) -> ComposeResult:
        yield Header()
        yield Footer()

    @property
    def workbench(self):
        return self.app


class DeleteProjectDialog(ModalScreen[bool]):
    """Deliberate confirmation; Return starts on Cancel, not the destructive button."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, name: str, analysis_count: int) -> None:
        super().__init__()
        self.project_name = name
        self.analysis_count = analysis_count

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Delete project permanently?", classes="hero")
            yield Static(
                f"{self.project_name}\n\nThis will permanently delete {self.analysis_count} "
                f"{'analysis' if self.analysis_count == 1 else 'analyses'} and their event history. This cannot be undone.",
                markup=False,
            )
            with Horizontal(classes="actions"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button("Delete project permanently", id="confirm-delete", variant="error")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-delete")

    def action_cancel(self) -> None:
        self.dismiss(False)


class HelpDialog(ModalScreen[None]):
    BINDINGS = [("escape", "dismiss_help", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            if touch_ui(self):
                yield Label("ThinkTUI on a touchscreen", classes="hero")
                yield Static(
                    "Tap a row to open it or a field to edit it. Swipe to scroll, including sideways in wide tables.\n"
                    "Projects and Methods are at the bottom. More has actions for the current screen.\n"
                    "Open Worksheet or AI workspace at the top of an analysis. Co-planner is available separately.\n"
                    "Tap Save or Validate & next to keep your work. Export opens Android's file picker.",
                    classes="muted",
                )
                yield Button("Close", id="close", variant="primary")
                return
            yield Label("ThinkTUI keyboard help", classes="hero")
            yield Static(
                "Tab / Shift+Tab: move focus. Enter: activate selected button or row.\n"
                "Ctrl+O: Home · Ctrl+P: Methods · Ctrl+N: New project · Esc: go back.\n"
                "F1: AI settings (provider, API key and model). Save or go back to resume your work.\n"
                "Project: F2 rename analysis · Del delete analysis · Ctrl+D duplicate · Ctrl+M move.\n"
                "Forms: Ctrl+S calculate / finish · F6 Advanced JSON · Ctrl+E export · F9 explain results with AI.\n"
                "F10, ✕ Close or the right-edge strip: show or hide the AI co-planner (P on Home starts a guided walkthrough).\n"
                "Analysis panes: F5 hides/shows AI (or ✕ Hide) · Shift+F5 hides/shows editor · click the collapsed strip to restore.\n"
                "Vim-like navigation outside text fields: J/K next/previous focus or list row; "
                "H/L editor/AI pane (or table column). Tab/Shift+Tab always work.\n"
                "Guided: F7 previous · F8 or Ctrl+S validate/next · F6 Advanced JSON.\n"
                "Pairwise only: A/D choose, T tie, S skip, U undo.\n"
                "Issue tree: A child · S sibling · F fold focused branch · D asks before subtree deletion.\n"
                "Question-mark leaf labels on a Finished Issue Tree can feed Key Assumptions.\n"
                "AI: request explicitly; review text then Accept. Ctrl+G stops; numeric judgments are yours.",
                markup=False,
            )
            yield Button(command_label(self, "Close", "Esc"), id="close", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#close", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_dismiss_help(self) -> None:
        self.dismiss(None)


class AnalysisDialog(ModalScreen[str | None]):
    """Rename or confirm deletion without relying on a mouse."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, label: str, *, delete: bool = False, on_confirm: Callable[[str], bool] | None = None) -> None:
        super().__init__()
        self.label = label
        self.delete = delete
        self.on_confirm = on_confirm

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Delete analysis permanently?" if self.delete else "Rename", classes="hero")
            yield Static(
                self.label + ("\nThis deletes its history too. This cannot be undone." if self.delete else ""),
                markup=False,
            )
            if not self.delete:
                yield Input(value=self.label, id="new-name")
            with Horizontal(classes="actions"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button(
                    "Delete analysis" if self.delete else "Save name",
                    id="confirm",
                    variant="error" if self.delete else "success",
                )

    def on_mount(self) -> None:
        self.query_one("#cancel" if self.delete else "#new-name").focus()

    def confirm(self) -> None:
        value = "DELETE" if self.delete else self.query_one("#new-name", Input).value.strip()
        if self.on_confirm is not None and not self.on_confirm(value):
            return  # Validation failed: keep the dialog, input and saved data intact.
        self.dismiss(value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if not self.delete:
            self.confirm()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm":
            self.confirm()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class DeleteBranchDialog(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, label: str) -> None:
        super().__init__()
        self.label = label

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Delete this branch and all descendants?", classes="hero")
            yield Static(self.label + "\nThis cannot be undone.", markup=False)
            with Horizontal(classes="actions"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button("Delete subtree", id="confirm", variant="error")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm")

    def action_cancel(self) -> None:
        self.dismiss(False)


class MoveAnalysisDialog(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, projects: list[tuple[str, str]], on_confirm: Callable[[str], bool] | None = None) -> None:
        super().__init__()
        self.projects = projects
        self.on_confirm = on_confirm

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Move analysis and its history to another project?", classes="hero")
            yield Select(
                [(name, project_id) for project_id, name in self.projects], id="destination", allow_blank=False
            )
            with Horizontal(classes="actions"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button("Move analysis", id="confirm")

    def on_mount(self) -> None:
        self.query_one("#destination", Select).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm":
            destination = str(self.query_one("#destination", Select).value)
            if self.on_confirm is not None and not self.on_confirm(destination):
                return
            self.dismiss(destination)
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


def confirm_project_deletion(screen: Base, project_id: str) -> None:
    app = screen.workbench
    try:
        project = app.store.project(project_id)
        count = len(app.store.sessions(project_id))
    except KeyError:
        app.notify("Project no longer exists", severity="error")
        app.home()
        return

    def finish(confirmed: bool) -> None:
        if not confirmed:
            return
        try:
            app.store.delete_project(project_id)
        except (KeyError, sqlite3.Error):
            app.notify("Could not delete project; database changes were rolled back.", severity="error")
            return
        if app.session and app.session.project_id == project_id:
            app.session = None
        app.home()
        app.notify("Project deleted")

    app.push_screen(DeleteProjectDialog(project["name"], count), finish)


class Home(Base):
    BINDINGS = [
        ("n", "new", "New project"),
        ("m", "methods", "Methods"),
        ("s", "settings", "Settings"),
        ("j", "journal", "Journal"),
        ("h", "choose", "Help me choose"),
        ("p", "coplan", "AI co-planner"),
        ("d", "delete", "Delete selected"),
    ]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            if touch_ui(self):
                yield Label("Projects", classes="hero")
                with Horizontal(classes="actions home-actions"):
                    yield Button("New project", id="new", variant="primary")
                    yield Button("Import snapshot", id="import_snapshot")
                yield Label("Recent work", classes="heading")
                yield Static("Tap a project to continue.", classes="muted")
                yield DataTable(id="projects", cursor_type="row")
                yield Static("", id="review-due", classes="muted")
                with Horizontal(classes="actions home-actions"):
                    yield Button("Method library", id="methods")
                    yield Button("AI settings", id="settings")
                    yield Button("Decision journal", id="journal")
                    yield Button("Help me choose", id="choose")
                yield Button("Plan with AI co-planner", id="coplan")
                return
            yield Label("ThinkTUI", classes="hero")
            yield Static("Structured Thinking & Decision Toolkit\nLocal-first · AI optional", classes="muted")
            with Horizontal(classes="actions"):
                yield Button(command_label(self, "New project", "N"), id="new", variant="primary")
                yield Button(command_label(self, "Method library", "M"), id="methods")
                yield Button(command_label(self, "AI settings", "S"), id="settings")
                yield Button(command_label(self, "Decision journal", "J"), id="journal")
                yield Button(command_label(self, "Help me choose", "H"), id="choose")
            with Horizontal(classes="actions"):
                yield Button(command_label(self, "Plan with AI co-planner", "P"), id="coplan")
                yield Static(
                    instructions(
                        self,
                        "A step-by-step teacher that stays beside every screen (F10 shows or hides it).",
                        "A step-by-step teacher. Open or close it from Co-planner at any time.",
                    ),
                    classes="muted",
                )
            yield Static("", id="review-due", classes="muted")
            yield Label("Recent work", classes="heading")
            yield Static(
                instructions(
                    self,
                    "Select a project to open · D deletes the highlighted project (with confirmation).",
                    "Tap a project to open it. Project tools are inside each project.",
                ),
                classes="muted",
            )
            if not touch_ui(self):
                yield Button("Delete highlighted project  D", id="delete")
            with Horizontal(classes="actions"):
                yield Input(placeholder="Import project snapshot: /path/to/backup.json", id="import-path")
                yield Button("Import snapshot", id="import_snapshot")
            yield DataTable(id="projects", cursor_type="row")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Project", "Analyses", "Updated")
        self.project_rows = []
        for row in self.workbench.store.projects():
            self.project_rows.append(row["id"])
            sessions = self.workbench.store.sessions(row["id"])
            table.add_row(
                row["name"],
                str(len(sessions)),
                max((s.updated_at[:16] for s in sessions), default=row["created_at"][:16]),
                key=row["id"],
            )
        if self.project_rows and not touch_ui(self):
            table.focus()
        due = sum(
            METHODS["journal"].calculate(session.method_state)["review_due"]
            for session in self.workbench.store.sessions()
            if session.method_id == "journal"
        )
        self.query_one("#review-due", Static).update(
            instructions(
                self,
                f"{due} decision review(s) due · press J to open the journal",
                f"{due} decision review(s) due · open Decision journal",
            )
            if due
            else "Decision reviews: none due"
        )

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.workbench.project_id = str(event.row_key.value)
        self.workbench.show_project()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        getattr(self, f"action_{event.button.id}")()

    def action_new(self) -> None:
        self.workbench.switch_screen(NewProject())

    def action_methods(self) -> None:
        self.workbench.action_methods()

    def action_settings(self) -> None:
        self.workbench.action_ai_settings()

    def action_journal(self) -> None:
        self.workbench.switch_screen(JournalList())

    def action_choose(self) -> None:
        self.workbench.switch_screen(PlanningScreen())

    def action_coplan(self) -> None:
        self.workbench.start_coach()

    def action_import_snapshot(self) -> None:
        if documents := getattr(self.app, "documents", None):
            documents.open_snapshot()
            return
        try:
            path = user_path(self.query_one("#import-path", Input).value)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        if path.suffix.lower() != ".json":
            self.notify("Choose a .json snapshot file", severity="warning")
            return
        try:
            if path.stat().st_size > 10_000_000:
                raise ValueError("Snapshot exceeds the 10 MB import limit")
            content = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            self.notify(f"Could not read snapshot: {exc}", severity="error")
            return
        try:
            self.workbench.project_id = self.workbench.store.import_snapshot_text(content)
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RecursionError) as exc:
            self.notify(f"Could not import snapshot: {exc}", severity="error")
            return
        self.workbench.show_project()
        self.notify("Project snapshot imported as a new project")

    def action_delete(self) -> None:
        cursor = self.query_one("#projects", DataTable).cursor_row
        if not 0 <= cursor < len(self.project_rows):
            self.notify("No project selected", severity="warning")
            return
        confirm_project_deletion(self, self.project_rows[cursor])


class NewProject(Base):
    BINDINGS = [("escape", "back", "Home")]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("New project", classes="hero")
            yield Input(placeholder="Project name", id="name")
            yield Button("Create", id="create", variant="primary")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, _: Input.Submitted) -> None:
        self.create()

    def on_button_pressed(self, _: Button.Pressed) -> None:
        self.create()

    def create(self) -> None:
        try:
            self.workbench.project_id = self.workbench.store.new_project(self.query_one(Input).value)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        except sqlite3.Error:
            self.notify(
                "Could not create project: database is read-only or busy. Your name is still here.", severity="error"
            )
            return
        if self.workbench.pending_method_id:
            self.workbench.method_id = self.workbench.pending_method_id
            self.workbench.pending_method_id = None
            self.workbench.switch_screen(NewAnalysis())
        else:
            self.workbench.show_project()

    def action_back(self) -> None:
        self.workbench.home()


class ProjectView(Base):
    BINDINGS = [
        ("escape", "back", "Home"),
        ("m", "methods", "Methods"),
        ("h", "history", "History"),
        ("d", "delete", "Delete project"),
        ("delete", "delete_analysis", "Delete analysis"),
        ("f2", "rename_analysis", "Rename analysis"),
        ("ctrl+d", "duplicate_analysis", "Duplicate analysis"),
        ("ctrl+m", "move_analysis", "Move analysis"),
    ]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("Project analyses", classes="hero")
            yield Label("Shared planning question", classes="heading")
            yield Input(
                value=self.workbench.store.project(self.workbench.project_id)["planning_question"],
                placeholder="What are we trying to understand or decide?",
                id="project-question",
            )
            yield Button("Save planning question", id="save-question")
            yield Static(
                instructions(
                    self,
                    "Select an analysis to resume; create another from the method library.",
                    "Tap an analysis to resume or hold its row for rename, move and other actions.",
                ),
                classes="muted",
            )
            if touch_ui(self):
                with Horizontal(classes="actions touch-short-actions"):
                    yield Button("Add analysis", id="methods", variant="primary")
                    yield Button("Export snapshot", id="export_snapshot")
                yield DataTable(id="analyses", cursor_type="row")
                with Horizontal(classes="actions touch-short-actions"):
                    yield Button("History", id="history")
                    yield Button("New journal entry", id="journal")
                    yield Button("Plan workflow", id="plan")
                    yield Button("Rename project", id="rename-project")
                    yield Button("Delete project", id="delete")
            else:
                with Horizontal(classes="actions"):
                    yield Button("Add analysis  M", id="methods", variant="primary")
                    yield Button("History  H", id="history")
                    yield Button("Delete project  D", id="delete")
                    yield Button("New journal entry", id="journal")
                    yield Button("Plan workflow", id="plan")
                with Horizontal(classes="actions"):
                    yield Input(placeholder="Export snapshot to /path/to/backup.json", id="snapshot-path")
                    yield Button("Export project snapshot", id="export_snapshot")
            progress, suggested = checklist(self.workbench.store.sessions(self.workbench.project_id))
            yield Label("Planning progress · Why / Who / What / Where / When / How", classes="heading")
            yield Static("\n".join(progress), classes="muted")
            if suggested:
                yield Button("Suggested next: " + METHODS[suggested].name, id="next-step")
            if not touch_ui(self):
                yield DataTable(id="analyses", cursor_type="row")
                with Horizontal(classes="actions"):
                    yield Button("Rename project", id="rename-project")
                    yield Button("Rename analysis  F2", id="rename-analysis")
                    yield Button("Delete analysis  Del", id="delete-analysis")
                    yield Button("Duplicate analysis  Ctrl+D", id="duplicate-analysis")
                    yield Button("Move analysis  Ctrl+M", id="move-analysis")

    def on_mount(self) -> None:
        self.question_timer = None
        self.question_value = self.workbench.store.project(self.workbench.project_id)["planning_question"]
        table = self.query_one(DataTable)
        table.add_columns("Analysis", "Method", "Status", "Updated")
        self.analysis_rows = []
        for session in self.workbench.store.sessions(self.workbench.project_id):
            state = session.method_state
            progress = (
                f"{state['workflow_index'] + 1}/{len(state['workflow_steps'])} · "
                + ("Finished" if session.completed_at else "Draft")
                if "workflow_steps" in state
                else "Finished"
                if session.completed_at
                else "Draft"
            )
            self.analysis_rows.append(session.id)
            table.add_row(
                session.title,
                METHODS[session.method_id].name,
                progress,
                session.updated_at[:16],
                key=session.id,
            )
        if self.analysis_rows and not touch_ui(self):
            table.focus()

    def save_question(self) -> None:
        if self.question_timer is not None:
            self.question_timer.stop()
            self.question_timer = None
        editor = self.query("#project-question")
        value = editor.first().value if editor else self.question_value
        project_id = self.workbench.project_id
        try:
            if value.strip() != self.workbench.store.project(project_id)["planning_question"]:
                self.workbench.store.set_planning_question(project_id, value)
        except sqlite3.Error:
            self.notify("Could not save the project question. Check database access before exiting.", severity="error")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "project-question":
            self.question_value = event.value
            if self.question_timer is None:
                self.question_timer = self.set_timer(0.6, self.save_question)
            else:
                self.question_timer.reset()

    def on_unmount(self) -> None:
        if self.question_timer is not None:
            self.save_question()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.save_question()
        self.workbench.open_session(self.workbench.store.load(str(event.row_key.value)), guided=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "next-step":
            _, suggested = checklist(self.workbench.store.sessions(self.workbench.project_id))
            if suggested:
                self.workbench.method_id = suggested
                self.workbench.switch_screen(NewAnalysis())
        elif event.button.id == "save-question":
            self.save_question()
            self.notify("Planning question saved for future analyses")
        elif event.button.id == "history":
            self.action_history()
        elif event.button.id == "rename-analysis":
            self.action_rename_analysis()
        elif event.button.id == "delete-analysis":
            self.action_delete_analysis()
        elif event.button.id == "rename-project":
            self.action_rename_project()
        elif event.button.id == "duplicate-analysis":
            self.action_duplicate_analysis()
        elif event.button.id == "move-analysis":
            self.action_move_analysis()
        elif event.button.id == "delete":
            self.action_delete()
        elif event.button.id == "journal":
            self.workbench.method_id = "journal"
            self.workbench.switch_screen(NewAnalysis())
        elif event.button.id == "plan":
            self.workbench.switch_screen(PlanningScreen())
        elif event.button.id == "export_snapshot":
            self.action_export_snapshot()
        else:
            self.action_methods()

    def selected_analysis(self) -> Session | None:
        table = self.query_one("#analyses", DataTable)
        if not 0 <= table.cursor_row < len(self.analysis_rows):
            self.notify("Select an analysis first", severity="warning")
            return None
        return self.workbench.store.load(self.analysis_rows[table.cursor_row])

    def action_rename_analysis(self) -> None:
        session = self.selected_analysis()
        if session:

            def rename(value: str) -> bool:
                try:
                    self.workbench.store.rename_session(session.id, value)
                except ValueError as exc:
                    self.notify(str(exc), severity="warning")
                    return False
                except sqlite3.Error:
                    self.notify("Could not rename analysis; check database access.", severity="error")
                    return False
                return True

            def finish(value: str | None) -> None:
                if value:
                    self.workbench.show_project()

            self.workbench.push_screen(AnalysisDialog(session.title, on_confirm=rename), finish)

    def action_delete_analysis(self) -> None:
        session = self.selected_analysis()
        if session:

            def finish(value: str | None) -> None:
                if value == "DELETE":
                    try:
                        self.workbench.store.delete_session(session.id)
                    except (sqlite3.Error, KeyError):
                        self.notify("Could not delete analysis; no changes were committed.", severity="error")
                        return
                    if self.workbench.session and self.workbench.session.id == session.id:
                        self.workbench.session = None
                    self.workbench.show_project()

            self.workbench.push_screen(AnalysisDialog(session.title, delete=True), finish)

    def action_duplicate_analysis(self) -> None:
        session = self.selected_analysis()
        if session:
            try:
                self.workbench.store.duplicate_session(session.id)
            except (sqlite3.Error, ValueError):
                self.notify("Could not duplicate analysis; check database access.", severity="error")
                return
            self.workbench.show_project()

    def action_move_analysis(self) -> None:
        session = self.selected_analysis()
        if not session:
            return
        targets = [
            (row["id"], row["name"]) for row in self.workbench.store.projects() if row["id"] != session.project_id
        ]
        if not targets:
            self.notify("Create another project before moving an analysis", severity="warning")
            return

        def move(project_id: str) -> bool:
            try:
                self.workbench.store.move_session(session.id, project_id)
            except ValueError as exc:
                self.notify(str(exc), severity="warning")
                return False
            except sqlite3.Error:
                self.notify("Could not move analysis; check database access.", severity="error")
                return False
            return True

        def finish(project_id: str | None) -> None:
            if project_id:
                self.workbench.show_project()

        self.workbench.push_screen(MoveAnalysisDialog(targets, on_confirm=move), finish)

    def action_rename_project(self) -> None:
        project_id = self.workbench.project_id

        def finish(value: str | None) -> None:
            if value:
                try:
                    self.workbench.store.rename_project(project_id, value)
                except (sqlite3.Error, ValueError):
                    self.notify("Could not rename project; check database access.", severity="error")
                    return
                self.workbench.show_project()

        self.workbench.push_screen(AnalysisDialog(self.workbench.store.project(project_id)["name"]), finish)

    def action_delete(self) -> None:
        if self.workbench.project_id:
            confirm_project_deletion(self, self.workbench.project_id)

    def action_export_snapshot(self) -> None:
        if documents := getattr(self.app, "documents", None):
            if self.question_timer is not None:
                self.save_question()
            documents.save_snapshot(self.workbench.project_id)
            return
        try:
            path = user_path(self.query_one("#snapshot-path", Input).value)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        if path.suffix.lower() != ".json":
            self.notify("Choose a .json filename", severity="warning")
            return
        try:
            data = self.workbench.store.snapshot(self.workbench.project_id)
            content = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(content)
        except (OSError, ValueError, KeyError) as exc:
            self.notify(f"Could not export snapshot: {exc}", severity="error")
            return
        self.notify(f"Project snapshot exported to {path}")

    def action_history(self) -> None:
        self.workbench.switch_screen(History())

    def action_methods(self) -> None:
        self.workbench.action_methods()

    def action_back(self) -> None:
        self.save_question()
        self.workbench.home()


class History(Base):
    """Read-only, project-scoped append-only event history."""

    BINDINGS = [("escape", "back", "Project")]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("Project analysis history", classes="hero")
            yield Static(
                "Select an event to inspect saved field changes. Events before database v2 have descriptions only.",
                classes="muted",
            )
            yield DataTable(id="events", cursor_type="row")
            yield Static("Select an event for before/after details", id="event-details", markup=False)

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("When (UTC)", "Analysis", "Event")
        events = [
            (event["timestamp"], session.title, event["description"], event["changes"])
            for session in self.workbench.store.sessions(self.workbench.project_id)
            for event in self.workbench.store.events(session.id)
        ]
        events.extend(
            (
                row["timestamp"],
                self.workbench.store.project(self.workbench.project_id)["name"],
                "Updated shared planning question",
                json.dumps([{"field": "planning question", "before": row["before"], "after": row["after"]}]),
            )
            for row in self.workbench.store.project_events(self.workbench.project_id)
        )
        self.displayed_events = sorted(events, reverse=True)
        for when, title, description, _ in self.displayed_events:
            table.add_row(when[:19], title, description)
        table.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        row = event.data_table.cursor_row
        if not 0 <= row < len(self.displayed_events):
            return
        changes = json.loads(self.displayed_events[row][3])

        def display(value: object) -> str:
            if isinstance(value, (dict, list)):
                return (
                    f"{len(value)} {'fields' if isinstance(value, dict) else 'entries'} (open the analysis for details)"
                )
            if isinstance(value, str):
                try:
                    return self.workbench.store.load(value).title
                except KeyError:
                    return value[:80] + ("…" if len(value) > 80 else "")
            return str(value)

        self.query_one("#event-details", Static).update(
            "\n".join(
                f"{entry['field'].replace('_', ' ')}: {display(entry.get('before'))} → {display(entry.get('after'))}"
                for entry in changes
            )
            if changes
            else "No field differences recorded."
        )

    def action_back(self) -> None:
        self.workbench.show_project()


class JournalList(Base):
    """Decision records across projects; select one to resume or review."""

    BINDINGS = [("escape", "back", "Home")]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("Decision journal", classes="hero")
            yield Static("Select a decision to review. Create new entries inside a project.", classes="muted")
            yield DataTable(id="decisions", cursor_type="row")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Decision", "Chosen", "Review", "Updated")
        for session in self.workbench.store.sessions():
            if session.method_id == "journal":
                state = session.method_state
                result = METHODS["journal"].calculate(state)
                review = ("DUE · " if result["review_due"] else "") + (state.get("review_date") or "—")
                table.add_row(
                    state.get("decision") or session.title,
                    state.get("chosen", "—"),
                    review,
                    session.updated_at[:16],
                    key=session.id,
                )
        table.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.workbench.open_session(self.workbench.store.load(str(event.row_key.value)))

    def action_back(self) -> None:
        self.workbench.home()


class Library(Base):
    BINDINGS = [("escape", "back", "Back")]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("Method library", classes="hero")
            yield Static(
                "Search by problem, category or method. Select a method to begin; calculations stay local.",
                classes="muted",
            )
            yield Input(placeholder="Search methods (e.g. risks, forecast, rank)", id="method-search")
            yield DataTable(id="methods", cursor_type="row")

    def on_mount(self) -> None:
        self.mobile_order = getattr(self.app, "mobile_layout", False)
        columns = ("Method", "Category", "Description") if self.mobile_order else ("Category", "Method", "Description")
        self.query_one(DataTable).add_columns(*columns)
        self.refresh_methods("")
        self.query_one("#method-search", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "method-search":
            self.refresh_methods(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "method-search":
            self.query_one("#methods", DataTable).focus()

    @staticmethod
    def matching_methods(query: str) -> list[ThinkingMethod]:
        term = query.casefold().strip()

        def order(method: ThinkingMethod) -> tuple:
            label = method.name.casefold()
            relevance = 0 if label == term else 1 if label.startswith(term) else 2 if term in label else 3
            return (relevance if term else 0, method.category, label)

        return [
            method
            for method in sorted(METHODS.values(), key=order)
            if term in f"{method.name} {method.category} {method.description}".casefold()
        ]

    def refresh_methods(self, query: str) -> None:
        table = self.query_one("#methods", DataTable)
        table.clear()
        for method in self.matching_methods(query):
            labels = (method.name, method.category) if self.mobile_order else (method.category, method.name)
            table.add_row(*labels, method.description, key=method.id)
        if table.row_count:
            table.move_cursor(row=0)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.select_method(str(event.row_key.value))

    def select_method(self, method_id: str) -> None:
        self.workbench.method_id = method_id
        if self.workbench.project_id is None:
            self.workbench.pending_method_id = self.workbench.method_id
            self.notify("Create or open a project first", severity="warning")
            self.workbench.switch_screen(NewProject())
        else:
            self.workbench.switch_screen(NewAnalysis())

    def action_back(self) -> None:
        self.workbench.show_project() if self.workbench.project_id else self.workbench.home()


class NewAnalysis(Base):
    BINDINGS = [("escape", "back", "Library")]

    def compose(self) -> ComposeResult:
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("Start " + METHODS[self.workbench.method_id].name, classes="hero")
            yield Input(placeholder="Analysis title", id="title")
            yield TextField(placeholder="What are you trying to understand or decide?", id="problem")
            yield TextField(placeholder="Objective (optional)", id="objective")
            yield Button("Start", id="start", variant="primary")

    def on_mount(self) -> None:
        if self.workbench.project_id:
            self.query_one("#problem", TextField).value = self.workbench.store.project(self.workbench.project_id)[
                "planning_question"
            ]
        self.query_one("#title", Input).focus()

    def on_button_pressed(self, _: Button.Pressed) -> None:
        self.start()

    def start(self) -> None:
        title = self.query_one("#title", Input).value.strip()
        if not title:
            self.notify("Enter a title", severity="error")
            return
        session = Session(
            project_id=self.workbench.project_id,
            method_id=self.workbench.method_id,
            title=title,
            problem_statement=self.query_one("#problem", TextField).value,
            objective=self.query_one("#objective", TextField).value,
        )
        existing = {s.title.casefold() for s in self.workbench.store.sessions(self.workbench.project_id)}
        if title.casefold() in existing:
            self.notify("An analysis already has this title; choose a distinct title", severity="warning")
            return
        try:
            self.workbench.store.save(session, "Created analysis")
        except (sqlite3.Error, ValueError):
            self.notify(
                "Could not create analysis; database is read-only or busy. Your draft remains here.", severity="error"
            )
            return
        self.workbench.open_session(session, guided=True)

    def action_back(self) -> None:
        self.workbench.action_methods()


# Short, structured journal values stay one-line inputs; prose fields wrap and grow.
JOURNAL_SHORT_FIELDS = {"decision_date", "confidence", "review_date"}


def journal_field(session: Session, field: str, hint: str) -> Input | TextField:
    value = str(session.method_state.get(field, ""))
    if field in JOURNAL_SHORT_FIELDS:
        return Input(value=value, placeholder=hint, id=f"journal-{field}")
    return TextField(value, placeholder=hint, id=f"journal-{field}")


# Ranked-entry editors (Key Assumptions Check, Premortem). Each optional text field is
# (key, label, why). Ratings are separate inputs and always user-supplied.
ENTRY_NOUN = {"assumptions": "assumption", "premortem": "failure mode"}
ENTRY_TEXT_FIELDS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "assumptions": (
        (
            "basis",
            "Why do you believe it? (optional)",
            "Current basis or evidence. Why: separates an assumption from a known fact.",
        ),
        (
            "action",
            "Validation test (optional)",
            "How you will check it. Why: a high-risk assumption needs a test before you rely on it.",
        ),
        (
            "change_mind",
            "Disproved if… (optional)",
            "The test result that would show this assumption is wrong. Why: deciding it before you test "
            "keeps the result honest.",
        ),
    ),
    "premortem": (
        (
            "category",
            "Cause cluster (optional)",
            "Group similar causes, e.g. People, Technology, Market. Why: clusters reveal shared root causes.",
        ),
        (
            "action",
            "Preventive action (optional)",
            "What you will do now to prevent or soften it. Why: a useful risk needs a response.",
        ),
        ("owner", "Owner (optional)", "Who acts on the prevention. Why: unowned actions rarely happen."),
        (
            "warning_sign",
            "Early warning sign (optional)",
            "What you would see if this failure were starting. Why: lets you react before it is too late.",
        ),
    ),
}


def entry_input_id(key: str) -> str:
    # "action" keeps its historical id so saved tests, docs and AI drafts still target it.
    return "action" if key == "action" else f"entry-{key}"


class IssueBranchTable(DataTable):
    """Use the viewport, not a previous row's measured width, on touch screens."""

    wrap_width: int | None = None

    def on_resize(self, event: events.Resize) -> None:
        if not getattr(self.app, "mobile_layout", False):
            return
        # Reserve space even before the vertical scrollbar first appears.
        width = event.size.width - self.styles.scrollbar_size_vertical - 2 * self.cell_padding
        if width >= 4 and width != self.wrap_width:
            self.wrap_width = width
            self.screen.refresh_tree()


class Workspace(FieldHelpMixin, Base):
    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        method = self.workbench.session.method_id
        if action in {"left", "right", "skip"}:
            return method in {"pairwise", "issue_tree"}
        if action in {"tie", "undo"}:
            return method == "pairwise"
        if action in {"tree_toggle", "tree_sibling"}:
            return method == "issue_tree"
        if action == "new_entry":
            return method in ENTRY_NOUN
        if action == "toggle_entry_row":
            return method in ENTRY_NOUN and bool(self.query("#entry-list")) and self.query_one("#entry-list").has_focus
        return True

    BINDINGS = [
        ("a", "left", "Left"),
        ("d", "right", "Right"),
        ("t", "tie", "Tie"),
        ("s", "skip", "Skip"),
        ("u", "undo", "Undo"),
        ("escape", "back", "Project"),
        ("ctrl+s", "save", "Save"),
        Binding("f6", "form", "Form", priority=True),
        ("ctrl+k", "challenge", "Challenge"),
        ("f9", "explain", "Explain results"),
        Binding("ctrl+g", "stop_ai", "Stop AI", priority=True),
        ("ctrl+e", "export", "Export"),
        Binding("f", "tree_toggle", "Fold tree", priority=False),
        Binding("shift+enter", "tree_sibling", "Add sibling", priority=True),
        Binding("plus", "new_entry", "New entry"),
        Binding("space", "toggle_entry_row", "Expand row"),
    ]

    def compose(self) -> ComposeResult:
        session = self.workbench.session
        yield from self.chrome()
        with WorkspaceLayout() as layout:
            if touch_ui(self):
                yield layout.touch_navigation()
            with VerticalScroll(classes="editor-pane"):
                yield Label(f"{session.title}  ·  {METHODS[session.method_id].name}", classes="hero")
                yield Static(
                    session.problem_statement or "Define the question as clearly as you can.",
                    classes="muted",
                )
                if session.method_id == "pairwise":
                    yield Static(
                        instructions(
                            self,
                            "Enter one alternative per line, then compare all pairs. A/D choose, T tie, S skip, U undo.",
                            "Enter one alternative per line. Start comparisons, then tap your preference for each pair.",
                        ),
                        classes="muted",
                    )
                    if "ranking" not in session.method_state:
                        yield TextField(multiline=True, id="items")
                        yield Button("Start comparisons", id="initialize", variant="primary")
                        yield Static("", id="results")
                    else:
                        yield Static("", id="pair")
                        with Horizontal(classes="actions touch-short-actions"):
                            yield Button(instructions(self, "A · Left", "Choose left"), id="left")
                            yield Button(instructions(self, "D · Right", "Choose right"), id="right")
                            yield Button(instructions(self, "T · Tie", "Tie"), id="tie")
                            yield Button(instructions(self, "S · Skip", "Skip"), id="skip")
                            yield Button(instructions(self, "U · Undo", "Undo last comparison"), id="undo")
                        yield Static("", id="results")
                else:
                    method_instructions = {
                        "matrix": 'Enter JSON: {"criteria":[{"name":"Value","weight":3,"direction":"benefit"}],"alternatives":[{"name":"A","scores":[8]},{"name":"B","scores":[6]}]}',
                        "assumptions": "List what your plan takes for granted, rate each one, then test the riskiest first.",
                        "premortem": "Imagine it failed in 12 months. Record each cause, rate it, then choose prevention.",
                        "issue_tree": instructions(
                            self,
                            "Select a branch, type a label, Enter adds its child; Shift+Enter adds a sibling. A/S/D work on the tree; Edit changes a label; Tab folds.",
                            "Enter a branch label and tap Add root, or select an existing branch to add a child or sibling.",
                        ),
                        "journal": "Record your reasoning now; later compare the actual outcome without conflating decision quality and luck.",
                    }
                    if hasattr(METHODS[session.method_id], "example"):
                        yield Static(
                            instructions(
                                self,
                                "Advanced JSON worksheet: enter your own judgments/data or press F6 for the form. ",
                                "Advanced JSON worksheet: enter your own judgments or switch back to the form. ",
                            )
                            + "Illustrative examples are NOT evidence and cannot be saved unchanged. "
                            + METHODS[session.method_id].description,
                            classes="muted",
                        )
                        yield TextField(multiline=True, id="structured-input")
                        yield Button("Validate · Calculate · Save", id="structured-calculate", variant="primary")
                        yield Button(
                            "Guided steps" if session.method_id in GUIDED else command_label(self, "Form view", "F6"),
                            id="guided",
                        )
                    else:
                        yield Static(method_instructions[session.method_id], classes="muted")
                    if hasattr(METHODS[session.method_id], "example"):
                        pass  # generic workflow above replaces the method-specific editor
                    elif session.method_id == "matrix":
                        yield TextField(multiline=True, id="matrix-input")
                        with Horizontal(classes="actions"):
                            yield Button("Calculate & save", id="calculate", variant="primary")
                            if (
                                not METHODS["matrix"].validate(session.method_state)
                                and len(session.method_state.get("criteria", [])) >= 2
                            ):
                                first, second = sensitivity_pair(session)
                                options = [
                                    (f"{i + 1}. {row['name']}", i)
                                    for i, row in enumerate(session.method_state["alternatives"])
                                ]
                                yield Static("Choose two options (top two ranked by default) for sensitivity.")
                                yield Select(options, value=first, allow_blank=False, id="sensitivity-first")
                                yield Select(options, value=second, allow_blank=False, id="sensitivity-second")
                            yield Button("Test sensitivity of two options", id="sensitivity")
                            yield Button("Guided steps", id="guided")
                    elif session.method_id == "journal":
                        # Spec §36 order: record the decision now; the last two fields wait for the review.
                        now_fields = (
                            ("decision", "Decision to make"),
                            ("decision_date", "Decision date YYYY-MM-DD (optional)"),
                            ("context", "Context · what situation prompted this? (optional)"),
                            ("alternatives", "Alternatives considered"),
                            ("chosen", "Chosen option"),
                            ("expected_outcome", "Expected outcome"),
                            ("confidence", "Confidence 0–100 (optional)"),
                            ("assumptions", "Important assumptions (optional)"),
                            ("risks", "Risks (optional)"),
                            ("review_date", "Review date YYYY-MM-DD"),
                        )
                        review_fields = (
                            ("actual_outcome", "Actual outcome (at review)"),
                            ("lessons", "Lessons learned (at review)"),
                        )
                        with Collapsible(title="Record the decision now", collapsed=False, classes="form-section"):
                            for field, hint in now_fields:
                                yield Label(hint, classes="heading")
                                yield journal_field(session, field, hint)
                            yield Label("Rationale · Why this choice?", classes="heading")
                            yield TextField(
                                str(session.method_state.get("rationale", "")), multiline=True, id="journal-rationale"
                            )
                        with Collapsible(title="At the review date", collapsed=False, classes="form-section"):
                            yield Static(
                                "Fill these in later. Judge the decision by what was knowable then, not only by the "
                                "outcome.",
                                classes="muted",
                            )
                            for field, hint in review_fields:
                                yield Label(hint, classes="heading")
                                yield journal_field(session, field, hint)
                        yield Button("Save decision record", id="journal-save", variant="primary")
                    elif session.method_id == "issue_tree":
                        yield Static(
                            instructions(
                                self,
                                "Add a '?' at the end of a leaf question to offer it to Key Assumptions. Enter adds a child; S adds a sibling (Shift+Enter may not work in every terminal). F folds when the tree is focused; Tab moves focus.",
                                "End a leaf label with a '?' to offer that question as a starting point in Key Assumptions.",
                            ),
                            classes="muted",
                        )
                        yield TextField(placeholder="Branch label (select a row for child/sibling/edit)", id="entry")
                        with Horizontal(classes="actions touch-short-actions"):
                            yield Button("Add root", id="tree-root")
                            yield Button(instructions(self, "A · Add child", "Add child"), id="tree-child")
                            yield Button(instructions(self, "S · Add sibling", "Add sibling"), id="tree-sibling")
                            yield Button("Edit label", id="tree-edit")
                            yield Button(
                                instructions(self, "D · Delete subtree (confirm)", "Delete subtree"), id="tree-delete"
                            )
                            yield Button(instructions(self, "F · Fold / unfold", "Fold / unfold"), id="tree-toggle")
                        yield IssueBranchTable(id="tree", cursor_type="row")
                    else:
                        noun = ENTRY_NOUN[session.method_id]
                        yield Label(
                            "Ranked assumptions · highest risk first"
                            if session.method_id == "assumptions"
                            else "Ranked failure modes · highest priority first",
                            classes="heading",
                        )
                        yield Static(
                            instructions(
                                self,
                                "Enter edits the selected row; Space shows its full text; + starts a new entry. ",
                                "Tap a row to edit it. Choose Show full text to expand the list. ",
                            )
                            + "The ranking is calculated locally from your ratings whenever you save.",
                            classes="muted",
                        )
                        yield DataTable(id="entry-list", cursor_type="row")
                        with Horizontal(classes="actions"):
                            yield Button(f"+ New {noun}", id="new-entry", variant="primary")
                            yield Button("Edit selected", id="edit-entry")
                            yield Button("Delete selected", id="delete-entry")
                            yield Button("Show full text", id="expand-entries")
                        if session.method_id == "assumptions":
                            suggestions = offers(
                                "assumptions", self.workbench.store.sessions(session.project_id), session.id
                            )
                            if suggestions:
                                yield Static(
                                    "Earlier issue-tree questions (labels only): "
                                    + "; ".join(suggestions["statements"]),
                                    classes="muted",
                                )
                                yield Button("Use next issue-tree question", id="use-issue-offer")
                        yield Label(f"New {noun}", id="entry-mode", classes="heading")
                        yield Label(
                            "Assumption" if session.method_id == "assumptions" else "What went wrong?",
                            classes="heading",
                        )
                        yield Static(
                            "One testable claim your plan depends on. Why: this is what you will check."
                            if session.method_id == "assumptions"
                            else "Imagine it is 12 months from now and the plan failed. One cause per entry. "
                            "Why: this is what you will prevent.",
                            classes="muted",
                        )
                        with Horizontal(classes="field-editor"):
                            yield TextField(
                                placeholder="Assumption" if session.method_id == "assumptions" else "Failure cause",
                                id="entry",
                            )
                            yield Button(
                                "Draft text",
                                id="help-entry",
                                classes="ai-trigger",
                                tooltip="Draft text for this statement",
                            )
                            yield Button(
                                "Suggest rows",
                                id="help-rows",
                                classes="ai-trigger",
                                tooltip="Suggest several statement rows for review",
                            )
                            if session.method_id == "assumptions":
                                yield Button(
                                    "Suggest one",
                                    id="suggest",
                                    classes="ai-trigger",
                                    tooltip="Suggest one assumption for review in the AI panel",
                                )
                        text_fields = ENTRY_TEXT_FIELDS[session.method_id]
                        # Statement context first, then the user's ratings, then responses.
                        leading = text_fields[:1]
                        trailing = text_fields[1:]
                        for key, label, why in leading:
                            yield Label(label, classes="heading")
                            yield Static(why, classes="muted")
                            yield TextField(placeholder=label.removesuffix(" (optional)"), id=entry_input_id(key))
                        yield Label(
                            "Confidence (0–100)" if session.method_id == "assumptions" else "Likelihood (0–100)",
                            classes="heading",
                        )
                        yield Static(
                            "How sure are you it holds, 0–100. Why: low confidence means test before relying on it."
                            if session.method_id == "assumptions"
                            else "How likely this failure is, 0–100. Why: likelihood changes which risks to tackle first.",
                            classes="muted",
                        )
                        yield Input(id="confidence", type="integer", placeholder="Your rating, 0–100")
                        yield Label(
                            "Impact if wrong (1–10)" if session.method_id == "assumptions" else "Impact (1–10)",
                            classes="heading",
                        )
                        yield Static(
                            "Your rating, 1–10. Why: larger consequences need closer attention.", classes="muted"
                        )
                        yield Input(id="impact", type="integer", placeholder="Your rating, 1–10")
                        for key, label, why in trailing:
                            yield Label(label, classes="heading")
                            yield Static(why, classes="muted")
                            with Horizontal(classes="field-editor"):
                                yield TextField(placeholder=label.removesuffix(" (optional)"), id=entry_input_id(key))
                                if key == "action":
                                    yield Button(
                                        "Draft text",
                                        id="help-action",
                                        classes="ai-trigger",
                                        tooltip="Draft action text",
                                    )
                        if session.method_id == "assumptions":
                            yield Label("Test result", classes="heading")
                            yield Static(
                                "Update as you test. Why: a disproved or mixed result should change the plan.",
                                classes="muted",
                            )
                            yield Select(
                                [(assumption_status_label(status), status) for status in ASSUMPTION_STATUSES],
                                value="Untested",
                                allow_blank=False,
                                id="entry-status",
                            )
                        yield Static("", id="dedicated-feedback", classes="muted")
                        with Horizontal(classes="actions"):
                            yield Button(f"Add {noun}", id="add", variant="primary")
                            yield Button("Cancel edit", id="cancel-edit", disabled=True)
                            yield Button("Use next accepted row", id="next-draft-row")
                    yield Static("", id="results")
                yield Label(
                    "Overall: what would change your conclusion?"
                    if session.method_id in ENTRY_NOUN
                    else "What would change your mind?",
                    classes="heading",
                )
                with Horizontal(classes="field-editor"):
                    yield TextField(session.method_state.get("change_mind", ""), id="change-mind")
                    if session.method_id in {"assumptions", "premortem"}:
                        yield Button(
                            "Draft text",
                            id="help-change-mind",
                            classes="ai-trigger",
                            tooltip="Draft a change-of-mind observation",
                        )
                if session.method_id in {"assumptions", "premortem"}:
                    yield Static(
                        "About the analysis as a whole, separate from each entry. Why: it makes review actionable.",
                        classes="muted",
                    )
                with Horizontal(classes="actions"):
                    yield Button(command_label(self, "Export", "Ctrl+E"), id="export")
                    yield Button("Choose location…", id="export-browse")
                    yield Button(command_label(self, "Challenge", "Ctrl+K"), id="challenge")
                    yield Button(command_label(self, "Explain results", "F9"), id="explain")
                    yield Button(command_label(self, "Stop AI", "Ctrl+G"), id="stop-ai", disabled=True)
                    yield Button("Mark finished", id="finish-stage")
                    yield Button(
                        "Continue planned workflow" if planned_next(session) else "Recommended next method", id="plan"
                    )
                yield Input(placeholder="Export path: ~/decision.md or ~/decision.json", id="export-path")
            yield Static("⋮", classes="pane-handle")
            with VerticalScroll(classes="ai-pane"):
                yield ai_pane_header("AI workspace", touch=touch_ui(self))
                yield Static(
                    "REMOTE → selected provider unless local. Sharing on request: method, problem, objective, assumptions and full method state; not notes/history.",
                    classes="muted",
                )
                yield Static(self.provider_status(), id="workspace-provider-status", classes="muted")
                yield AIStatus("", id="ai-status")
                if touch_ui(self):
                    yield Button("Stop AI", id="pane-stop-ai", disabled=True)
                yield Static("", id="ai-response")
                if session.method_id == "assumptions":
                    yield TextField(placeholder="Edit proposed assumption before accepting", id="suggestion")
                    with Horizontal(classes="ai-actions"):
                        yield Button("Accept", id="accept")
                        yield Button("Dismiss", id="dismiss")
                if session.method_id in {"assumptions", "premortem"}:
                    yield Static(
                        "Text-only draft · edit before Accept; you supply every numeric rating.", classes="muted"
                    )
                    yield Static("", id="field-help-status", classes="muted")
                    yield TextArea(id="field-help-preview")
                    with Horizontal(classes="ai-actions"):
                        yield Button("Accept", id="help-accept")
                        yield Button("Dismiss", id="help-dismiss")
                        yield Button(command_label(self, "Stop", "Ctrl+G"), id="help-stop")

    def provider_status(self) -> str:
        shortcut = instructions(self, "F1: AI settings", "More → AI settings")
        return f"AI: {status_label(self.workbench.store)} · {shortcut}"

    def on_screen_resume(self) -> None:
        super().on_screen_resume()
        for status in self.query("#workspace-provider-status").results(Static):
            status.update(self.provider_status())

    def on_resize(self) -> None:
        self.query_one(WorkspaceLayout).update_split(self.size.width < 100)

    def on_mount(self) -> None:
        self.on_resize()
        self.refresh_bindings()
        session = self.workbench.session
        self.journal_timer = None
        self.tree_editing: str | None = None
        self.tree_rows: list[str] = []
        self.pending_ai_rows: list[str] = list(session.method_state.get("_text_row_drafts", []))
        self.accepted_draft = False
        self.editing_entry_index: int | None = None
        # Ranked rows showing their full wrapped text, by saved entry index.
        self.expanded_entries: set[int] = set()
        if self.pending_ai_rows and session.method_id in {"assumptions", "premortem"}:
            self.query_one("#entry", TextField).value = self.pending_ai_rows[0]
            self.accepted_draft = True
        if session.method_id == "issue_tree":
            self.query_one("#tree", DataTable).add_column("Issue branches")
        if session.method_id in {"assumptions", "premortem"}:
            table = self.query_one("#entry-list", DataTable)
            # Fixed widths for text columns let an expanded row wrap its full text.
            for label, width in (
                (
                    ("Assumption", 34),
                    ("Risk priority", None),
                    ("Quadrant", None),
                    ("Test result", 14),
                    ("Validation test", 28),
                )
                if session.method_id == "assumptions"
                else (
                    ("Failure cause", 34),
                    ("Risk priority", None),
                    ("Cluster", 14),
                    ("Prevention", 28),
                    ("Owner", 14),
                )
            ):
                table.add_column(label, width=width)
        if session.method_id == "matrix":
            self.query_one("#matrix-input", TextArea).load_text(
                json.dumps(session.method_state, indent=2) if session.method_state else ""
            )
        elif hasattr(METHODS[session.method_id], "example"):
            state = session.method_state
            metadata = {key: value for key, value in state.items() if key.startswith("workflow_")}
            worksheet = metadata if not state or len(state) == len(metadata) else state
            self.query_one("#structured-input", TextArea).load_text(json.dumps(worksheet, indent=2, ensure_ascii=False))
        self.refresh_results()

    def persist(self, description: str) -> None:
        try:
            self.workbench.store.save(self.workbench.session, description)
        except (sqlite3.Error, ValueError):
            self.notify(
                "Could not save; database is busy or changed elsewhere. Keep this window open.", severity="error"
            )

    def field_help_session(self) -> Session:
        return self.workbench.session

    def apply_field_help(self, target: str, text: str, rows: bool) -> None:
        if self.workbench.session.method_id not in {"assumptions", "premortem"}:
            return
        if rows and target == "entries":
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if not lines:
                return
            self.pending_ai_rows.extend(lines)
            self.workbench.session.method_state["_text_row_drafts"] = list(self.pending_ai_rows)
            self.persist("Accepted text-only row drafts")
            if not self.query_one("#entry", TextField).value.strip():
                self.query_one("#entry", TextField).value = self.pending_ai_rows[0]
                self.accepted_draft = True
            self.query_one("#confidence", Input).value = ""
            self.query_one("#impact", Input).value = ""
            return
        if target in {"entry", "action", "change-mind"}:
            self.query_one(f"#{target}", TextField).value = text
            if target == "entry":
                self.accepted_draft = True

    def dedicated_feedback(self) -> None:
        if self.workbench.session.method_id not in {"assumptions", "premortem"}:
            return
        targets = self.query("#dedicated-feedback")
        if not targets or len(self.query("#entry, #confidence, #impact")) != 3:
            return
        statement = self.query_one("#entry", TextField).value.strip()
        confidence = self.query_one("#confidence", Input).value.strip()
        impact = self.query_one("#impact", Input).value.strip()
        message = "Describe the assumption or failure mode." if not statement else ""
        for raw, label, minimum, maximum in (
            (confidence, "Confidence / likelihood", 0, 100),
            (impact, "Impact", 1, 10),
        ):
            if raw:
                try:
                    value = int(raw)
                    if not minimum <= value <= maximum:
                        raise ValueError
                except ValueError:
                    message = f"{label}: enter your own whole number from {minimum} to {maximum}."
                    break
        if not message and confidence and impact:
            if self.workbench.session.method_id == "assumptions":
                row = {"confidence": int(confidence), "impact": int(impact)}
                score = METHODS["assumptions"].risk(row)
                placement = f" · {METHODS['assumptions'].quadrant(row)}"
            else:
                score, placement = int(confidence) * int(impact), ""
            message = f"Local risk priority preview: {score:g}{placement}. Your ratings are not set by AI."
        targets.first().update(message)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id and event.input.id.startswith("journal-"):
            self.workbench.session.method_state[event.input.id.removeprefix("journal-")] = event.value
            self.schedule_journal_save()
        elif event.input.id == "change-mind":
            state = self.workbench.session.method_state
            if state.get("change_mind", "") != event.value:
                state["change_mind"] = event.value
                self.schedule_journal_save()
        elif event.input.id in {"entry", "action", "confidence", "impact"}:
            self.dedicated_feedback()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id == "journal-rationale":
            self.workbench.session.method_state["rationale"] = event.text_area.text
            self.schedule_journal_save()

    def schedule_journal_save(self) -> None:
        if self.journal_timer is None:
            self.journal_timer = self.set_timer(0.5, self.flush_journal)
        else:
            self.journal_timer.reset()

    def flush_journal(self) -> None:
        if self.journal_timer is not None:
            self.journal_timer.stop()
            self.journal_timer = None
            self.persist("Updated editor fields")
            self.refresh_results()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "entry" and self.workbench.session.method_id == "issue_tree":
            self.tree_action("child" if self.selected_tree_node() else "root")

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "tree":
            # Selection changes the target, never replaces a drafted label.
            self.tree_editing = None
        elif event.data_table.id == "entry-list":
            self.edit_selected_entry()

    def selected_tree_node(self) -> dict | None:
        table = self.query_one("#tree", DataTable)
        index = table.cursor_row
        if not 0 <= index < len(self.tree_rows):
            return None
        return next(
            (
                node
                for node, _ in tree_visible(self.workbench.session.method_state)
                if node["id"] == self.tree_rows[index]
            ),
            None,
        )

    def refresh_tree(self, selected_id: str | None = None) -> None:
        table = self.query_one("#tree", IssueBranchTable)
        rows = tree_visible(self.workbench.session.method_state)
        if selected_id is None and 0 <= table.cursor_row < len(self.tree_rows):
            selected_id = self.tree_rows[table.cursor_row]
        width = table.wrap_width
        table.clear(columns=width is not None)
        if width is not None:
            table.add_column("Issue branches", width=width)
        self.tree_rows = [node["id"] for node, _ in rows]
        parents = {node["parent_id"] for node, _ in rows}
        for node, depth in rows:
            marker = "▸" if node.get("collapsed") else "▾" if node["id"] in parents else "·"
            if width is None:
                table.add_row(f"{'  ' * depth}{marker} {node['label']}", key=node["id"])
            else:
                indent = min(depth * 2, width // 3)
                label = Text(f"{' ' * indent}{marker} {node['label']}", overflow="fold")
                table.add_row(label, height=None, key=node["id"])
        if self.tree_rows:
            table.move_cursor(row=self.tree_rows.index(selected_id) if selected_id in self.tree_rows else 0)

    def tree_action(self, operation: str) -> None:
        if self.workbench.session.method_id != "issue_tree":
            return
        state = self.workbench.session.method_state
        node = self.selected_tree_node()
        label_input = self.query_one("#entry", TextField)
        label = label_input.value
        try:
            if operation == "root":
                selected = tree_add(state, label)
            elif operation in {"child", "sibling"}:
                if node is None:
                    raise ValueError("Select a branch first (or add a root)")
                selected = tree_add(
                    state,
                    label,
                    parent_id=node["id"] if operation == "child" else node["parent_id"],
                    after_id=None if operation == "child" else node["id"],
                )
                if operation == "child" and node.get("collapsed"):
                    tree_toggle(state, node["id"])
            elif operation == "edit":
                if node is None:
                    raise ValueError("Select a branch first")
                tree_edit(state, node["id"], label)
                selected = node["id"]
            elif operation == "toggle":
                if node is None:
                    return
                tree_toggle(state, node["id"])
                selected = node["id"]
            elif operation == "delete":
                if node is None:
                    return
                selected_id = node["id"]

                def finish(confirmed: bool) -> None:
                    if confirmed:
                        tree_delete(state, selected_id)
                        self.persist("Issue tree: deleted subtree")
                        self.refresh_tree()

                self.workbench.push_screen(DeleteBranchDialog(node["label"]), finish)
                return
            else:
                return
        except (ValueError, KeyError) as exc:
            self.notify(str(exc), severity="error")
            return
        self.tree_editing = None
        label_input.value = ""
        self.persist(f"Issue tree: {operation}")
        self.refresh_tree(selected)
        if operation in {"root", "child", "sibling"}:
            label_input.focus()
        else:
            self.query_one("#tree", DataTable).focus()

    def action_tree_sibling(self) -> None:
        if self.workbench.session.method_id == "issue_tree" and self.query_one("#entry", TextField).has_focus:
            self.tree_action("sibling")

    def refresh_entry_list(self, ranked: list[dict]) -> None:
        table = self.query_one("#entry-list", DataTable)
        table.clear()
        entries = self.workbench.session.method_state.get("entries", [])
        for row in ranked:
            index = next(i for i, entry in enumerate(entries) if entry is row)
            if self.workbench.session.method_id == "assumptions":
                cells = (
                    f"{METHODS['assumptions'].risk(row):g}",
                    METHODS["assumptions"].quadrant(row),
                    assumption_status_label(row.get("status")),
                    row.get("action") or "—",
                )
            else:
                cells = (
                    f"{row.get('likelihood', 0) * row.get('impact', 0):g}",
                    row.get("category") or "—",
                    row.get("action") or "—",
                    row.get("owner") or "—",
                )
            table.add_row(
                row["statement"], *cells, key=str(index), height=None if index in self.expanded_entries else 1
            )
        expand = self.query("#expand-entries")
        if expand:
            expand.first(Button).label = "One line per row" if self.expanded_entries else "Show full text"

    def action_toggle_entry_row(self) -> None:
        """Space on a ranked row shows or hides its full wrapped text."""
        index = self.selected_entry_index()
        if index is None:
            return
        self.expanded_entries ^= {index}
        self.redraw_entry_list(keep=index)

    def toggle_all_entry_rows(self) -> None:
        entries = self.workbench.session.method_state.get("entries", [])
        self.expanded_entries = set() if self.expanded_entries else set(range(len(entries)))
        self.redraw_entry_list(keep=self.selected_entry_index())

    def redraw_entry_list(self, keep: int | None) -> None:
        self.refresh_results()
        if keep is not None:
            table = self.query_one("#entry-list", DataTable)
            table.move_cursor(row=table.get_row_index(str(keep)))

    def selected_entry_index(self) -> int | None:
        table = self.query_one("#entry-list", DataTable)
        if not 0 <= table.cursor_row < table.row_count:
            return None
        index = int(table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value)
        return index if index < len(self.workbench.session.method_state.get("entries", [])) else None

    def refresh_results(self) -> None:
        session = self.workbench.session
        state = session.method_state
        output = self.query_one("#results", Static)
        if session.method_id == "pairwise" and "ranking" in state:
            project = Project.from_dict(state["ranking"])
            pair = next_pair(project)
            names = {item.id: item.name for item in project.items}
            self.query_one("#pair", Static).update(
                f"{names[pair[0]]}   vs   {names[pair[1]]}  ·  {project.total - project.remaining}/{project.total}"
                if pair
                else "All comparisons complete. Reopen to review results."
            )
            rows = METHODS["pairwise"].calculate(state)["ranking"]
            output.update(
                "\n".join(
                    f"{r['rank']}. {r['name']}  {r['score']:.1f}  W{r['wins']} L{r['losses']} T{r['ties']}"
                    for r in rows
                )
            )
        elif session.method_id == "issue_tree":
            self.refresh_tree()
        elif session.method_id == "assumptions":
            try:
                result = METHODS["assumptions"].calculate(state) if state.get("entries") else {}
            except Exception:
                result = {}
                output.update("Review the assumption ratings before calculating.")
            rows = result.get("priorities", [])
            self.refresh_entry_list(rows)
            review = result.get("review")
            summary = (
                [f"Tests: {review['progress']}"]
                + [f"Disproved — revisit the plan: {item}" for item in review["disproved"]]
                + [f"TEST FIRST, not yet tested: {item}" for item in review["untested_test_first"]]
                if review
                else []
            )
            output.update(
                "\n".join(
                    summary
                    + [
                        f"{i}. {r['statement']} · risk {METHODS['assumptions'].risk(r):g} · "
                        f"{r['confidence']}% confidence · impact {r['impact']}/10 · "
                        f"{METHODS['assumptions'].quadrant(r)} · {assumption_status_label(r.get('status'))} · "
                        f"Test: {r.get('action') or 'not defined'}"
                        + (f" · Disproved if: {r['change_mind']}" if r.get("change_mind") else "")
                        for i, r in enumerate(rows, 1)
                    ]
                )
            )
        elif session.method_id == "premortem":
            try:
                rows = METHODS["premortem"].calculate(state)["risks"] if state.get("entries") else []
            except Exception:
                rows = []
                output.update("Review the failure mode ratings before calculating.")
            self.refresh_entry_list(rows)
            output.update(
                "\n".join(
                    f"{i}. {r['statement']} · likelihood {r.get('likelihood', 1)}% · "
                    f"impact {r.get('impact', 1)}/10 · priority {r.get('likelihood', 1) * r.get('impact', 1)}"
                    + (f" · Cluster: {r['category']}" if r.get("category") else "")
                    + f" · Prevent: {r.get('action') or 'not defined'}"
                    + (f" · Owner: {r['owner']}" if r.get("owner") else "")
                    + (f" · Warning sign: {r['warning_sign']}" if r.get("warning_sign") else "")
                    for i, r in enumerate(rows, 1)
                )
            )
        elif session.method_id == "journal":
            result = METHODS["journal"].calculate(state)
            status = "REVIEW DUE" if result["review_due"] else result["status"]
            output.update(
                f"{status} · Chosen: {state.get('chosen') or 'not set'} · "
                f"Review: {state.get('review_date') or 'not set'}\n"
                "Decision quality and outcome quality are different; review the rationale after resolution."
            )
        elif session.method_id == "matrix" and state.get("criteria"):
            try:
                output.update(json.dumps(METHODS["matrix"].calculate(state), indent=2))
            except ValueError as exc:
                output.update(str(exc))
        elif hasattr(METHODS[session.method_id], "example"):
            if state and any(key != "change_mind" for key in state):
                if session.method_id == "monte_carlo":
                    output.update("Running deterministic simulation…")
                    self.run_worker(self.compute_simulation(state, save=False), group="simulation", exclusive=True)
                    return
                try:
                    result = METHODS[session.method_id].calculate(state)
                    output.update(
                        "Calculated locally · user-supplied inputs\n" + json.dumps(result, ensure_ascii=False, indent=2)
                    )
                except (ValueError, TypeError, KeyError) as exc:
                    output.update("Saved input needs review: " + str(exc))
            else:
                output.update("Draft · replace the example and calculate to save.")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action in {"left", "right", "tie", "skip", "undo"}:
            self.compare(action)
        elif action == "initialize":
            names = [s.strip() for s in self.query_one("#items", TextArea).text.splitlines() if s.strip()]
            try:
                project = create_project(self.workbench.session.title, [Item(name=n) for n in names])
            except ValueError as exc:
                self.notify(str(exc), severity="error")
                return
            self.workbench.session.method_state["ranking"] = project.to_dict()
            self.persist("Created pairwise comparison set")
            self.workbench.open_session(self.workbench.session)
        elif action in {"calculate", "structured-calculate"}:
            try:
                method = METHODS[self.workbench.session.method_id]
                field = "#matrix-input" if action == "calculate" else "#structured-input"
                state = json.loads(self.query_one(field, TextArea).text)
                if not isinstance(state, dict):
                    raise ValueError("Input must be a JSON object")
                saved = self.workbench.session.method_state
                prior_matrix = (saved.get("criteria"), saved.get("alternatives")) if method.id == "matrix" else None
                links = ("source_session_id", "workflow_id", "workflow_goal", "workflow_steps", "workflow_index")
                if any(key in saved and state.get(key) != saved[key] for key in links):
                    raise ValueError(
                        "Preserve source/workflow links in advanced JSON; create an independent analysis to detach"
                    )
                if action == "structured-calculate":
                    if saved.get("_example_loaded"):
                        state["_example_loaded"] = True
                    if has_illustrative_judgments(method.id, state):
                        self.notify(ILLUSTRATIVE_JUDGMENTS_NOTICE, severity="error")
                        return
                if method.id == "monte_carlo":
                    self.query_one("#results", Static).update("Running deterministic simulation…")
                    self.run_worker(self.compute_simulation(state, save=True), group="simulation", exclusive=True)
                    return
                issues = method.validate(state)
                if issues:
                    raise ValueError(" ".join(issues))
                state.pop("_example_loaded", None)
                state["change_mind"] = self.workbench.session.method_state.get("change_mind", "")
                self.workbench.session.method_state = state
                if planned_next(self.workbench.session) or "workflow_id" in state:
                    self.workbench.session.completed_at = timestamp()
                self.persist("Calculated " + method.name)
                if method.id == "matrix" and prior_matrix != (state.get("criteria"), state.get("alternatives")):
                    self.workbench.open_session(self.workbench.session)
                else:
                    self.refresh_results()
            except Exception as exc:
                self.notify(f"Could not calculate: {type(exc).__name__}. Review the input shapes.", severity="error")
        elif action.startswith("tree-"):
            self.tree_action(action.removeprefix("tree-"))
        elif action == "sensitivity":
            self.start_sensitivity()
        elif action == "guided":
            self.action_form()
        elif action == "finish-stage":
            session = self.workbench.session
            if has_illustrative_judgments(session.method_id, session.method_state):
                self.notify(ILLUSTRATIVE_JUDGMENTS_NOTICE, severity="error")
                return
            issues = METHODS[session.method_id].validate(session.method_state)
            if issues:
                self.notify(" ".join(issues), severity="error")
                return
            self.flush_journal()
            session.method_state.pop("_example_loaded", None)
            session.completed_at = timestamp()
            self.persist("Finished workflow step")
            self.notify("Analysis marked Finished")
        elif action == "plan":
            self.flush_journal()
            self.workbench.switch_screen(PlanningScreen(self.workbench.session))
        elif action == "journal-save":
            # Read the fields directly: their change messages travel through the
            # sections and can arrive after this button press.
            state = self.workbench.session.method_state
            for widget in self.query("Input, TextField"):
                key = (widget.id or "").removeprefix("journal-")
                if widget.id != key and widget.value != state.get(key, ""):
                    state[key] = widget.value
                    self.schedule_journal_save()
            self.flush_journal()
            issues = METHODS["journal"].validate(self.workbench.session.method_state)
            if issues:
                self.notify(" ".join(issues), severity="warning")
            else:
                self.workbench.session.completed_at = timestamp()
                self.persist("Saved decision record")
                self.notify("Decision journal saved")
        elif action == "use-issue-offer":
            suggestions = offers(
                "assumptions",
                self.workbench.store.sessions(self.workbench.session.project_id),
                self.workbench.session.id,
            )
            existing = {row.get("statement") for row in self.workbench.session.method_state.get("entries", [])}
            candidate = next((label for label in suggestions.get("statements", []) if label not in existing), None)
            if candidate:
                self.query_one("#entry", TextField).value = candidate
                self.query_one("#confidence", Input).focus()
                self.notify("Enter your own confidence and impact before adding")
        elif action == "add":
            self.add_entry()
        elif action == "new-entry":
            self.action_new_entry()
        elif action == "cancel-edit":
            self.reset_entry_editor()
            self.notify("Edit cancelled; the saved entry is unchanged")
        elif action == "edit-entry":
            self.edit_selected_entry()
        elif action == "expand-entries":
            self.toggle_all_entry_rows()
        elif action == "delete-entry":
            index = self.selected_entry_index()
            if index is not None:
                row = self.workbench.session.method_state["entries"][index]

                def finish(value: str | None) -> None:
                    if value == "DELETE":
                        self.workbench.session.method_state["entries"].pop(index)
                        self.expanded_entries = {i - (i > index) for i in self.expanded_entries if i != index}
                        self.reset_entry_editor()
                        self.persist("Deleted entry")
                        self.refresh_results()

                self.workbench.push_screen(AnalysisDialog(row["statement"], delete=True), finish)
        elif action == "export":
            self.action_export()
        elif action == "export-browse":
            self.browse_export()
        elif action == "challenge":
            self.action_challenge()
        elif action == "explain":
            self.action_explain()
        elif action in {"stop-ai", "pane-stop-ai"}:
            self.action_stop_ai()
        elif action == "next-draft-row":
            if self.pending_ai_rows:
                self.query_one("#entry", TextField).value = self.pending_ai_rows[0]
                self.query_one("#confidence", Input).value = ""
                self.query_one("#impact", Input).value = ""
                self.accepted_draft = True
            else:
                self.notify("No accepted row drafts waiting")
        elif action in {"help-entry", "help-action", "help-change-mind", "help-rows"}:
            target = action.removeprefix("help-")
            if target == "rows":
                self.field_help_request(
                    "assumptions" if self.workbench.session.method_id == "assumptions" else "failure modes",
                    "entries",
                    rows=True,
                )
            else:
                self.field_help_request(
                    {
                        "entry": "a testable assumption or possible failure",
                        "action": "a validation test or preventive action",
                        "change-mind": "what would change your mind",
                    }[target],
                    target,
                )
        elif action == "help-accept":
            self.field_help_accept()
        elif action == "help-dismiss":
            self.field_help_dismiss()
        elif action == "help-stop":
            self.field_help_stop()
        elif action == "suggest":
            self.request_ai("suggest")
        elif action == "accept":
            suggestion = self.query_one("#suggestion", TextField)
            if suggestion.value.strip():
                self.query_one("#entry", TextField).value = suggestion.value.strip()
                if self.add_entry(source="AI_ACCEPTED"):
                    suggestion.value = ""
                    self.query_one("#ai-response", Static).update("Accepted as user-approved assumption.")
        elif action == "dismiss":
            self.query_one("#suggestion", TextField).value = ""
            self.query_one("#ai-response", Static).update("Suggestion dismissed; no data changed.")

    def start_sensitivity(self) -> None:
        try:
            selectors = self.query("#sensitivity-first")
            pair = (
                (
                    self.query_one("#sensitivity-first", Select).value,
                    self.query_one("#sensitivity-second", Select).value,
                )
                if selectors
                else None
            )
            analysis = sensitivity_from_matrix(self.workbench.session, pair)
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return
        self.workbench.store.save(analysis, "Created sensitivity analysis from " + self.workbench.session.id)
        self.workbench.open_session(analysis, guided=True)
        self.notify("Copied matrix judgments; change the varied criterion and range to explore tradeoffs")

    async def compute_simulation(self, state: dict, *, save: bool) -> None:
        session = self.workbench.session
        try:
            result = await asyncio.to_thread(METHODS["monte_carlo"].calculate, state)
        except (ValueError, KeyError, TypeError) as exc:
            if self.is_mounted:
                self.query_one("#results", Static).update("Simulation needs review: " + str(exc))
            return
        if not self.is_mounted or self.workbench.session is not session:
            return
        if save:
            state.pop("_example_loaded", None)
            state["change_mind"] = session.method_state.get("change_mind", "")
            session.method_state = state
            self.persist("Calculated Monte Carlo Simulation")
        self.query_one("#results", Static).update(
            "Calculated locally · user-supplied inputs\n" + json.dumps(result, indent=2, ensure_ascii=False)
        )

    def entry_editor_ids(self) -> list[str]:
        return ["entry", *(entry_input_id(key) for key, _, _ in ENTRY_TEXT_FIELDS[self.workbench.session.method_id])]

    def set_entry_mode(self, index: int | None) -> None:
        """Make it obvious whether Save adds a new row or replaces the selected one."""
        self.editing_entry_index = index
        method_id = self.workbench.session.method_id
        if method_id not in ENTRY_NOUN or not self.query("#entry-mode"):
            return
        noun = ENTRY_NOUN[method_id]
        self.query_one("#entry-mode", Label).update(
            f"New {noun}" if index is None else f"Editing {noun}: changes replace the selected row"
        )
        self.query_one("#add", Button).label = f"Add {noun}" if index is None else f"Save changes to {noun}"
        self.query_one("#cancel-edit", Button).disabled = index is None

    def reset_entry_editor(self) -> None:
        for ident in (*self.entry_editor_ids(), "confidence", "impact"):
            self.query_one(f"#{ident}").value = ""
        if self.query("#entry-status"):
            self.query_one("#entry-status", Select).value = "Untested"
        self.accepted_draft = False
        self.set_entry_mode(None)

    def action_new_entry(self) -> None:
        if self.workbench.session.method_id not in ENTRY_NOUN:
            return
        self.reset_entry_editor()
        self.query_one("#entry", TextField).focus()

    def edit_selected_entry(self) -> None:
        index = self.selected_entry_index()
        if index is None:
            self.notify("Select a row to edit", severity="warning")
            return
        row = self.workbench.session.method_state["entries"][index]
        method_id = self.workbench.session.method_id
        self.query_one("#entry", TextField).value = row["statement"]
        for key, _, _ in ENTRY_TEXT_FIELDS[method_id]:
            self.query_one(f"#{entry_input_id(key)}", TextField).value = str(row.get(key) or "")
        self.query_one("#confidence", Input).value = str(
            row.get("confidence" if method_id == "assumptions" else "likelihood", "")
        )
        self.query_one("#impact", Input).value = str(row.get("impact", ""))
        if self.query("#entry-status"):
            self.query_one("#entry-status", Select).value = row.get("status") or "Untested"
        self.accepted_draft = False
        self.set_entry_mode(index)
        self.query_one("#entry", TextField).focus()

    def add_entry(self, source: str = "USER") -> bool:
        statement = self.query_one("#entry", TextField).value.strip()
        if not statement:
            self.notify("Enter a statement", severity="error")
            return False
        try:
            raw_confidence = self.query_one("#confidence", Input).value.strip()
            raw_impact = self.query_one("#impact", Input).value.strip()
            if not raw_confidence or not raw_impact:
                raise ValueError("Enter your own likelihood/confidence and impact; no defaults are assumed")
            confidence = int(raw_confidence)
            impact = int(raw_impact)
            if not 0 <= confidence <= 100 or not 1 <= impact <= 10:
                raise ValueError("Confidence must be 0–100; impact 1–10")
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return False
        if self.accepted_draft and source == "USER":
            source = "AI_ACCEPTED"
        method_id = self.workbench.session.method_id
        entries = self.workbench.session.method_state.setdefault("entries", [])
        editing = self.editing_entry_index
        # Editing keeps keys this editor does not show (e.g. provenance) instead of discarding them.
        row = dict(entries[editing]) if editing is not None else {}
        row.update(
            {
                "statement": statement,
                "confidence": confidence,
                "likelihood": confidence,
                "impact": impact,
                "source": source if editing is None else row.get("source", "USER"),
            }
        )
        for key, _, _ in ENTRY_TEXT_FIELDS[method_id]:
            row[key] = self.query_one(f"#{entry_input_id(key)}", TextField).value.strip()
        if self.query("#entry-status"):
            row["status"] = str(self.query_one("#entry-status", Select).value)
        if editing is None:
            entries.append(row)
        else:
            entries[editing] = row
        if self.accepted_draft and self.pending_ai_rows:
            self.pending_ai_rows.pop(0)
            if self.pending_ai_rows:
                self.workbench.session.method_state["_text_row_drafts"] = list(self.pending_ai_rows)
            else:
                self.workbench.session.method_state.pop("_text_row_drafts", None)
        self.persist("Saved " + source + " entry")
        self.reset_entry_editor()
        if self.pending_ai_rows:
            self.query_one("#entry", TextField).value = self.pending_ai_rows[0]
            self.accepted_draft = True
        self.refresh_results()
        self.notify(("Updated " if editing is not None else "Added ") + ENTRY_NOUN[method_id])
        return True

    def compare(self, action: str) -> None:
        session = self.workbench.session
        project = Project.from_dict(session.method_state["ranking"])
        pair = next_pair(project)
        if action == "undo":
            try:
                undo(project)
            except ValueError as exc:
                self.notify(str(exc))
                return
        elif pair is None:
            return
        elif action == "skip":
            skip(project, pair)
        else:
            decide(
                project,
                pair,
                {"left": Outcome.A_WINS, "right": Outcome.B_WINS, "tie": Outcome.TIE}[action],
            )
        session.method_state["ranking"] = project.to_dict()
        if not project.remaining:
            session.completed_at = timestamp()
        else:
            session.completed_at = None
        self.persist("Pairwise: " + action)
        self.refresh_results()

    def action_save(self) -> None:
        self.flush_journal()
        self.persist("Manual save")
        self.notify("Saved")

    def action_export(self) -> None:
        self.flush_journal()
        if documents := getattr(self.app, "documents", None):
            documents.report(self.workbench.session)
            return
        path = self.query_one("#export-path", Input).value.strip()
        if not path:
            self.notify("Enter an export path (.md or .json)", severity="warning")
            self.query_one("#export-path", Input).focus()
            return
        try:
            export(self.workbench.session, user_path(path), store=self.workbench.store)
            self.notify(f"Exported {path}")
        except (OSError, ValueError) as exc:
            self.notify(str(exc), severity="error")

    def browse_export(self) -> None:
        if getattr(self.app, "documents", None):
            self.action_export()
            return

        def chosen(path: Path | None) -> None:
            if path is not None:
                self.workbench.last_export_dir = path.parent
                self.query_one("#export-path", Input).value = str(path)
                self.action_export()

        picker = ExportPicker(suggested_filename(self.workbench.session.title), self.workbench.last_export_dir)
        self.workbench.push_screen(picker, chosen)

    def action_left(self) -> None:
        if self.workbench.session.method_id == "issue_tree":
            self.tree_action("child")
        elif self.workbench.session.method_id == "pairwise" and "ranking" in self.workbench.session.method_state:
            self.compare("left")

    def action_right(self) -> None:
        if self.workbench.session.method_id == "issue_tree":
            self.tree_action("delete")
        elif self.workbench.session.method_id == "pairwise" and "ranking" in self.workbench.session.method_state:
            self.compare("right")

    def action_tie(self) -> None:
        if self.workbench.session.method_id == "pairwise" and "ranking" in self.workbench.session.method_state:
            self.compare("tie")

    def action_skip(self) -> None:
        if self.workbench.session.method_id == "issue_tree":
            self.tree_action("sibling")
        elif self.workbench.session.method_id == "pairwise" and "ranking" in self.workbench.session.method_state:
            self.compare("skip")

    def action_tree_toggle(self) -> None:
        if (
            self.workbench.session.method_id == "issue_tree"
            and self.query_one("#tree", DataTable).has_focus
            and self.selected_tree_node()
        ):
            self.tree_action("toggle")
        else:
            self.focus_next()

    def action_undo(self) -> None:
        if self.workbench.session.method_id == "pairwise" and "ranking" in self.workbench.session.method_state:
            self.compare("undo")

    def action_challenge(self) -> None:
        self.request_ai("challenge")

    def action_explain(self) -> None:
        self.flush_journal()
        self.workbench.push_screen(ExplainDialog(self.workbench.session))

    def request_ai(self, mode: str) -> None:
        if selected_provider(self.workbench.store) == "off":
            self.notify("AI is off; choose a provider in Settings", severity="warning")
            return
        if self.query_one(AIStatus).running:
            self.notify("AI is still working on the last request. Choose Stop AI to cancel.", severity="warning")
            return
        self.ai_partial = ""
        self.query_one("#ai-response", Static).update("")
        self.ai_busy(True)
        reveal_touch_ai(self)
        self.query_one(AIStatus).start("AI", "connecting to provider")
        self.run_worker(self.ask_ai(mode), exclusive=True, group="ai")

    def ai_busy(self, busy: bool) -> None:
        """Disable request buttons while a request runs; Stop is only useful then."""
        for button in self.query("#challenge, #suggest").results(Button):
            button.disabled = busy
        for button in self.query("#stop-ai, #pane-stop-ai").results(Button):
            button.disabled = not busy

    def action_stop_ai(self) -> None:
        if self.workbench.session.method_id in {"assumptions", "premortem"}:
            self.field_help_stop()
        if not any(w.group == "ai" and w.is_running for w in self.workers):
            return
        self.workers.cancel_group(self, "ai")
        self.ai_busy(False)
        self.query_one(AIStatus).finish("■ AI request stopped")
        partial = visible_text(getattr(self, "ai_partial", "")).strip()
        self.query_one("#ai-response", Static).update(
            "Your analysis is preserved."
            + (f"\nPartial answer (not saved or accepted):\n{text_only(partial)}" if partial else "")
        )

    async def ask_ai(self, mode: str) -> None:
        try:
            await self._ask_ai(mode)
        finally:
            self.ai_busy(False)

    async def _ask_ai(self, mode: str) -> None:
        store = self.workbench.store
        response = self.query_one("#ai-response", Static)
        status = self.query_one(AIStatus)
        question = (
            "Suggest ONE testable missing assumption. Return ONLY a JSON object "
            'with a string field named "statement". No invented evidence.'
            if mode == "suggest"
            else "Challenge this analysis: identify weak assumptions, missing alternatives "
            "and disconfirming tests. Do not choose for me."
        )
        try:
            provider, config = await connect(store)
            # Local endpoints keep data on this machine; anything else needs explicit consent.
            await require_ai_setup(store, provider, config)
            label = describe(config)
            self.notify(f"Asking {label}…", timeout=3)
            disclosure = f"{sharing_destination(config)} · Sharing: method, problem, objective, assumptions, method state (not notes or history)."
            response.update(disclosure)
            status.set_phase("checking model", label)
            status.set_phase(await provider.preparing_note() or "waiting for first response")
            async for chunk in provider.stream(AIRequest(question, context_for(self.workbench.session))):
                self.ai_partial += chunk
                words = len(visible_text(self.ai_partial).split())
                status.set_phase(f"receiving answer · {words} words")
                if mode != "suggest":
                    response.update(
                        disclosure
                        + "\nAI suggestion (streaming · not saved):\n"
                        + text_only(visible_text(self.ai_partial))
                    )
        except AISetupRequired as exc:
            status.finish("AI request not sent")
            prompt_ai_setup(self.app, exc)
            return
        except Exception as exc:
            status.finish("✗ AI request failed")
            if prompt_missing_key(self.app, exc):
                response.update("API key needed or rejected. Your analysis is preserved.")
            else:
                response.update(f"AI unavailable: {public_error(exc)}. Your analysis is preserved.")
            return
        answer = visible_text(self.ai_partial).strip()
        if mode == "suggest":
            try:
                statement = parse_json_object(answer)["statement"]
                if not isinstance(statement, str):
                    raise ValueError("Empty suggestion")
                statement = text_only(statement)
                if not statement:
                    raise ValueError("Empty suggestion")
            except (ValueError, KeyError, TypeError):
                status.finish("✗ AI reply was not usable")
                response.update("AI returned an invalid suggestion. No data changed.")
                return
            self.query_one("#suggestion", TextField).value = statement
            status.finish(f"✓ Suggestion received from {label}")
            response.update(
                disclosure + "\nAI-suggested only · edit, accept or dismiss below. Not yet part of analysis."
            )
        elif not answer:
            status.finish(f"✗ {label} returned an empty answer")
            response.update("Your analysis is preserved.")
        else:
            status.finish(f"✓ Answer received from {label}")
            response.update(disclosure + "\nAI suggestion (not saved or accepted):\n" + text_only(answer))

    def action_form(self) -> None:
        if not hasattr(METHODS[self.workbench.session.method_id], "example"):
            self.notify("This method has its own editor", severity="warning")
            return
        self.flush_journal()
        self.workbench.open_session(self.workbench.session, guided=True)

    def action_back(self) -> None:
        self.flush_journal()
        self.workbench.show_project()


class Settings(Base):
    DEFAULT_CSS = """
    Settings #settings-actions { height: auto; margin: 0 2; padding: 0 2; }
    Settings #connection, Settings #key-box, Settings #url-box, Settings #effort-box,
    Settings #sharing-box { height: auto; }
    """
    BINDINGS = [
        ("escape", "back", "Back"),
        ("ctrl+s", "save", "Save"),
        ("ctrl+r", "refresh_models", "Refresh models"),
        ("ctrl+t", "test", "Test connection"),
        ("ctrl+l", "sign_in", "Sign in"),
    ]

    def __init__(self, *, return_to_previous: bool = False) -> None:
        super().__init__()
        self.return_to_previous = return_to_previous

    @property
    def supports_subscription_cli(self) -> bool:
        return getattr(self.app, "supports_subscription_cli", True)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "sign_in" and not self.supports_subscription_cli:
            return False  # Omit it from the active bindings (including Android's native Actions menu).
        return super().check_action(action, parameters)

    def compose(self) -> ComposeResult:
        store = self.workbench.store
        yield from self.chrome()
        with VerticalScroll(classes="page"):
            yield Label("AI settings", classes="hero")
            yield Label("Provider", classes="heading")
            providers = [("Auto — local Ollama when running", "auto")] + [
                (p.label, p.id)
                for p in PRESETS.values()
                if self.supports_subscription_cli or not p.kind.endswith("_cli")
            ]
            choice = selected_provider(store)
            if not any(key == choice for _, key in providers):
                choice = "off"
            yield Select(
                providers,
                value=choice,
                id="provider",
                allow_blank=False,
            )
            with Vertical(id="connection"):
                with Vertical(id="key-box"):
                    yield Label("API key", id="key-heading", classes="heading")
                    yield Static("", id="key-status", classes="muted")
                    yield Input(password=True, placeholder="Paste an API key", id="api-key")
                    remember = Checkbox("Remember in OS keyring", value=True, id="remember")
                    remember.tooltip = "Unchecked: the key is available only until ThinkTUI exits."
                    yield remember
                    with Horizontal(classes="actions"):
                        yield Button("Save API key", id="save-key", variant="primary", disabled=True)
                        yield Button("Forget key", id="forget")
                yield Static("", id="subscription-note", classes="muted")
                yield Button(command_label(self, "Sign in", "Ctrl+L"), id="signin", variant="success")
                yield Label("Model", classes="heading")
                yield Button(command_label(self, "Refresh models", "Ctrl+R"), id="refresh", variant="primary")
                yield Static("", id="models-status", classes="muted")
                yield Select([], prompt="Choose a model", id="models", disabled=True)
                yield Input(placeholder="Or type a model ID (blank = default)", id="model")
                yield Button(command_label(self, "Test connection", "Ctrl+T"), id="test")
                yield Static("", id="test-result")
                with Vertical(id="url-box"):
                    yield Label("Base URL", classes="heading")
                    yield Input(placeholder="https://…/v1", id="base-url")
                with Vertical(id="effort-box"):
                    yield Label("Thinking effort", classes="heading")
                    yield Select(
                        [("Provider default", ""), ("Low", "low"), ("Medium", "medium"), ("High", "high")],
                        id="effort",
                        allow_blank=False,
                    )
                    yield Static("", id="effort-note", classes="muted")
                yield Static(
                    "This service does not expose a supported thinking-effort control; it uses its default.",
                    id="effort-unavailable",
                    classes="muted",
                )
            yield Static("", id="provider-note", classes="muted")
            with Vertical(id="sharing-box"):
                yield Label("Allow sharing analysis content with this provider?", classes="heading")
                yield Static("Only when you ask for AI help. Local providers do not need permission.", classes="muted")
                yield Select(
                    [("No", "no"), ("Yes", "yes")],
                    value=store.setting(f"ai.{self.fields_for(choice)}.consent", "no"),
                    id="consent",
                    allow_blank=False,
                )
            if not self.supports_subscription_cli:
                yield Static("Subscription CLI sign-ins are unavailable in this APK.", classes="muted")
            if not self.workbench.mobile_layout:
                yield Label("Appearance", classes="heading")
                yield Select(THEME_CHOICES, value=self.app.theme, id="theme", allow_blank=False)
        with Horizontal(id="settings-actions"):
            yield Button(command_label(self, "Save settings", "Ctrl+S"), id="save", variant="primary")
            yield Button(command_label(self, "Back", "Esc"), id="settings-back")

    def on_mount(self) -> None:
        self.original_theme = self.app.theme
        self.theme_saved = False
        self.drafts: dict[str, tuple[str, str, str]] = {}
        self.key_drafts: dict[str, tuple[str, bool]] = {}
        self.shown: str | None = None
        self.show_provider(self.choice)
        self.query_one("#provider", Select).focus()

    @property
    def choice(self) -> str:
        return str(self.query_one("#provider", Select).value)

    def fields_for(self, choice: str) -> str:
        return "ollama" if choice == "auto" else choice

    def stash(self) -> None:
        if self.shown and self.shown != "off":
            self.drafts[self.shown] = (
                self.query_one("#base-url", Input).value.strip(),
                self.query_one("#model", Input).value.strip(),
                str(self.query_one("#effort", Select).value),
            )
            if self.query_one("#key-box").display:
                self.key_drafts[self.shown] = (self.typed_key() or "", self.query_one("#remember", Checkbox).value)

    def current_config(self) -> ProviderConfig:
        preset_id = self.fields_for(self.choice)
        base = self.query_one("#base-url", Input).value.strip() or PRESETS[preset_id].base_url
        return ProviderConfig(
            preset_id,
            base.rstrip("/"),
            self.query_one("#model", Input).value.strip() or PRESETS[preset_id].default_model,
            str(self.query_one("#effort", Select).value) if preset_id in EFFORT_PROVIDERS else "",
        )

    def show_provider(self, choice: str) -> None:
        self.stash()
        preset_id = self.fields_for(choice)
        preset = PRESETS[preset_id]
        self.shown = preset_id
        subscription = preset.kind.endswith("_cli")
        note = AUTO_NOTE if choice == "auto" else preset.note
        self.query_one("#provider-note", Static).update("" if subscription else note)
        subscription_note = self.query_one("#subscription-note", Static)
        subscription_note.display = subscription
        subscription_note.update(note if subscription else "")
        self.query_one("#connection").display = preset.kind != "off"
        self.query_one("#sharing-box").display = preset.kind != "off"
        self.query_one("#url-box").display = not subscription
        signin = self.query_one("#signin", Button)
        signin.display = subscription
        signin.label = command_label(
            self,
            {
                "codex_cli": "Sign in with ChatGPT",
                "claude_cli": "Sign in to Claude",
                "cursor_cli": "Sign in to Cursor",
            }.get(preset.kind, "Sign in"),
            "Ctrl+L",
        )
        has_key = preset.kind in {"openai", "anthropic"}
        self.query_one("#key-box").display = has_key
        self.query_one("#key-heading", Label).update("API key" + (" (optional)" if not preset.key_required else ""))
        config = config_for(self.workbench.store, preset_id)
        base, model, effort = self.drafts.get(preset_id, (config.base_url, config.model, config.effort))
        key, remember = self.key_drafts.get(preset_id, ("", True))
        with self.prevent(Input.Changed):
            self.query_one("#api-key", Input).value = key
            self.query_one("#base-url", Input).value = base
            self.query_one("#model", Input).value = model
        self.query_one("#remember", Checkbox).value = remember
        self.query_one("#save-key", Button).disabled = not key
        self.reset_connection_results()
        self.query_one("#key-status", Static).update(key_status(preset_id))
        store = self.workbench.store
        consented_url = store.setting(f"ai.{preset_id}.consent_url", preset.base_url)
        self.query_one("#consent", Select).value = (
            store.setting(f"ai.{preset_id}.consent", "no")
            if (base or preset.base_url).rstrip("/") == consented_url.rstrip("/")
            else "no"
        )
        if preset.kind == "off":
            return
        self.update_effort(preset_id, model or preset.default_model, effort)
        hints = {
            "ollama": "Requires a model supporting string think levels (low/medium/high).",
            "openrouter": "Uses OpenRouter reasoning.effort; select a reasoning-capable model (Auto may route to one that ignores it).",
            "groq": "Groq GPT-OSS 20B/120B supports low/medium/high reasoning_effort; other models default-only.",
            "lmstudio": "Opt in only if your local server/model accepts OpenAI reasoning_effort.",
            "custom": "Opt in only if this endpoint/model accepts OpenAI reasoning_effort.",
            "anthropic": "Requires a model supporting adaptive thinking and output_config.effort.",
            "openai": "Requires a reasoning model (GPT-4.1/4o/3.5 use default-only).",
            "gemini": "Gemini 2.5 uses thinking_budget; Gemini 3 uses thinking_level.",
            "mistral": "Documented Mistral models support high effort (other levels are not offered).",
            "deepseek": "DeepSeek Flash/V4 Pro uses thinking enabled plus high reasoning_effort.",
            "xai": "Supported for grok-4.5/4.6/4.7 models; other Grok models use their defaults.",
            "together": "Only Together's openai/gpt-oss-120b has documented low/medium/high effort.",
        }
        self.query_one("#effort-note", Static).update(
            hints.get(preset_id, "Only models supporting effort levels accept this option.")
            + " If rejected, choose Provider default."
        )

    def clear_models(self, message: str) -> None:
        selector = self.query_one("#models", Select)
        selector.set_options([])
        selector.disabled = True
        self.query_one("#models-status", Static).update(message)

    def connection_inputs(self) -> tuple[str, str, str | None]:
        config = self.current_config()
        return config.preset_id, config.base_url, self.typed_key()

    def reset_connection_results(self) -> None:
        self.last_connection_inputs = self.connection_inputs()
        for group in ("models", "test"):
            self.workers.cancel_group(self, group)
        preset_id, base_url, _ = self.last_connection_inputs
        self.clear_models(
            "Set the Base URL below, then refresh models."
            if preset_id == "custom" and not base_url
            else "Refresh models, or enter a model ID below."
        )
        self.query_one("#test-result", Static).update("")

    def update_effort(self, preset_id: str, model: str, chosen: str) -> None:
        levels = effort_levels(preset_id, model)
        self.query_one("#effort-box").display = preset_id in EFFORT_PROVIDERS
        self.query_one("#effort-unavailable").display = preset_id not in EFFORT_PROVIDERS or len(levels) == 1
        if len(levels) == 1 and preset_id in EFFORT_PROVIDERS:
            self.query_one("#effort-unavailable", Static).update(
                "This model has no verified low/medium/high control here; use Provider default."
            )
        else:
            self.query_one("#effort-unavailable", Static).update(
                "This service has no documented compatible effort control; it uses Provider default."
            )
        names = {"": "Provider default", "low": "Low", "medium": "Medium", "high": "High"}
        selector = self.query_one("#effort", Select)
        selector.set_options([(names[level], level) for level in levels])
        selector.value = chosen if chosen in levels else ""
        selector.disabled = len(levels) == 1

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "model" and self.shown and self.shown != "off":
            model = event.value.strip()
            self.update_effort(
                self.shown, model or PRESETS[self.shown].default_model, str(self.query_one("#effort", Select).value)
            )
            selector = self.query_one("#models", Select)
            if selector.value != model:
                selector.clear()
        elif event.input.id == "api-key":
            self.query_one("#save-key", Button).disabled = not self.typed_key()
        elif event.input.id == "base-url" and self.shown:
            consented_url = self.workbench.store.setting(f"ai.{self.shown}.consent_url", PRESETS[self.shown].base_url)
            if self.current_config().base_url != consented_url.rstrip("/"):
                self.query_one("#consent", Select).value = "no"
        if event.input.id in {"api-key", "base-url"}:
            self.sync_connection_inputs()

    def sync_connection_inputs(self) -> None:
        if self.connection_inputs() != self.last_connection_inputs:
            self.reset_connection_results()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "api-key":
            self.action_save_key()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "theme" and event.value != Select.BLANK:
            self.app.theme = str(event.value)
        elif event.select.id == "provider" and self.shown is not None and self.fields_for(self.choice) != self.shown:
            self.show_provider(self.choice)
        elif event.select.id == "provider" and self.shown is not None:
            self.query_one("#provider-note", Static).update(
                AUTO_NOTE if self.choice == "auto" else PRESETS[self.shown].note
            )
        elif event.select.id == "models" and event.value != Select.BLANK and event.value == event.select.value:
            self.query_one("#model", Input).value = str(event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = {
            "save": self.action_save,
            "settings-back": self.action_back,
            "save-key": self.action_save_key,
            "forget": self.action_forget_key,
            "refresh": self.action_refresh_models,
            "test": self.action_test,
            "signin": self.action_sign_in,
        }.get(event.button.id)
        if action is not None:
            action()

    def clear_key_input(self, preset_id: str) -> None:
        self.key_drafts.pop(preset_id, None)
        with self.prevent(Input.Changed):
            self.query_one("#api-key", Input).clear()
        self.last_connection_inputs = self.connection_inputs()
        self.query_one("#save-key", Button).disabled = True
        self.query_one("#key-status", Static).update(key_status(preset_id))

    def action_save_key(self) -> None:
        key = self.typed_key()
        if not key or not self.query_one("#key-box").display:
            return
        preset_id = self.fields_for(self.choice)
        try:
            source = credentials.set_key(preset_id, key, self.query_one("#remember", Checkbox).value)
        except RuntimeError as exc:
            self.notify(str(exc), severity="warning")
        else:
            self.notify(
                "API key saved to OS keyring." if source == "keyring" else "API key kept for this session only."
            )
        self.clear_key_input(preset_id)

    def action_forget_key(self) -> None:
        preset_id = self.fields_for(self.choice)
        try:
            credentials.forget_key(preset_id)
        except RuntimeError as exc:
            self.notify(str(exc), severity="error")
        else:
            self.notify("Key removed (environment variables are unaffected).")
        self.clear_key_input(preset_id)
        self.reset_connection_results()

    def action_sign_in(self) -> None:
        """Hand the terminal to the vendor's own login command (browser OAuth), then re-check status."""
        if not self.supports_subscription_cli or self.choice == "off":
            return
        try:
            provider = create(self.current_config())
        except RuntimeError as exc:
            self.query_one("#test-result", Static).update(f"✗ {exc}")
            return
        if not isinstance(provider, SubscriptionCLI):
            return
        try:
            command = provider.login_command()
        except RuntimeError as exc:
            self.query_one("#test-result", Static).update(f"✗ {exc}")
            return
        try:
            with self.app.suspend():
                try:
                    subprocess.run(command, env=provider.environment(), check=False)
                except KeyboardInterrupt:
                    pass
        except SuspendNotSupported:
            self.notify(f"Run `{shlex.join(command)}` in a terminal to sign in", severity="warning")
            return
        self.action_test()

    def typed_key(self) -> str | None:
        return self.query_one("#api-key", Input).value.strip() or None

    def action_refresh_models(self) -> None:
        if self.choice == "off":
            return
        self.sync_connection_inputs()
        self.clear_models("Looking for models…")
        config, key = self.current_config(), self.typed_key()
        self.run_worker(self.refresh_models(config, key), exclusive=True, group="models")

    def same_destination(self, config: ProviderConfig) -> bool:
        if not self.is_current:
            return False
        current = self.current_config()
        return (current.preset_id, current.base_url) == (config.preset_id, config.base_url)

    async def refresh_models(self, config: ProviderConfig, key: str | None) -> None:
        status = self.query_one("#models-status", Static)
        try:
            models = await create(config, key).models()
        except Exception as exc:
            if self.same_destination(config):
                status.update(f"Could not list models: {public_error(exc)}. You can also enter a model ID below.")
            return
        if not self.same_destination(config):
            return
        if not isinstance(models, list) or any(not isinstance(model, str) or not model.strip() for model in models):
            status.update("Could not list models: provider returned an unreadable response. Enter a model ID below.")
            return
        if not models:
            status.update("No models reported. Enter a model ID below or try refreshing again.")
            return
        models = list(dict.fromkeys(models))
        selector = self.query_one("#models", Select)
        selector.set_options([(m, m) for m in models])
        selector.disabled = False
        chosen = self.query_one("#model", Input).value.strip()
        with self.prevent(Select.Changed):
            if chosen in models:
                selector.value = chosen
        status.update(f"{len(models)} model(s) available. Choose one below, then Save settings.")

    def action_test(self) -> None:
        if self.choice == "off":
            return
        self.sync_connection_inputs()
        self.query_one("#test-result", Static).update("Testing…")
        config, key = self.current_config(), self.typed_key()
        self.run_worker(self.test_connection(config, key), exclusive=True, group="test")

    async def test_connection(self, config: ProviderConfig, key: str | None) -> None:
        result = self.query_one("#test-result", Static)
        try:
            message = await create(config, key).health_check()
            if not isinstance(message, str):
                raise ValueError("Invalid provider response")
        except Exception as exc:
            if self.same_destination(config):
                result.update(f"✗ {public_error(exc)}")
        else:
            if self.same_destination(config):
                result.update(f"✓ {config.preset.label} · {message}")

    def action_save(self) -> None:
        self.stash()
        store = self.workbench.store
        try:
            changes = {}
            for preset_id, (base, model, effort) in self.drafts.items():
                preset = PRESETS[preset_id]
                changes[f"ai.{preset_id}.base_url"] = "" if base == preset.base_url else base
                changes[f"ai.{preset_id}.model"] = "" if model == preset.default_model else model
                changes[f"ai.{preset_id}.effort"] = effort
                if preset_id == "ollama":  # explicit values replace pre-1.1 settings
                    changes.update({"ollama_host": "", "ollama_model": ""})
                elif preset_id == "openai":
                    changes["openai_model"] = ""
            changes["ai_provider"] = self.choice
            if not self.workbench.mobile_layout:
                changes["theme"] = str(self.query_one("#theme", Select).value)
            changes[f"ai.{self.fields_for(self.choice)}.consent"] = str(self.query_one("#consent", Select).value)
            changes[f"ai.{self.fields_for(self.choice)}.consent_url"] = self.current_config().base_url
            store.set_settings(changes)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        except sqlite3.Error:
            self.notify("Settings were not saved; database is read-only or busy.", severity="error")
            return
        locations = []
        for preset_id, (key, remember) in self.key_drafts.items():
            if key:
                try:
                    locations.append(credentials.set_key(preset_id, key, remember))
                except RuntimeError as exc:
                    self.notify(f"{PRESETS[preset_id].label}: {exc}", severity="warning")
        self.clear_key_input(self.fields_for(self.choice))
        self.theme_saved = True
        message = "Settings saved."
        if "keyring" in locations:
            message += f" {locations.count('keyring')} key(s) saved to OS keyring."
        if "session" in locations:
            message += f" {locations.count('session')} key(s) kept for this session only."
        self.notify(message)
        self.action_back()

    def on_unmount(self) -> None:
        self.key_drafts.clear()
        self.last_connection_inputs = ("", "", None)
        if not self.workbench.mobile_layout and not self.theme_saved:
            self.app.theme = self.original_theme

    def action_back(self) -> None:
        if self.return_to_previous:
            self.app.pop_screen()
        else:
            self.workbench.home()
