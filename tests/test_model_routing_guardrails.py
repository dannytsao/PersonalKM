"""Offline guardrails for model retirement and provider routing."""

from pathlib import Path
import re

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


def test_models_yaml_stages_have_valid_provider_model_chains():
    config = yaml.safe_load((ROOT / "config/models.yaml").read_text())
    providers = set(config["providers"])
    assert config["stages"]
    for stage, stage_config in config["stages"].items():
        assert isinstance(stage_config["primary"], str), stage
        assert "/" in stage_config["primary"], stage
        primary_provider, _ = stage_config["primary"].split("/", 1)
        assert primary_provider in providers, stage
        fallback = stage_config.get("fallback", [])
        assert fallback, stage
        for candidate in fallback:
            assert isinstance(candidate, str) and "/" in candidate, (stage, candidate)
            provider, model = candidate.split("/", 1)
            assert provider in providers, (stage, candidate)
            assert model, (stage, candidate)
