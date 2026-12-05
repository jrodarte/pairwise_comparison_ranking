"""Exercise real Textual event dispatch with diagnostic sinks requested."""

import sqlite3
import sys
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from textual import constants, events
from textual.widgets import Input, Select

from thinktui import credentials
from thinktui.app import ThinkApp
from thinktui.storage import Store


@pytest.mark.asyncio
@pytest.mark.parametrize("sink", ["file", "devtools"])
async def test_typing_pasting_and_submitting_api_keys_never_logs_them(tmp_path, monkeypatch, sink):
    logfile = tmp_path / "textual.log"
    # Textual reads TEXTUAL_LOG at import time; pytest has already imported it.
    monkeypatch.setattr(constants, "LOG_FILE", str(logfile) if sink == "file" else None)
    monkeypatch.setattr(constants, "DEBUG", True)
    monkeypatch.setenv("TEXTUAL", "devtools,debug" if sink == "devtools" else "")
    if sink == "devtools":
        # Replace only the optional external sink, not Textual's Logger or event dispatch.
        devtools = Mock(is_connected=True, verbose=True, connect=AsyncMock(), disconnect=AsyncMock())
        monkeypatch.setitem(
            sys.modules,
            "textual_dev.client",
            SimpleNamespace(
                DevtoolsConnectionError=ConnectionError,
                DevtoolsClient=lambda _host: devtools,
                DevtoolsLog=lambda message, **_: message,
            ),
        )
        monkeypatch.setitem(sys.modules, "textual_dev.redirect_output", SimpleNamespace(StdoutRedirector=Mock()))

    store = Store(tmp_path / "settings.db")
    store.set_setting("ai_provider", "openai")
    app = ThinkApp(store, initial="settings")
    pasted = "DUMMY-API-KEY-PASTED"
    typed = "DummyTypedKey123"
    try:
        async with app.run_test() as pilot:
            key = app.screen.query_one("#api-key", Input)
            key.focus()
            await pilot.pause()
            app.post_message(events.Paste(pasted))  # Route at the app, as the terminal driver does.
            await pilot.pause()
            await pilot.press("enter")
            assert credentials.get_key("openai") == (pasted, "keyring")
            key.focus()
            await pilot.press(*typed, "enter")
            assert credentials.get_key("openai") == (typed, "keyring")
    finally:
        store.close()

    if sink == "devtools":
        output = "\n".join(str(call.args[0]) for call in devtools.log.call_args_list)
        devtools.connect.assert_not_called()
    else:
        output = logfile.read_text(encoding="utf-8") if logfile.exists() else ""
    assert pasted not in output
    assert typed not in output
    # Raw Key messages can contain one character at a time rather than the whole key.
    assert "Key(" not in output
    assert not constants.DEBUG  # The terminal parser has a separate raw-input debug file.


@pytest.mark.asyncio
async def test_fatal_settings_error_does_not_print_credential_drafts(tmp_path, monkeypatch):
    store = Store(tmp_path / "settings.db")
    store.set_setting("ai_provider", "openai")
    app = ThinkApp(store, initial="settings")
    stderr = StringIO()
    app.error_console.file = stderr
    secret = "DUMMY_KEY_9173"
    setting = store.setting

    def fail_consent_read(key, default=""):
        if key == "ai.openai.consent_url":
            raise sqlite3.OperationalError("SYNTHETIC_SQLITE_FAILURE")
        return setting(key, default)

    try:
        with pytest.raises(sqlite3.OperationalError, match="SYNTHETIC_SQLITE_FAILURE"):
            async with app.run_test() as pilot:
                app.screen.query_one("#api-key", Input).value = secret
                provider = app.screen.query_one("#provider", Select)
                provider.value = "openrouter"
                await pilot.pause()
                assert not app.screen.query_one("#api-key", Input).value
                monkeypatch.setattr(store, "setting", fail_consent_read)
                provider.value = "openai"  # Restores the draft, then hits the failing SQLite read.
                await pilot.pause()
    finally:
        store.close()

    assert app.return_code == 1
    assert secret not in stderr.getvalue()
    assert "SYNTHETIC_SQLITE_FAILURE" not in stderr.getvalue()
    assert "unexpected error" in stderr.getvalue()
