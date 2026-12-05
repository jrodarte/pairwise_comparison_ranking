"""AI provider registry, credentials and settings; all endpoints are faked."""

import asyncio
import io
import json
import stat
from contextlib import nullcontext
from urllib import error

import pytest
from textual.widgets import Button, Checkbox, Input, Select, Static, TextArea

from thinktui import ai, credentials, screens
from thinktui.ai import (
    AIRequest,
    ClaudeCodeCLI,
    CodexCLI,
    ProviderConfig,
    config_for,
    create,
    parse_json_object,
    resolve,
    visible_text,
)
from thinktui.app import ThinkApp
from thinktui.core import Session
from thinktui.screens import Settings, Workspace
from thinktui.storage import Store


def fake_endpoint(monkeypatch, replies, streams=None):
    """Route ai._request (whole JSON) and ai._lines (streamed lines) by URL suffix; record every call."""
    calls = []

    def route(table, url, payload, headers):
        calls.append({"url": url, "payload": payload, "headers": headers or {}})
        for suffix, reply in table.items():
            if url.split("?")[0].endswith(suffix):
                return reply
        raise RuntimeError("Could not reach AI provider")

    def handler(url, payload=None, headers=None, timeout=120):
        return route(replies, url, payload, headers)

    def lines(url, payload, headers=None, timeout=120):
        yield from route(streams or {}, url, payload, headers)

    monkeypatch.setattr(ai, "_request", handler)
    monkeypatch.setattr(ai, "_lines", lines)
    return calls


REAL_REQUEST = ai._request  # captured before the autouse fixture disables the network
OLLAMA_TAGS = {"models": [{"name": "nomic-embed-text:latest"}, {"name": "qwen3:8b"}]}


def test_key_precedence_and_storage(isolated_ai, monkeypatch):
    assert credentials.get_key("openrouter", "OPENROUTER_API_KEY") == (None, "none")
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key")
    assert credentials.get_key("openrouter", "OPENROUTER_API_KEY") == ("env-key", "$OPENROUTER_API_KEY")
    assert credentials.set_key("openrouter", " ring-key ") == "keyring"
    assert isolated_ai.secrets[("thinktui", "openrouter")] == "ring-key"
    assert credentials.get_key("openrouter", "OPENROUTER_API_KEY") == ("ring-key", "keyring")
    assert credentials.set_key("openrouter", "temp", remember=False) == "session"
    assert credentials.get_key("openrouter")[0] == "temp"
    credentials.forget_key("openrouter")
    assert credentials.get_key("openrouter", "OPENROUTER_API_KEY")[1] == "$OPENROUTER_API_KEY"
    with pytest.raises(ValueError):
        credentials.set_key("openrouter", "   ")


def test_keys_fall_back_to_session_without_keyring(monkeypatch):
    monkeypatch.setattr(credentials, "_backend", lambda: None)
    assert credentials.set_key("openai", "k") == "session"
    assert credentials.get_key("openai") == ("k", "session")


