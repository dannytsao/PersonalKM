"""Offline guardrails for model retirement and provider routing."""

import importlib
from pathlib import Path
import re
from types import SimpleNamespace

import yaml

from bot.llm_clients import (
    DEEPSEEK_API_KEY_ENV,
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    DeepSeekClient,
    OpenAIClient,
)


ROOT = Path(__file__).resolve().parents[1]
RETIRED = re.compile(r"gpt-4o(?:-mini)?|gpt-4\.1(?:-mini)?")


def test_retired_model_ids_are_absent_from_active_config_and_bot_code():
    paths = [
        ROOT / "config/models.yaml",
        ROOT / "render.yaml",
        ROOT / ".env.example",
        ROOT / "src/personalkm/capture/config.py",
        *sorted((ROOT / "src/personalkm").rglob("*.py")),
        *sorted((ROOT / "scripts").glob("*.py")),
        *sorted((ROOT / "bot").glob("*.py")),
    ]
    offenders = [str(path.relative_to(ROOT)) for path in paths if RETIRED.search(path.read_text())]
    assert offenders == []


def test_deepseek_route_is_consistent_and_openai_default_is_openai_model():
    assert DEEPSEEK_BASE_URL == "https://api.deepseek.com"
    assert DEEPSEEK_API_KEY_ENV == "DEEPSEEK_API_KEY"
    assert DEEPSEEK_MODEL == "deepseek-flash"
    assert DeepSeekClient.base_url == DEEPSEEK_BASE_URL
    assert DeepSeekClient.DEFAULT_MODEL == DEEPSEEK_MODEL
    assert OpenAIClient.DEFAULT_BASE_URL == "https://api.openai.com/v1"
    assert OpenAIClient.DEFAULT_MODEL in OpenAIClient.AVAILABLE_MODELS
    assert not OpenAIClient.DEFAULT_MODEL.startswith("deepseek-")


def test_clients_use_expected_keys_endpoints_and_chat_interface(monkeypatch):
    import openai
    import bot.ingestion as ingestion
    import bot.ingestion_v1 as ingestion_v1
    import bot.knowledge_decay as knowledge_decay
    import bot.llm_clients as clients

    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
            )

    class FakeOpenAI:
        def __init__(self, *, api_key, base_url=None):
            calls.append({"constructor": True, "api_key": api_key, "base_url": base_url})
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")

    deepseek = clients.get_deepseek_client()
    assert deepseek is not None
    assert calls[-1] == {"constructor": True, "api_key": "deepseek-test-key", "base_url": DEEPSEEK_BASE_URL}
    deepseek.chat_completions_create(DEEPSEEK_MODEL, [{"role": "user", "content": "test"}])
    assert calls[-1]["model"] == DEEPSEEK_MODEL

    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    openai_client = clients.get_openai_client()
    assert openai_client is not None
    assert calls[-1] == {
        "constructor": True,
        "api_key": "openai-test-key",
        "base_url": OpenAIClient.DEFAULT_BASE_URL,
    }
    openai_client.chat_completions_create(openai_client.default_model, [{"role": "user", "content": "test"}])

    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3.5:9b")
    monkeypatch.setattr(clients, "_probe_ollama", lambda _: True)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    local, info = clients.get_default_client()
    assert info.provider == "ollama-local"
    assert local.default_model == "qwen3.5:9b"
    assert local.base_url == "http://localhost:11434/v1"
    assert calls[-1] == {"constructor": True, "api_key": "openai-test-key", "base_url": "http://localhost:11434/v1"}
    local.chat_completions_create(local.default_model, [{"role": "user", "content": "test"}])

    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    ingestion = importlib.reload(ingestion)
    ingestion_v1 = importlib.reload(ingestion_v1)
    knowledge_decay = importlib.reload(knowledge_decay)
    assert ingestion.client is not None
    assert ingestion_v1.client is not None
    assert knowledge_decay.deepseek_client().base_url == DEEPSEEK_BASE_URL
    assert calls[-1]["api_key"] == "deepseek-test-key"

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    constructor_count = len([call for call in calls if call.get("constructor")])
    assert clients.get_deepseek_client() is None
    assert len([call for call in calls if call.get("constructor")]) == constructor_count


def test_local_ollama_model_override_never_uses_openai_model_default(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3.5:9b")
    client = OpenAIClient(api_key="ollama-test-key")
    assert client.default_model == "qwen3.5:9b"
    assert client.base_url == "http://127.0.0.1:11434/v1"


def test_models_yaml_stages_have_valid_provider_model_chains():
    config = yaml.safe_load((ROOT / "config/models.yaml").read_text())
    providers = set(config["providers"])
    assert config["stages"]
    for stage, stage_config in config["stages"].items():
        assert isinstance(stage_config["primary"], str), stage
        assert "/" in stage_config["primary"], stage
        primary_provider, primary_model = stage_config["primary"].split("/", 1)
        assert primary_provider in providers, stage
        assert primary_model, stage
        fallback = stage_config.get("fallback", [])
        assert fallback, stage
        for candidate in fallback:
            assert isinstance(candidate, str) and "/" in candidate, (stage, candidate)
            provider, model = candidate.split("/", 1)
            assert provider in providers, (stage, candidate)
            assert model, (stage, candidate)
