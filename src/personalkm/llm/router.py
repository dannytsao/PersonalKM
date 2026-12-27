"""Stage-based model router with budget-aware fallback.

Usage (the ONLY way pipeline code talks to LLMs):

    from personalkm.llm.router import route

    result = route("ingest_synthesis", prompt, system="...")
    data   = route("entity_extraction", prompt, expect_json=True)

Resolution order for a stage:
    primary -> fallback[0] -> fallback[1] -> ... -> LLMError

A model is skipped when its provider is over its daily token budget
(config/models.yaml `budgets`), and abandoned after `max_retries` failures.
Every successful call is recorded to usage accounting.
"""
from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path

import yaml

from . import usage
from . import alerts
from .base import (
    Completion, LLMError, PaymentRequiredError, Provider,
    ProviderConfigurationError, parse_json_strict,
)

log = logging.getLogger(__name__)

CONFIG_PATH = Path(
    os.environ.get(
        "PERSONALKM_MODELS_YAML",
        Path(__file__).resolve().parents[3] / "config" / "models.yaml",
    )
)
PROVIDER_ENV = "LLM_PROVIDER"
DEFAULT_PROVIDER = "deepseek"
SUPPORTED_ACTIVE_PROVIDERS = frozenset({"deepseek", "glm"})


@lru_cache(maxsize=1)
def _config() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text())


@lru_cache(maxsize=None)
def _provider(name: str) -> Provider:
    cfg = _config()["providers"][name]
    kind = cfg["kind"]
    if kind == "anthropic":
        from .claude import ClaudeProvider
        return ClaudeProvider(name, api_key_env=cfg["api_key_env"])
    if kind == "ollama":
        from .ollama import OllamaProvider
        return OllamaProvider(name, base_url=cfg.get("base_url", "http://localhost:11434"))
    if kind == "openai_compat":
        from .openai_compat import OpenAICompatProvider
        base_url_env = cfg.get("base_url_env")
        env_base_url = os.environ.get(base_url_env, "") if base_url_env else ""
        base_url = env_base_url.strip() or cfg.get("base_url")
        required_env = cfg.get("required_env", [])
        missing = [key for key in required_env if not os.environ.get(key, "").strip()]
        if missing:
            raise ProviderConfigurationError(
                f"Provider {name!r} is selected but required environment variables "
                f"are missing: {', '.join(missing)}"
            )
        return OpenAICompatProvider(
            name, api_key_env=cfg["api_key_env"], base_url=base_url,
            extra_body=cfg.get("extra_body"),
        )
    if kind == "gemini":
        from .gemini import GeminiProvider
        return GeminiProvider(name, api_key_env=cfg["api_key_env"])
    raise ValueError(f"Unknown provider kind: {kind}")


def _candidates(stage: str) -> list[str]:
    s = _config()["stages"][stage]
    return [s["primary"], *s.get("fallback", [])]


def _candidate_allowed(stage: str, candidate: str, selected: str) -> bool:
    """Apply an optional stage policy to provider fallbacks."""
    policy = _config()["stages"].get(stage, {}).get("fallback_provider_policy", {}).get(selected)
    if policy != "free_only":
        return True
    provider_name = candidate.split("/", 1)[0]
    price = configured_attempt_price(provider_name)
    return price is not None and price <= 0


def _active_provider() -> str:
    selected = os.environ.get(PROVIDER_ENV, DEFAULT_PROVIDER).strip().lower()
    if selected not in SUPPORTED_ACTIVE_PROVIDERS:
        raise ProviderConfigurationError(
            f"{PROVIDER_ENV} must be one of: {', '.join(sorted(SUPPORTED_ACTIVE_PROVIDERS))}; "
            f"got {selected!r}"
        )
    return selected