def test_settings_validation_and_legacy_fallback(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.set_setting("ai_provider", "openrouter")
    store.set_setting("ai.openrouter.model", "anthropic/claude-sonnet-4")
    store.set_setting("ai.custom.base_url", "https://llm.example.com/v1")
    for key, value in [
        ("ai.openrouter.api_key", "sk-secret"),
        ("ai.unknown.model", "x"),
        ("ai_provider", "chatgpt-web"),
        ("ai.custom.base_url", "file:///etc/passwd"),
    ]:
        with pytest.raises(ValueError):
            store.set_setting(key, value)
    store.set_setting("ollama_host", "http://gpu-box:11434")
    store.set_setting("ollama_model", "llama3")
    assert config_for(store, "ollama") == ProviderConfig("ollama", "http://gpu-box:11434", "llama3")
    assert config_for(store, "openrouter").model == "anthropic/claude-sonnet-4"
    assert config_for(store, "anthropic").base_url == "https://api.anthropic.com/v1"
    store.set_setting("ai.claude_code.effort", "high")
    assert config_for(store, "claude_code").effort == "high"
    store.set_setting("ai.openrouter.effort", "medium")
    store.set_setting("ai.custom.effort", "low")
    assert config_for(store, "openrouter").effort == "medium"
    assert config_for(store, "custom").effort == "low"
    store.set_setting("ai.gemini.model", "gemini-2.0-flash")
    with pytest.raises(ValueError, match="provider model"):
        store.set_setting("ai.gemini.effort", "high")
    store.set_settings({"ai.gemini.model": "gemini-3-flash", "ai.gemini.effort": "low"})
    with pytest.raises(ValueError, match="provider model"):
        store.set_setting("ai.gemini.model", "gemini-2.0-flash")
    assert config_for(store, "gemini").effort == "low"
    for key, value in [("ai.claude_code.effort", "arbitrary"), ("ai.cursor.effort", "high")]:
        with pytest.raises(ValueError, match="thinking level"):
            store.set_setting(key, value)
    store.close()


@pytest.mark.asyncio
async def test_auto_uses_local_ollama_and_first_chat_model(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    with pytest.raises(RuntimeError, match="start Ollama"):
        await resolve(store)
    calls = fake_endpoint(
        monkeypatch, {"/api/tags": OLLAMA_TAGS, "/api/chat": {"message": {"content": "<think>x</think>Hi"}}}
    )
    config = await resolve(store)
    assert config == ProviderConfig("ollama", "http://localhost:11434", "qwen3:8b")
    assert ai.is_local(config)
    assert await create(config).complete(AIRequest("q", {"problem": "p"})) == "Hi"
    assert calls[-1]["payload"]["model"] == "qwen3:8b"
    store.set_setting("ai_provider", "off")
    with pytest.raises(RuntimeError, match="AI is off"):
        await resolve(store)
    store.close()


@pytest.mark.asyncio
async def test_openai_compatible_and_anthropic_requests(isolated_ai, monkeypatch):
    calls = fake_endpoint(
        monkeypatch,
        {
            "/chat/completions": {"choices": [{"message": {"content": "Consider X"}}]},
            "/messages": {"content": [{"type": "text", "text": "Consider Y"}]},
            "/models": {"data": [{"id": "b"}, {"id": "a"}]},
        },
    )
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY") as excinfo:
        create(ProviderConfig("openrouter", "https://openrouter.ai/api/v1", "openrouter/auto"))
    credentials.set_key("openrouter", "sk-or-1")
    router = create(ProviderConfig("openrouter", "https://openrouter.ai/api/v1", "openrouter/auto"))
    assert await router.complete(AIRequest("challenge", {"problem": "p"})) == "Consider X"
    assert calls[-1]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert calls[-1]["headers"]["Authorization"] == "Bearer sk-or-1"
    assert calls[-1]["payload"]["messages"][0]["role"] == "system"
    assert await router.models() == ["a", "b"]
    claude = create(ProviderConfig("anthropic", "https://api.anthropic.com/v1", "claude-sonnet-5-5"), key="sk-ant")
    assert await claude.complete(AIRequest("challenge", {})) == "Consider Y"
    assert calls[-1]["headers"]["x-api-key"] == "sk-ant"
    assert calls[-1]["payload"]["system"] == ai.SYSTEM
    local = create(ProviderConfig("lmstudio", "http://localhost:1234/v1", "m"))
    await local.complete(AIRequest("q", {}))
    assert "Authorization" not in calls[-1]["headers"]
    assert "sk-" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_thinking_effort_request_mapping_and_defaults(monkeypatch):
    calls = fake_endpoint(
        monkeypatch,
        {
            "/api/tags": OLLAMA_TAGS,
            "/api/chat": {"message": {"content": "OK"}},
            "/chat/completions": {"choices": [{"message": {"content": "OK"}}]},
            "/messages": {"content": [{"type": "text", "text": "OK"}]},
        },
        {
            "/api/chat": ['{"message":{"content":"OK"}}'],
            "/chat/completions": ['data: {"choices":[{"delta":{"content":"OK"}}]}'],
            "/messages": ['data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"OK"}}'],
        },
    )
    request = AIRequest("q", {})
    cases = [
        (ProviderConfig("ollama", "http://localhost:11434", "qwen3:8b", "low"), None, "think", "low"),
        (ProviderConfig("openai", "https://api.openai.com/v1", "o3", "medium"), "key", "reasoning_effort", "medium"),
        (
            ProviderConfig("openrouter", "https://openrouter.ai/api/v1", "anthropic/claude-sonnet-4", "high"),
            "key",
            "reasoning",
            {"effort": "high"},
        ),
        (
            ProviderConfig("groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "low"),
            "key",
            "reasoning_effort",
            "low",
        ),
        (
            ProviderConfig("custom", "https://example.com/v1", "reasoning-model", "medium"),
            None,
            "reasoning_effort",
            "medium",
        ),
        (
            ProviderConfig("lmstudio", "http://localhost:1234/v1", "reasoning-model", "high"),
            None,
            "reasoning_effort",
            "high",
        ),
        (
            ProviderConfig("gemini", "https://example.com/v1", "gemini-2.5-flash", "medium"),
            "key",
            "extra_body",
            {"google": {"thinking_config": {"thinking_budget": 8192}}},
        ),
        (
            ProviderConfig("gemini", "https://example.com/v1", "gemini-3-flash", "low"),
            "key",
            "extra_body",
            {"google": {"thinking_config": {"thinking_level": "low"}}},
        ),
        (
            ProviderConfig("mistral", "https://example.com/v1", "mistral-small-latest", "high"),
            "key",
            "reasoning_effort",
            "high",
        ),
        (
            ProviderConfig("deepseek", "https://example.com/v1", "deepseek-flash", "high"),
            "key",
            "reasoning_effort",
            "high",
        ),
        (ProviderConfig("xai", "https://example.com/v1", "grok-4.7", "medium"), "key", "reasoning_effort", "medium"),
        (
            ProviderConfig("together", "https://example.com/v1", "openai/gpt-oss-120b", "low"),
            "key",
            "reasoning_effort",
            "low",
        ),
        (
            ProviderConfig("anthropic", "https://api.anthropic.com/v1", "claude-sonnet-5-5", "high"),
            "key",
            "output_config",
            {"effort": "high"},
        ),
    ]
    for config, key, field, value in cases:
        provider = create(config, key)
        assert await provider.complete(request) == "OK"
        assert calls[-1]["payload"][field] == value
        if config.preset_id == "anthropic":
            assert calls[-1]["payload"]["thinking"] == {"type": "adaptive"}
        if config.preset_id == "deepseek":
            assert calls[-1]["payload"]["thinking"] == {"type": "enabled"}
        assert [chunk async for chunk in provider.stream(request)] == ["OK"]
        assert calls[-1]["payload"][field] == value
        default = create(ProviderConfig(config.preset_id, config.base_url, config.model), key)
        await default.complete(request)
        assert field not in calls[-1]["payload"]
        assert "thinking" not in calls[-1]["payload"]
        assert "reasoning_effort" not in calls[-1]["payload"]
        assert "reasoning" not in calls[-1]["payload"]
    assert "cursor" not in ai.EFFORT_PROVIDERS
    with pytest.raises(ValueError, match="Unsupported thinking"):
        create(ProviderConfig("cursor", "", "auto", "high"))
    for preset_id, model in (
        ("openai", "gpt-4.1-mini"),
        ("groq", "qwen/qwen3-32b"),
        ("gemini", "gemini-2.0-flash"),
        ("deepseek", "deepseek-chat"),
        ("together", "meta/llama-3"),
    ):
        with pytest.raises(ValueError, match="Unsupported thinking"):
            create(ProviderConfig(preset_id, "https://example.com/v1", model, "high"), "key")


def test_subscription_thinking_flags(tmp_path):
    claude = ClaudeCodeCLI("sonnet", fake_cli(tmp_path, "claude", "exit 0"), effort="high")
    assert claude.command()[-2:] == ["--effort", "high"]
    assert claude.command(stream=True)[-2:] == ["--effort", "high"]
    assert "--effort" not in ClaudeCodeCLI("sonnet", claude.binary).command()
    codex = CodexCLI("gpt-5", fake_cli(tmp_path, "codex", "exit 0"), effort="low")
    assert codex.command()[-3:] == ["-c", 'model_reasoning_effort="low"', "-"]
    assert "-c" not in CodexCLI("gpt-5", codex.binary).command()


def test_http_errors_never_echo_secrets(monkeypatch):
    def refuse(req, timeout):
        raise error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key sk-123"))

    monkeypatch.setattr(
        ai, "_open", lambda url, payload, headers, timeout: refuse(ai._http(url, payload, headers), timeout)
    )
    with pytest.raises(RuntimeError) as excinfo:
        REAL_REQUEST("https://api.example.com/v1/x?key=sk-123", {}, {"Authorization": "Bearer sk-123"})
    assert "HTTP 401" in str(excinfo.value) and "API key" in str(excinfo.value)
    assert "sk-123" not in str(excinfo.value)


def test_parse_json_object_tolerates_fences():
    assert parse_json_object('```json\n{"statement": "A"}\n```')["statement"] == "A"
    with pytest.raises(ValueError):
        parse_json_object("no json here")


def fake_cli(tmp_path, name: str, body: str):
    script = tmp_path / name
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def fake_claude(tmp_path, body: str):
    script = tmp_path / "claude"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.mark.asyncio
async def test_claude_subscription_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-api")
    log = tmp_path / "args.txt"
    binary = fake_claude(
        tmp_path,
        f'printf "%s|" "$@" > {log}; echo "key=$ANTHROPIC_API_KEY" >> {log}; cat >> {log}; '
        'echo \'{"type":"result","is_error":false,"result":"Question the vendor timeline"}\'',
    )
    provider = ClaudeCodeCLI("opus", binary)
    answer = await provider.complete(AIRequest("challenge", {"problem": "migrate"}))
    assert answer == "Question the vendor timeline"
    recorded = log.read_text()
    assert "-p|--output-format|json|" in recorded and "--tools||" in recorded and "--model=opus|" in recorded
    assert "key=\n" in recorded  # API key stripped so the subscription login is used
    assert '"problem": "migrate"' in recorded  # context sent on stdin, not argv
    failing = ClaudeCodeCLI("", fake_claude(tmp_path, 'echo \'{"is_error":true,"result":"Not logged in"}\'; exit 1'))
    with pytest.raises(RuntimeError, match="Not logged in"):
        await failing.complete(AIRequest("q", {}))
    monkeypatch.setattr(ai.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="not found"):
        await ClaudeCodeCLI("").complete(AIRequest("q", {}))


@pytest.mark.asyncio
async def test_settings_screen_saves_provider_and_key_outside_database(tmp_path, isolated_ai, monkeypatch):
    fake_endpoint(monkeypatch, {"/models": {"data": [{"id": "anthropic/claude-sonnet-4"}, {"id": "openai/gpt-4o"}]}})
    store = Store(tmp_path / "settings.db")
    app = ThinkApp(store=store, initial="settings")
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, Settings)
        assert screen.query_one("#provider", Select).value == "auto"
        screen.query_one("#provider", Select).value = "openrouter"
        await pilot.pause()
        assert screen.query_one("#base-url", Input).value == "https://openrouter.ai/api/v1"
        assert screen.query_one("#key-box").display
        assert "not set" in str(screen.query_one("#key-status", Static).render())
        screen.query_one("#api-key", Input).value = "sk-or-secret"
        screen.action_refresh_models()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "2 model(s)" in str(screen.query_one("#models-status", Static).render())
        screen.query_one("#models", Select).value = "openai/gpt-4o"
        await pilot.pause()
        assert screen.query_one("#model", Input).value == "openai/gpt-4o"
        screen.query_one("#consent", Select).value = "yes"
        await pilot.press("ctrl+s")
        await pilot.pause()
    assert store.setting("ai_provider") == "openrouter"
    assert store.setting("ai.openrouter.model") == "openai/gpt-4o"
    assert isolated_ai.secrets[("thinktui", "openrouter")] == "sk-or-secret"
    store.close()
    assert b"sk-or-secret" not in (tmp_path / "settings.db").read_bytes()


@pytest.mark.asyncio
async def test_quick_ai_settings_saves_multiple_keys_and_resumes_the_worksheet(tmp_path, monkeypatch, isolated_ai):
    calls = fake_endpoint(monkeypatch, {"/models": {"data": [{"id": "first"}, {"id": "second"}]}})
    store = Store(tmp_path / "quick-settings.db")
    session = Session(store.new_project("Plan"), "matrix", "Choose")
    store.save(session)
    app = ThinkApp(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        app.open_session(session, advanced=True)
        await pilot.pause()
        worksheet = app.screen
        draft = worksheet.query_one("#matrix-input", TextArea)
        draft.load_text("{not valid JSON yet")
        draft.focus()
        await pilot.press("f1")
        settings = app.screen
        assert isinstance(settings, Settings)
        provider = settings.query_one("#provider", Select)
        provider.value = "openai"
        await pilot.pause()
        key = settings.query_one("#api-key", Input)
        assert key.password
        key.value = "key-for-openai"
        await pilot.pause()
        assert await pilot.click("#save-key")
        assert app.screen is settings and ai.selected_provider(store) == "auto"
        assert not key.value and "keyring" in str(settings.query_one("#key-status", Static).content)
        assert isolated_ai.secrets[("thinktui", "openai")] == "key-for-openai"
        assert calls == []

        provider.value = "openrouter"
        await pilot.pause()
        assert not key.value
        key.value = "key-for-router"
        settings.query_one("#remember", Checkbox).value = False
        provider.value = "openai"
        await pilot.pause()
        assert not key.value
        provider.value = "openrouter"
        await pilot.pause()
        assert key.value == "key-for-router"
        assert not settings.query_one("#remember", Checkbox).value
        await pilot.press("ctrl+r")
        await app.workers.wait_for_complete()
        await pilot.pause()
        models = settings.query_one("#models", Select)
        assert not models.disabled
        assert calls[0]["headers"]["Authorization"] == "Bearer key-for-router"
        assert calls[0]["payload"] is None
        models.focus()
        await pilot.press("enter", "end", "enter")
        assert settings.query_one("#model", Input).value == "second"
        await pilot.press("ctrl+s")
        assert app.screen is worksheet
        assert app.project_id == session.project_id
        assert draft.text == "{not valid JSON yet"
        assert "OpenRouter · second" in str(worksheet.query_one("#workspace-provider-status", Static).content)
        assert not ai.remote_consent(store, config_for(store, "openrouter"))

        await pilot.press("f1")
        assert app.screen.query_one("#model", Input).value == "second"
        await pilot.press("escape")
        assert app.screen is worksheet
    assert credentials.get_key("openrouter") == ("key-for-router", "session")
    assert ("thinktui", "openrouter") not in isolated_ai.secrets
    store.close()
    assert b"key-for-" not in (tmp_path / "quick-settings.db").read_bytes()


@pytest.mark.asyncio
async def test_refresh_ignores_previous_provider_and_keeps_manual_model(tmp_path, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    class ModelProvider:
        def __init__(self, name):
            self.name = name

        async def models(self):
            if self.name == "ollama":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass  # Simulate a late result from a canceled lookup.
                return ["previous-provider-model"]
            return []

    monkeypatch.setattr(screens, "create", lambda config, key: ModelProvider(config.preset_id))
    store = Store(tmp_path / "models.db")
    app = ThinkApp(store=store, initial="settings")
    async with app.run_test() as pilot:
        settings = app.screen
        settings.action_refresh_models()
        await started.wait()
        settings.query_one("#provider", Select).value = "custom"
        await pilot.pause()
        settings.query_one("#base-url", Input).value = "https://models.example.test/v1"
        model = settings.query_one("#model", Input)
        model.value = "my-private-model"
        release.set()
        await app.workers.wait_for_complete()
        assert settings.query_one("#models", Select).disabled
        assert "previous-provider-model" not in str(settings.query_one("#models-status", Static).content)
        settings.action_refresh_models()
        await app.workers.wait_for_complete()
        assert "No models reported" in str(settings.query_one("#models-status", Static).content)
        assert settings.query_one("#models", Select).disabled
        assert model.value == "my-private-model"
        settings.query_one("#save", Button).press()
        await pilot.pause()
    assert config_for(store, "custom").model == "my-private-model"
    store.close()


@pytest.mark.asyncio
async def test_settings_keep_each_services_model_and_effort(tmp_path):
    store = Store(tmp_path / "effort.db")
    app = ThinkApp(store=store, initial="settings")
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, Settings)
        screen.query_one("#provider", Select).value = "claude_code"
        await pilot.pause()
        screen.query_one("#model", Input).value = "opus"
        screen.query_one("#effort", Select).value = "high"
        screen.query_one("#provider", Select).value = "chatgpt"
        await pilot.pause()
        screen.query_one("#model", Input).value = "gpt-5"
        screen.query_one("#effort", Select).value = "low"
        screen.query_one("#provider", Select).value = "openrouter"
        await pilot.pause()
        assert screen.query_one("#effort-box").display
        screen.query_one("#model", Input).value = "anthropic/claude-sonnet-4"
        screen.query_one("#effort", Select).value = "medium"
        screen.query_one("#provider", Select).value = "gemini"
        await pilot.pause()
        assert screen.query_one("#effort-box").display
        screen.query_one("#model", Input).value = "gemini-3-flash"
        await pilot.pause()
        screen.query_one("#effort", Select).value = "high"
        screen.query_one("#model", Input).value = "gemini-2.0-flash"
        await pilot.pause()
        assert screen.query_one("#effort", Select).disabled
        assert screen.query_one("#effort", Select).value == ""
        assert screen.query_one("#effort-unavailable").display
        screen.query_one("#model", Input).value = "gemini-3-flash"
        await pilot.pause()
        screen.query_one("#effort", Select).value = "high"
        screen.query_one("#provider", Select).value = "cursor"
        await pilot.pause()
        assert not screen.query_one("#effort-box").display
        assert screen.query_one("#effort-unavailable").display
        screen.query_one("#provider", Select).value = "openrouter"
        await pilot.pause()
        assert screen.query_one("#effort", Select).value == "medium"
        screen.query_one("#provider", Select).value = "claude_code"
        await pilot.pause()
        assert screen.query_one("#model", Input).value == "opus"
        assert screen.query_one("#effort", Select).value == "high"
        screen.action_save()
        await pilot.pause()
    assert config_for(store, "claude_code").effort == "high"
    assert config_for(store, "chatgpt") == ProviderConfig("chatgpt", "", "gpt-5", "low")
    assert config_for(store, "gemini").effort == "high"
    assert config_for(store, "gemini").model == "gemini-3-flash"
    assert config_for(store, "openrouter") == ProviderConfig(
        "openrouter", "https://openrouter.ai/api/v1", "anthropic/claude-sonnet-4", "medium"
    )
    store.close()
    reopened = Store(tmp_path / "effort.db")
    app = ThinkApp(store=reopened, initial="settings")
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.query_one("#effort", Select).value == "high"
        app.screen.query_one("#provider", Select).value = "openrouter"
        await pilot.pause()
        assert app.screen.query_one("#effort", Select).value == "medium"
        assert app.screen.query_one("#model", Input).value == "anthropic/claude-sonnet-4"
        app.screen.query_one("#provider", Select).value = "gemini"
        await pilot.pause()
        assert app.screen.query_one("#effort", Select).value == "high"
        assert app.screen.query_one("#model", Input).value == "gemini-3-flash"
    reopened.close()


@pytest.mark.asyncio
async def test_challenge_works_with_local_ollama_without_consent(tmp_path, monkeypatch):
    calls = fake_endpoint(
        monkeypatch,
        {"/api/tags": OLLAMA_TAGS},
        {"/api/chat": [json.dumps({"message": {"content": c}}) for c in ("What if ", "demand is lower?")]},
    )
    store = Store(tmp_path / "ws.db")
    session = Session(store.new_project("Decision"), "premortem", "Launch", notes="private notes")
    store.save(session, "Created")
    app = ThinkApp(store=store)
    async with app.run_test() as pilot:
        app.open_session(session)
        await pilot.pause()
        assert isinstance(app.screen, Workspace)
        await pilot.press("ctrl+k")
        await app.workers.wait_for_complete()
        await pilot.pause()
        text = str(app.screen.query_one("#ai-response", Static).render())
        assert "What if demand is lower?" in text
        assert "✓ Answer received from Ollama / Local · qwen3:8b" in str(
            app.screen.query_one("#ai-status", Static).render()
        )
    chat = [c for c in calls if c["url"].endswith("/api/chat")][0]
    assert "private notes" not in json.dumps(chat["payload"])
    assert session.method_state == store.load(session.id).method_state
    store.close()


@pytest.mark.asyncio
async def test_remote_provider_requires_consent(tmp_path, monkeypatch):
    calls = fake_endpoint(monkeypatch, {})
    credentials.set_key("openai", "sk-test")
    store = Store(tmp_path / "ws.db")
    store.set_setting("ai_provider", "openai")
    session = Session(store.new_project("Decision"), "premortem", "Launch")
    store.save(session, "Created")
    app = ThinkApp(store=store)
    async with app.run_test() as pilot:
        app.open_session(session)
        await pilot.pause()
        await pilot.press("ctrl+k")
        await app.workers.wait_for_complete()
        await pilot.pause()
    assert calls == []
    store.close()


PROMPT = AIRequest("q", {"problem": "p"})


async def collect(provider, prompt=PROMPT):
    return [chunk async for chunk in provider.stream(prompt)]


@pytest.mark.asyncio
async def test_http_streaming_for_each_api_format(isolated_ai, monkeypatch):
    calls = fake_endpoint(
        monkeypatch,
        {"/api/tags": OLLAMA_TAGS},
        {
            "/api/chat": [
                '{"message":{"content":"<think>hm"}}',
                '{"message":{"content":"</think>A"}}',
                '{"done":true}',
            ],
            "/chat/completions": [
                ": keep-alive",
                'data: {"choices":[{"delta":{"role":"assistant"}}]}',
                'data: {"choices":[{"delta":{"content":"B1"}}]}',
                'data: {"choices":[{"delta":{"content":"B2"}}]}',
                "data: [DONE]",
            ],
            "/messages": [
                "event: message_start",
                'data: {"type":"message_start","message":{}}',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"C1"}}',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"C2"}}',
                'data: {"type":"message_stop"}',
            ],
        },
    )
    ollama = create(ProviderConfig("ollama", "http://localhost:11434", ""))
    assert visible_text("".join(await collect(ollama))) == "A"
    assert calls[-1]["payload"]["stream"] is True and calls[-1]["payload"]["model"] == "qwen3:8b"
    router = create(ProviderConfig("openrouter", "https://openrouter.ai/api/v1", "m"), key="k")
    assert await collect(router) == ["B1", "B2"]
    claude = create(ProviderConfig("anthropic", "https://api.anthropic.com/v1", "claude-sonnet-5-5"), key="k")
    assert await collect(claude) == ["C1", "C2"]
    assert calls[-1]["payload"]["stream"] is True


@pytest.mark.asyncio
async def test_stream_errors_and_thread_bridge(monkeypatch):
    fake_endpoint(
        monkeypatch,
        {},
        {
            "/chat/completions": [
                'data: {"choices":[{"delta":{"content":"x"}}]}',
                'data: {"error":{"message":"quota exceeded"}}',
            ]
        },
    )
    provider = create(ProviderConfig("lmstudio", "http://localhost:1234/v1", "m"))
    chunks = []
    with pytest.raises(RuntimeError, match="quota exceeded"):
        async for chunk in provider.stream(AIRequest("q", {})):
            chunks.append(chunk)
    assert chunks == ["x"]

    def broken(*_args, **_kwargs):
        yield "data: first"
        raise RuntimeError("Could not reach AI provider at example")

    monkeypatch.setattr(ai, "_lines", broken)
    received = []
    with pytest.raises(RuntimeError, match="Could not reach"):
        async for line in ai._stream("https://example/v1", {}):
            received.append(line)
    assert received == ["data: first"]


def test_visible_text_hides_unfinished_reasoning():
    assert visible_text("<think>a</think>Answer <think>still going") == "Answer "
    assert visible_text("plain") == "plain"


@pytest.mark.asyncio
async def test_claude_cli_streams_text_deltas(tmp_path):
    events = [
        {"type": "system", "subtype": "init"},
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "secret"}},
        },
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}},
        },
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}},
        },
        {"type": "result", "is_error": False, "result": "Hello world"},
    ]
    log = tmp_path / "args.txt"
    body = f'printf "%s|" "$@" > {log}; cat > /dev/null; ' + "; ".join(f"echo '{json.dumps(e)}'" for e in events)
    provider = ClaudeCodeCLI("haiku", fake_cli(tmp_path, "claude", body))
    assert await collect(provider) == ["Hello ", "world"]
    assert "--output-format|stream-json|--verbose|--include-partial-messages|" in log.read_text()
    assert provider.login_command()[1:] == ["auth", "login", "--claudeai"]
    status = ClaudeCodeCLI(
        "", fake_cli(tmp_path, "claude2", """echo '{"loggedIn": true, "authMethod": "claude.ai"}'""")
    )
    assert "Claude subscription" in await status.health_check()
    signed_out = ClaudeCodeCLI("", fake_cli(tmp_path, "claude3", """echo '{"loggedIn": false}'; exit 1"""))
    with pytest.raises(RuntimeError, match="Not signed in"):
        await signed_out.health_check()


