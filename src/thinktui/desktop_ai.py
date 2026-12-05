"""Streaming desktop co-planner and native provider configuration."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import subprocess
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from time import monotonic

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QWidget,
)

from . import ai, credentials
from .ai_setup import AISetupRequired, require_ai_setup
from .coach import HISTORY_TURNS, split_proposals, tutor_prompt
from .desktop_widgets import button, column, combo, entry, label, row, scroll
from .explain import grounded, tutor_question
from .field_ai import text_only
from .themes import THEME_CHOICES


class AsyncJob(QObject):
    """One cancellable async operation, with all callbacks on the Qt thread."""

    def __init__(self, parent):
        super().__init__(parent)
        self.active = None
        self.poller = QTimer(self, interval=35)
        self.poller.timeout.connect(self.poll)

    def start(self, operation, handle):
        if self.active:
            return False
        events = SimpleQueue()
        lock = Lock()
        control = {"cancelled": False, "task": None}
        self.active = events, handle, lock, control

        async def run():
            with lock:
                if control["cancelled"]:
                    return
                control["task"] = asyncio.get_running_loop(), asyncio.current_task()
            try:
                events.put(("done", await operation(lambda kind, data: events.put((kind, data)))))
            except asyncio.CancelledError:
                pass
            except AISetupRequired as exc:
                events.put(
                    ("error", f"{exc.provider}: {exc.kind.replace('_', ' ')} required. Open AI settings. Nothing sent.")
                )
            except Exception as exc:
                events.put(("error", ai.public_error(exc)))

        Thread(target=lambda: asyncio.run(run()), daemon=True).start()
        self.poller.start()
        return True

    def poll(self):
        for _ in range(80):
            if not self.active:
                return
            events, handle, _, _ = self.active
            try:
                kind, data = events.get_nowait()
            except Empty:
                return
            if kind in ("done", "error"):
                self.poller.stop()
                self.active = None
            handle(kind, data)

    def stop(self):
        if not self.active:
            return
        _, _, lock, control = self.active
        self.active = None
        self.poller.stop()
        with lock:
            control["cancelled"] = True
            if control["task"]:
                loop, task = control["task"]
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass  # Operation already exited; its queued reply is discarded.


class RequestSettings:
    """Freeze the minimal AI settings on the SQLite thread; never copy credentials."""

    def __init__(self, store):
        choice = ai.selected_provider(store)
        keys = ["ollama_host", "ollama_model", "openai_model"]
        if choice != "off":
            preset = "ollama" if choice == "auto" else choice
            keys += [f"ai.{preset}.{key}" for key in ("base_url", "model", "effort", "consent", "consent_url")]
        self.values = {"ai_provider": choice, **{key: store.setting(key) for key in keys}}
        for key in list(self.values):
            if key.endswith(".consent_url") and not self.values[key]:
                # Preserve the repository's absent-key default for legacy consent.
                self.values[key] = store.setting(key, ai.PRESETS[key.split(".")[1]].base_url)

    def setting(self, key, default=""):
        return self.values.get(key, default)


class Copilot(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.store = window.store
        self.job = AsyncJob(self)
        self.target = None
        self.active_mode = None
        self.proposals = []
        self.explanations = []
        self.history_project = None
        self.history_session = None
        self.partial = ""
        self.started = 0.0
        self.phase = ""
        layout = column(self, margin=14)
        layout.addWidget(label("✦  THINK BESIDE ME", "eyebrow"))
        provider = button("AI settings", window.settings)
        memory = button("Memory", self.memory)
        layout.addLayout(row(provider, memory, None))
        self.provider = label(ai.status_label(self.store))
        layout.addWidget(self.provider)
        self.modes = combo([("Co-plan", "coach"), ("Challenge", "challenge"), ("Explain results", "explain")])
        self.modes.currentIndexChanged.connect(self.scope)
        layout.addWidget(self.modes)
        self.disclosure = label("")
        layout.addWidget(self.disclosure)
        self.transcript = QPlainTextEdit(readOnly=True)
        self.transcript.setAccessibleName("AI conversation")
        self.transcript.setPlaceholderText("Try: What should I do next? How could this plan fail?")
        layout.addWidget(self.transcript, 1)
        self.suggestion = entry(hint="Review and edit before applying…", multiline=True)
        self.suggestion.hide()
        layout.addWidget(self.suggestion)
        self.accept_button = button("Apply draft", self.accept, primary=True)
        self.dismiss_button = button("Dismiss", self.clear_offer)
        layout.addLayout(row(self.accept_button, self.dismiss_button, None))
        self.prompt = entry(hint="Ask a question or paste a planning brief…", multiline=True)
        self.prompt.setAccessibleName("Message to co-planner")
        layout.addWidget(self.prompt)

        def suggest_question():
            if not self.prompt.toPlainText().strip():
                self.prompt.setPlainText("What is the smallest useful next step?")
            self.prompt.setFocus()

        self.ask_button = button("Ask  ↗", self.ask, primary=True)
        self.stop_button = button("Stop", self.stop)
        layout.addLayout(row(self.ask_button, self.stop_button, button("Prompt idea", suggest_question), None))
        self.status = label("Nothing is sent until you ask.")
        layout.addWidget(self.status)
        self.tick = QTimer(self, interval=500)
        self.tick.timeout.connect(self.update_status)
        self.scope()
        self.render_history()
        self.clear_offer()
        self.busy(False)

    def scope(self):
        mode = self.modes.currentData()
        self.disclosure.setText(
            {
                "coach": "Shares this project's question and analysis titles, active worksheet, approved memory and recent chat here. Not private notes or audit history.",
                "challenge": "Shares the current worksheet inputs. Advice only; no changes are made.",
                "explain": "Shares current inputs and any local results. Ask about missing inputs, too. Numbers are checked against that context.",
            }[mode]
        )

    def refresh_provider(self):
        self.provider.setText(ai.status_label(self.store))

    def history(self, project):
        return self.store.coach_messages_for_project(project, HISTORY_TURNS * 2)

    def clear_analysis_scope(self):
        if self.active_mode in {"draft", "challenge", "explain"}:
            self.stop()
        if self.target:
            self.clear_offer()

    def navigation(self, project, session_id=None):
        if self.history_project != project:
            self.stop()
            self.clear_offer()
            self.prompt.clear()
        elif self.history_session != session_id:
            self.clear_analysis_scope()
        else:
            return
        self.history_project, self.history_session = project, session_id
        self.explanations.clear()
        if self.active_mode != "coach":
            self.render_history()

    def render_history(self, extra=""):
        turns = [
            f"{'You' if r['role'] == 'user' else 'Co-planner'}\n{r['text']}" for r in self.history(self.history_project)
        ]
        self.render("\n\n".join([*turns, extra]).strip())

    def render(self, text):
        self.transcript.setPlainText(text)
        bar = self.transcript.verticalScrollBar()
        bar.setValue(bar.maximum())

    def busy(self, busy):
        self.ask_button.setEnabled(not busy)
        self.modes.setEnabled(not busy)
        self.stop_button.setEnabled(busy)
        if busy:
            self.started = monotonic()
            self.tick.start()
        else:
            self.active_mode = None
            self.tick.stop()

    def update_status(self):
        self.status.setText(f"{self.phase} · {int(monotonic() - self.started)}s")

    def stop(self):
        if self.job.active:
            self.job.stop()
            self.busy(False)
            self.status.setText("Stopped. Partial reply was not saved or applied.")

    def ask(self):
        question, mode = self.prompt.toPlainText().strip(), self.modes.currentData()
        if question.lower().startswith("/remember ") and mode == "coach":
            if self.window.run(lambda: self.store.add_coach_memory(question.partition(" ")[2])):
                self.prompt.clear()
                self.status.setText("Saved to approved memory.")
            return
        if not question and mode == "coach":
            self.prompt.setFocus()
            return
        self.request(mode, question)

    def draft(self, field, callback, *, rows=False):
        self.request("draft", field, target=callback, rows=rows)

    def request(self, mode, question="", *, target=None, rows=False):
        self.window.reveal_ai()
        if self.job.active:
            self.status.setText("Stop the current request before starting another.")
            return
        self.clear_offer()
        if mode != "draft":
            self.modes.setCurrentIndex(self.modes.findData(mode))
            self.scope()
        else:
            self.disclosure.setText(
                "Drafting from the planning question or worksheet inputs. Nothing is applied until you approve."
            )
        project = self.history_project
        context = self.window.ai_context(mode)
        if context is None:
            self.status.setText("Open an analysis first.")
            return
        if mode == "explain":
            editor = self.window.editor
            if editor.mode != "review":
                editor.switch("review")
                context = self.window.ai_context(mode)
                if editor.mode != "review":
                    context["results"] = None
                    self.disclosure.setText(
                        "Unvalidated edits are not shared. The tutor can help using the saved inputs."
                    )
            if editor.job.active:
                self.status.setText(
                    "Wait for the local check in Review, then Ask. You can ask about missing inputs even without results."
                )
                return
        if mode == "coach":
            context["memory"] = [r["text"] for r in self.store.coach_memory()]
            context["recent_conversation"] = [{"role": r["role"], "text": r["text"]} for r in self.history(project)]
            prompt = tutor_prompt(question)
        elif mode == "explain":
            question = question or (
                "What inputs are missing, and how should I fill them in?"
                if context.get("results") is None
                else "Explain how to read this result, its limitations and what to check next."
            )
            prompt = tutor_question(question, context["method_name"], self.explanations)
        elif mode == "challenge":
            question = question or "Identify weak assumptions, missing alternatives and disconfirming tests."
            prompt = "Challenge this analysis. No invented evidence, calculations or numeric judgments. " + question
        else:
            prompt = (
                f"Draft {'a few distinct lines' if rows else 'one short text'} for {question}. Return plain text only. "
                "Do not provide evidence, scores, weights, probabilities, dates or any other numeric judgments."
            )
        settings = RequestSettings(self.store)
        self.partial = ""
        self.phase = "Connecting"
        self.active_mode = mode
        self.busy(True)
        self.update_status()

        def filtered(text):
            text = ai.visible_text(text)
            if mode in {"draft", "challenge"}:
                return text_only(text)
            return split_proposals(grounded(text, context)[0])[0]

        async def work(emit):
            if ai.selected_provider(settings) == "auto" and not ai.is_local_url(
                ai.config_for(settings, "ollama").base_url
            ):
                raise AISetupRequired("explicit provider selection", "Remote Ollama")
            provider, config = await ai.connect(settings)
            await require_ai_setup(settings, provider, config)
            destination = f"{ai.sharing_destination(config)} · {ai.describe(config)}"
            emit("phase", destination + " · preparing")
            note = await provider.preparing_note()
            emit("phase", destination + " · " + (note or "waiting for response"))
            parts = []
            async for chunk in provider.stream(ai.AIRequest(prompt, context)):
                parts.append(chunk)
                emit("chunk", (destination, chunk))
            return destination, ai.visible_text("".join(parts)).strip()

        def handle(kind, data):
            if kind == "phase":
                self.phase = data
                self.update_status()
                return
            if kind == "chunk":
                destination, chunk = data
                self.partial += chunk
                self.phase = f"{destination} · Receiving · {len(self.partial.split())} words"
                # Never show a token until its delimiter arrives; a partial number could match an input.
                end = max(self.partial.rfind(c) for c in (" ", "\n", "\t"))
                body = filtered(self.partial[: max(0, end)])
                if mode == "coach":
                    self.render_history(f"You\n{question}\n\nCo-planner (streaming)\n{body}")
                else:
                    self.render(body)
                self.update_status()
                return
            self.busy(False)
            if kind == "error":
                self.status.setText(data + " · Your work is unchanged.")
                return
            destination, answer = data
            display = filtered(answer)
            if not display:
                self.status.setText("No usable reply. Nothing changed.")
                return
            if mode == "coach":
                safe, withheld = grounded(answer, context)
                _, self.proposals = split_proposals(safe)
                if withheld:
                    display += f"\n[{withheld} line(s) withheld: numbers not found in your work.]"
                try:
                    self.store.add_coach_exchange(question, display, project)
                except (KeyError, sqlite3.Error):
                    self.render_history(display)
                    self.status.setText("Answer received but could not save conversation.")
                    return
                self.render_history()
                if self.prompt.toPlainText().strip() == question:
                    self.prompt.clear()
                self.show_offer()
            else:
                if mode == "explain":
                    self.explanations.append((question, display))
                self.render(display)
                if target:
                    self.target = target
                    self.show_offer(display)
            self.status.setText(destination + " · Complete. Worksheet unchanged.")

        self.job.start(work, handle)

    def show_offer(self, draft=None):
        if draft is None and not self.proposals:
            return
        self.suggestion.setPlainText(draft if draft is not None else self.proposals[0])
        self.suggestion.show()
        self.accept_button.setText("Apply text draft" if self.target else "Remember this")
        self.accept_button.show()
        self.dismiss_button.show()

    def clear_offer(self):
        self.target = None
        self.proposals.clear()
        self.suggestion.clear()
        self.suggestion.hide()
        self.accept_button.hide()
        self.dismiss_button.hide()
        self.scope()

    def accept(self):
        value = text_only(self.suggestion.toPlainText())
        if not value:
            self.status.setText("Enter usable text without numeric judgments.")
            return
        action = (lambda: self.target(value)) if self.target else (lambda: self.store.add_coach_memory(value))
        if self.window.run(action):
            self.clear_offer()
            self.status.setText("Applied after your approval.")

    def memory(self):
        dialog = QDialog(self, windowTitle="Co-planner memory")
        layout = column(dialog, margin=18)
        layout.addWidget(label("Approved memory", "heading"))
        layout.addWidget(label("Saved locally across projects and shared when you Co-plan. Never add secrets."))
        listing = QListWidget()
        layout.addWidget(listing)

        def reload():
            facts[:] = self.store.coach_memory()
            listing.clear()
            listing.addItems([r["text"] for r in facts])

        def add():
            text, ok = QInputDialog.getText(dialog, "Remember a fact", "Fact")
            if ok and self.window.run(lambda: self.store.add_coach_memory(text)):
                reload()

        def delete():
            if listing.currentRow() >= 0 and self.window.run(
                lambda: self.store.delete_coach_memory(facts[listing.currentRow()]["id"])
            ):
                reload()

        def clear(messages=False):
            what = "all chat across all projects" if messages else "all approved memory"
            if self.window.confirm(f"Clear {what}?", "This cannot be undone."):
                self.stop()
                self.clear_offer()
                self.window.run(self.store.clear_coach_messages if messages else self.store.clear_coach_memory)
                reload()
                self.render_history()

        facts = []
        reload()
        layout.addLayout(row(button("Add", add), button("Delete selected", delete), button("Clear memory", clear)))
        layout.addLayout(row(button("Clear chat", lambda: clear(True)), None, button("Done", dialog.accept)))
        dialog.resize(515, 420)
        dialog.exec()


class SettingsDialog(QDialog):
    def __init__(self, window):
        super().__init__(window, windowTitle="ThinkTUI settings")
        self.window = window
        self.store = window.store
        self.job = AsyncJob(self)
        self.drafts = {}
        self.current = None
        outer = column(self, margin=16)
        panel = QWidget()
        layout = column(panel, spacing=8)
        outer.addWidget(scroll(panel))
        layout.addWidget(label("AI & appearance", "hero"))
        layout.addWidget(label("A provider is optional. Your planning tools and calculations are always local."))
        self.provider = combo(
            [("Auto · local Ollama only", "auto"), *((p.label, p.id) for p in ai.PRESETS.values())],
            ai.selected_provider(self.store),
        )
        layout.addWidget(self.provider)
        self.note = label("")
        layout.addWidget(self.note)
        self.base = entry(hint="Provider's HTTP(S) URL")
        self.model = entry(hint="Model ID (or provider default)")
        self.effort = combo([])
        self.consent = QCheckBox("Allow sharing with this provider at this destination")
        self.key = entry(hint="Paste API key (never saved in projects)")
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.remember = QCheckBox("Remember in OS keyring")
        self.remember.setChecked(True)
        self.keys = QWidget()
        key_layout = column(self.keys, spacing=5)
        self.key_status = label("")
        key_layout.addWidget(self.key_status)
        key_layout.addWidget(self.key)
        key_layout.addWidget(self.remember)
        key_layout.addLayout(row(button("Save API key", self.save_key), button("Forget key", self.forget), None))
        for title, widget in (("Base URL", self.base), ("Model", self.model), ("Thinking effort", self.effort)):
            caption = label(title, "field")
            caption.setBuddy(widget)
            layout.addWidget(caption)
            layout.addWidget(widget)
        layout.addWidget(self.consent)
        layout.addWidget(self.keys)
        self.models = combo([])
        self.models.currentIndexChanged.connect(self.pick_model)
        self.models.hide()
        self.login = button("Sign in with official CLI", self.sign_in)
        layout.addLayout(
            row(
                button("Refresh models", lambda: self.probe(True)),
                button("Test connection", lambda: self.probe(False)),
                self.login,
            )
        )
        layout.addWidget(self.models)
        self.status = label("")
        layout.addWidget(self.status)
        layout.addWidget(label("Appearance", "heading"))
        self.theme = combo(THEME_CHOICES, self.store.setting("theme", "thinktui"))
        self.theme.currentIndexChanged.connect(lambda: window.apply_theme(self.theme.currentData()))
        layout.addWidget(self.theme)
        layout.addStretch()
        outer.addLayout(row(None, button("Cancel", self.reject), button("Save settings", self.save, primary=True)))
        self.provider.currentIndexChanged.connect(self.load)
        self.model.textChanged.connect(self.update_effort)
        self.base.textEdited.connect(lambda: self.consent.setChecked(False))
        self.finished.connect(self.finish)
        self.resize(680, 690)
        self.load()

    def load(self):
        self.stash()
        self.job.stop()
        self.current = "ollama" if self.provider.currentData() == "auto" else self.provider.currentData()
        config = ai.config_for(self.store, self.current)
        base, model, effort, consent = self.drafts.get(
            self.current,
            (
                config.base_url,
                config.model,
                config.effort,
                ai.remote_consent(self.store, config) and not ai.is_local(config),
            ),
        )
        self.note.setText((ai.AUTO_NOTE + " " if self.provider.currentData() == "auto" else "") + config.preset.note)
        self.base.setText(base)
        self.model.setText(model)
        self.update_effort(preferred=effort)
        self.consent.setChecked(consent)
        api = config.preset.kind in ("openai", "anthropic")
        self.keys.setVisible(api)
        self.login.setVisible(config.preset.kind.endswith("_cli"))
        self.base.setEnabled(api or config.preset.kind == "ollama")
        self.model.setEnabled(config.preset.kind != "off")
        self.key.clear()
        self.key_status.setText(ai.key_status(self.current))
        self.status.clear()
        self.models.hide()

    def stash(self):
        if self.current:
            self.drafts[self.current] = (
                self.base.text().strip().rstrip("/"),
                self.model.text().strip(),
                self.effort.currentData() or "",
                self.consent.isChecked(),
            )

    def update_effort(self, *_args, preferred=None):
        if not self.current:
            return
        chosen = self.effort.currentData() if preferred is None else preferred
        self.effort.clear()
        for level in ai.effort_levels(self.current, self.model.text().strip()):
            self.effort.addItem(level.title() if level else "Provider default", level)
        self.effort.setCurrentIndex(max(0, self.effort.findData(chosen)))
        self.effort.setEnabled(self.effort.count() > 1)

    def pick_model(self):
        if self.models.currentData():
            self.model.setText(self.models.currentData())

    def save_key(self):
        key = self.key.text().strip()
        if not key:
            self.status.setText("Enter an API key first.")
            return
        try:
            location = credentials.set_key(self.current, key, self.remember.isChecked())
            self.key.clear()
            self.key_status.setText(ai.key_status(self.current))
            self.status.setText("Key saved to OS keyring." if location == "keyring" else "Key kept for this session.")
        except (RuntimeError, ValueError):
            self.status.setText("Could not save the API key.")

    def forget(self):
        if self.window.confirm("Forget saved key?", "An environment key can still be used if configured."):
            try:
                credentials.forget_key(self.current)
                self.key.clear()
                self.key_status.setText(ai.key_status(self.current))
            except RuntimeError:
                self.status.setText("Could not remove the OS keyring entry.")

    def config(self, *, probe=False):
        self.stash()
        base, model, effort, _ = self.drafts[self.current]
        self.store.validate_setting(f"ai.{self.current}.base_url", base)
        return ai.ProviderConfig(self.current, base, model, "" if probe else effort)

    def probe(self, list_models):
        try:
            config = self.config(probe=True)
        except ValueError:
            self.status.setText("Enter a valid HTTP(S) URL without embedded credentials.")
            return
        key = self.key.text().strip() or None
        self.job.stop()
        self.models.hide()
        self.status.setText("Checking provider… no project content is shared.")

        async def work(_emit):
            provider = ai.create(config, key)
            return await (provider.models() if list_models else provider.health_check())

        def handle(kind, data):
            try:
                matches = self.config(probe=True) == config
            except ValueError:
                matches = False
            if not matches or (self.key.text().strip() or None) != key:
                self.status.setText("Connection settings changed; check this configuration again.")
                return
            if kind == "error":
                self.status.setText(data)
            elif list_models:
                models = [m for m in data if isinstance(m, str)] if isinstance(data, list) else []
                self.models.blockSignals(True)
                self.models.clear()
                self.models.addItem("Choose a discovered model…", None)
                for model in models:
                    self.models.addItem(model, model)
                self.models.blockSignals(False)
                self.models.setVisible(bool(models))
                self.status.setText(
                    f"{len(models)} models available." if models else "No models reported. Enter a model ID manually."
                )
            else:
                self.status.setText("Connection check passed.")

        self.job.start(work, handle)

    def sign_in(self):
        provider = ai.create(self.config(probe=True))
        try:
            args = provider.login_command()
            terminal = next(
                (
                    path
                    for name in ("xdg-terminal-exec", "x-terminal-emulator", "xterm")
                    if (path := shutil.which(name))
                ),
                None,
            )
            if not terminal:
                self.status.setText("Install a terminal emulator, or run the vendor's official login from a terminal.")
                return
            env = provider.environment() | {
                k: os.environ[k]
                for k in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
                if k in os.environ
            }
            subprocess.Popen(
                [terminal, "-e", *args],
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.status.setText("Finish in the vendor terminal/browser, then Test connection here.")
        except (OSError, RuntimeError):
            self.status.setText("Could not open official CLI sign-in. Check its installation.")

    def save(self):
        self.stash()
        changes = {"ai_provider": self.provider.currentData(), "theme": self.theme.currentData()}
        for name, (base, model, effort, consent) in self.drafts.items():
            changes.update(
                {
                    f"ai.{name}.{field}": value
                    for field, value in (
                        ("base_url", base),
                        ("model", model),
                        ("effort", effort),
                        ("consent", "yes" if consent else "no"),
                        ("consent_url", base),
                    )
                }
            )
            if name == "ollama":
                changes.update(ollama_host="", ollama_model="")
            elif name == "openai":
                changes["openai_model"] = ""
        if self.window.run(lambda: self.store.set_settings(changes)):
            if self.key.text().strip():
                self.save_key()
                if self.key.text().strip():
                    return
            self.accept()

    def finish(self):
        self.job.stop()
        self.key.clear()
        self.window.apply_theme(self.store.setting("theme", "thinktui"))
        self.window.copilot.refresh_provider()