def _resolve_candidate(candidate: str, selected: str) -> str:
    provider_name, model = candidate.split("/", 1)
    if provider_name != "deepseek":
        return candidate
    cfg = _config()["providers"].get(selected)
    if cfg is None:
        raise ProviderConfigurationError(f"Selected provider {selected!r} is not configured")
    model_env = cfg.get("model_env")
    configured_model = os.environ.get(model_env, "").strip() if model_env else None
    if selected == "glm" and not configured_model:
        raise ProviderConfigurationError(
            f"Provider 'glm' requires {model_env} to be set; no DeepSeek fallback is allowed"
        )
    if configured_model:
        model = configured_model
    return f"{selected}/{model}"


def configured_attempt_price(provider_name: str) -> float | None:
    """Return the configured conservative per-attempt price, if verified."""
    value = _config().get("providers", {}).get(provider_name, {}).get("usd_per_attempt")
    return float(value) if value is not None else None


def route(
    stage: str,
    prompt: str,
    *,
    system: str | None = None,
    expect_json: bool = False,
    images: list[bytes] | None = None,
    attempt_callback=None,
):
    """Run `prompt` through the model chain configured for `stage`.

    Returns Completion, or parsed dict/list when expect_json=True.
    Raises LLMError when every candidate is exhausted — callers must let
    it propagate (AGENTS.md rule 3: no silent fallbacks).

    When ``images`` is provided, each provider that has vision capability
    will receive the raw image bytes alongside the text prompt. Providers
    without vision support will receive no images (the call still goes
    through — it may fail if the model can't handle the payload shape).
    """
    cfg = _config()
    selected_provider = _active_provider()
    stage_cfg = cfg["stages"][stage]
    defaults = cfg.get("defaults", {})
    max_retries = int(defaults.get("max_retries", 2))
    timeout_s = int(defaults.get("timeout_s", 120))
    budgets = cfg.get("budgets", {})

    errors: list[str] = []
    for candidate_index, raw_candidate in enumerate(_candidates(stage)):
        candidate = _resolve_candidate(raw_candidate, selected_provider)
        provider_name, model = candidate.split("/", 1)
        if candidate_index > 0 and not _candidate_allowed(stage, candidate, selected_provider):
            errors.append(f"{candidate}: disallowed by provider policy")
            continue
        provider_cfg = cfg.get("providers", {}).get(provider_name, {})
        provider_overrides = stage_cfg.get("provider_max_output_tokens", {})
        max_out = int(provider_overrides.get(
            provider_name, stage_cfg.get("max_output_tokens", 1000)
        ))
        budget = budgets.get(provider_name, {}).get("daily_tokens", "unlimited")
        if usage.is_over_budget(provider_name, budget):
            log.warning("[%s] %s over daily budget, skipping", stage, provider_name)
            errors.append(f"{candidate}: over budget")
            continue

        provider = _provider(provider_name)
        for attempt in range(1, max_retries + 1):
            if attempt_callback is not None:
                attempt_callback(provider_name)
            try:
                comp: Completion = provider.complete(
                    model, prompt, system=system, images=images,
                    max_output_tokens=max_out, timeout_s=timeout_s,
                    json_mode=bool(expect_json or stage_cfg.get("json_only")),
                )
                usage.record(provider_name, comp.input_tokens, comp.output_tokens)
                if expect_json or stage_cfg.get("json_only"):
                    return parse_json_strict(comp.text)
                return comp
            except PaymentRequiredError:
                raise
            except LLMError as e:  # unparseable JSON — retry same model once
                log.warning("[%s] %s attempt %d: %s", stage, candidate, attempt, e)
                errors.append(f"{candidate}#{attempt}: {e}")
            except Exception as e:  # transport/provider failure
                status_code = getattr(e, "status_code", None)
                response = getattr(e, "response", None)
                status_code = status_code or getattr(response, "status_code", None)
                if status_code == 402:
                    raise PaymentRequiredError("HTTP 402 payment required") from e
                log.warning("[%s] %s attempt %d failed: %s", stage, candidate, attempt, e)
                errors.append(f"{candidate}#{attempt}: {e}")

    error = LLMError(f"All models exhausted for stage '{stage}': {errors}")
    alerts.notify_llm_error(stage, error)
    raise error