@pytest.mark.asyncio
async def test_chatgpt_subscription_via_codex(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    log = tmp_path / "codex.txt"
    events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "hidden"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Test the churn assumption."}},
        {"type": "turn.completed", "usage": {}},
    ]
    script = (
        f'case "$1 $2" in "login status") echo "Logged in using ChatGPT";; '
        f"\"debug models\") echo '{json.dumps({'models': [{'slug': 'gpt-a'}, {'slug': 'gpt-b'}]})}';; "
        f'*) printf "%s|" "$@" > {log}; echo "key=$OPENAI_API_KEY" >> {log}; cat >> {log}; '
        + "; ".join(f"echo '{json.dumps(e)}'" for e in events)
        + ";; esac"
    )
    binary = fake_cli(tmp_path, "codex", script)
    monkeypatch.setattr(ai.shutil, "which", lambda name: binary if name == "codex" else None)
    provider = create(ProviderConfig("chatgpt", "", "gpt-b"))
    assert isinstance(provider, CodexCLI)
    assert await provider.complete(AIRequest("challenge", {"problem": "pricing"})) == "Test the churn assumption."
    recorded = log.read_text()
    assert recorded.startswith("exec|--json|--skip-git-repo-check|--ephemeral|--sandbox|read-only|")
    assert "--model=gpt-b|-|" in recorded and "key=\n" in recorded and '"problem": "pricing"' in recorded
    assert await provider.models() == ["gpt-a", "gpt-b"]
    assert await provider.health_check() == "Logged in using ChatGPT"
    assert provider.login_command() == [binary, "login"]
    failing = CodexCLI(
        "",
        fake_cli(
            tmp_path,
            "codex2",
            """cat >/dev/null; echo '{"type":"turn.failed","error":{"message":"usage limit reached"}}'""",
        ),
    )
    with pytest.raises(RuntimeError, match="usage limit reached"):
        await failing.complete(AIRequest("q", {}))


class SlowProvider:
    def __init__(self):
        self.cancelled = False
        self.release = asyncio.Event()

    async def preparing_note(self):
        return "loading m into memory; the first request can take a minute or more"

    async def stream(self, prompt):
        await self.release.wait()  # simulates a cold model before the first token
        yield "Partial thought"
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        yield "never"


@pytest.mark.asyncio
async def test_stop_ai_cancels_stream_and_keeps_partial(tmp_path, monkeypatch):
    slow = SlowProvider()

    async def fake_connect(store):
        return slow, ProviderConfig("ollama", "http://localhost:11434", "m")

    monkeypatch.setattr(screens, "connect", fake_connect)
    store = Store(tmp_path / "ws.db")
    session = Session(store.new_project("Decision"), "premortem", "Launch")
    store.save(session, "Created")
    app = ThinkApp(store=store)
    async with app.run_test() as pilot:
        app.open_session(session)
        await pilot.pause()
        await pilot.press("ctrl+k")
        await pilot.pause()
        status = app.screen.query_one("#ai-status", Static)
        assert "loading m into memory" in str(status.render()) and "Ctrl+G stops" in str(status.render())
        assert app.screen.query_one("#challenge").disabled and not app.screen.query_one("#stop-ai").disabled
        status.started -= 20  # pretend the cold load has taken a while
        status.tick()
        assert "still working" in str(status.render()) and "20s" in str(status.render())
        slow.release.set()
        for _ in range(20):
            await pilot.pause()
            if "Partial thought" in str(app.screen.query_one("#ai-response", Static).render()):
                break
        assert "receiving answer · 2 words" in str(status.render())
        assert "streaming" in str(app.screen.query_one("#ai-response", Static).render())
        await pilot.press("ctrl+g")
        await app.workers.wait_for_complete()
        await pilot.pause()
        text = str(app.screen.query_one("#ai-response", Static).render())
        assert "stopped" in str(app.screen.query_one("#ai-status", Static).render())
        assert not app.screen.query_one("#challenge").disabled and app.screen.query_one("#stop-ai").disabled
    assert "Partial thought" in text and "never" not in text
    assert slow.cancelled
    store.close()


@pytest.mark.asyncio
async def test_settings_sign_in_runs_vendor_login(tmp_path, monkeypatch):
    binary = fake_cli(tmp_path, "codex", 'echo "Logged in using ChatGPT"')
    monkeypatch.setattr(ai.shutil, "which", lambda name: binary if name == "codex" else None)
    ran = []
    monkeypatch.setattr(screens.subprocess, "run", lambda command, **kwargs: ran.append((command, kwargs["env"])))
    store = Store(tmp_path / "settings.db")
    app = ThinkApp(store=store, initial="settings")
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        screen.query_one("#provider", Select).value = "chatgpt"
        await pilot.pause()
        assert screen.query_one("#signin").display and not screen.query_one("#key-box").display
        assert "ChatGPT" in str(screen.query_one("#signin").label)
        await pilot.press("ctrl+l")  # headless terminal cannot suspend: user is told the command instead
        await pilot.pause()
        assert ran == []
        monkeypatch.setattr(type(app), "suspend", lambda self: nullcontext())
        await pilot.press("ctrl+l")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert ran and ran[0][0] == [binary, "login"] and "OPENAI_API_KEY" not in ran[0][1]
        assert "Logged in using ChatGPT" in str(screen.query_one("#test-result", Static).render())
    store.close()


@pytest.mark.asyncio
async def test_ollama_reports_cold_model_load(monkeypatch):
    replies = {"/api/tags": OLLAMA_TAGS, "/api/ps": {"models": []}}
    fake_endpoint(monkeypatch, replies)
    ollama = create(ProviderConfig("ollama", "http://localhost:11434", "qwen3:8b"))
    assert "loading qwen3:8b into memory" in await ollama.preparing_note()
    replies["/api/ps"] = {"models": [{"name": "qwen3:8b", "model": "qwen3:8b"}]}
    assert await ollama.preparing_note() == ""
    fake_endpoint(monkeypatch, {})  # server unreachable: no note, the request itself reports the error
    assert await ollama.preparing_note() == ""
