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
import math
import os
import random
import re
import time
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
LOCAL_PROVIDER_OPTOUT_ENV = "PERSONALKM_DISABLE_LOCAL_PROVIDERS"
RETRY_BASE_SECONDS = 2.0
RETRY_CAP_SECONDS = 20.0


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


def _local_provider_allowed(provider_name: str, provider_cfg: dict) -> bool:
    """Keep local inference out of cloud workers unless explicitly enabled."""
    if not provider_cfg.get("local_only"):
        return True
    false_values = {"", "0", "false", "no", "off"}
    return not any(
        os.environ.get(name, "").strip().lower() not in false_values
        for name in ("RENDER", LOCAL_PROVIDER_OPTOUT_ENV)
    )


def _status_code(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    return getattr(error, "status_code", None) or getattr(response, "status_code", None)


def _is_rate_limited(error: Exception) -> bool:
    status = _status_code(error)
    if status in (429, 1305) or str(getattr(error, "code", "")) == "1305":
        return True
    # Z.ai can expose its application code only in the exception text.
    return re.search(r"\b1305\b", str(error)) is not None and "429" in str(error)


def _retry_after_seconds(error: Exception) -> float | None:
    response = getattr(error, "response", None)
    headers = getattr(error, "headers", None) or getattr(response, "headers", None)
    if not headers:
        return None
    value = headers.get("retry-after") or headers.get("Retry-After")
    try:
        parsed = float(value) if value is not None else None
        return max(0.0, parsed) if parsed is not None and math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _rate_limit_delay(retry_number: int, error: Exception) -> float:
    retry_after = _retry_after_seconds(error)
    if retry_after is not None:
        return min(RETRY_CAP_SECONDS, retry_after)
    backoff = min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * (2 ** (retry_number - 1)))
    # Small additive jitter avoids synchronized workers while preserving growth.
    return min(RETRY_CAP_SECONDS, backoff + random.uniform(0.0, min(0.5, backoff * 0.25)))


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
        if not _local_provider_allowed(provider_name, provider_cfg):
            reason = (
                f"{provider_name} is local-only; skipped because Render/"
                f"{LOCAL_PROVIDER_OPTOUT_ENV} disables local providers"
            )
            log.warning("[%s] %s", stage, reason)
            errors.append(f"{candidate}: {reason}")
            continue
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
        attempt = 0
        rate_limit_retries = 0
        normal_failures = 0
        normal_max_attempts = max_retries
        while True:
            attempt += 1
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
                normal_failures += 1
                log.warning("[%s] %s attempt %d: %s", stage, candidate, attempt, e)
                errors.append(f"{candidate}#{attempt}: {e}")
                if normal_failures >= normal_max_attempts:
                    break
            except Exception as e:  # transport/provider failure
                status_code = _status_code(e)
                if status_code == 402:
                    raise PaymentRequiredError("HTTP 402 payment required") from e
                if _is_rate_limited(e):
                    # max_retries remains the normal attempt count; rate-limit
                    # retries get one additional attempt so max_retries=2 means
                    # two sleeps and three real HTTP attempts. Each attempt
                    # callback above is therefore charged independently.
                    if rate_limit_retries < normal_max_attempts:
                        rate_limit_retries += 1
                        delay = _rate_limit_delay(rate_limit_retries, e)
                        log.warning(
                            "[%s] %s attempt %d rate-limited; retrying in %.2fs",
                            stage, candidate, attempt, delay,
                        )
                        time.sleep(delay)
                        # Rate-limit retries are additional real attempts, while
                        # non-429 failures retain the historical max_retries cap.
                        continue
                    log.warning("[%s] %s rate-limit retries exhausted", stage, candidate)
                    errors.append(f"{candidate}#{attempt}: {e}")
                    break
                log.warning("[%s] %s attempt %d failed: %s", stage, candidate, attempt, e)
                errors.append(f"{candidate}#{attempt}: {e}")
                normal_failures += 1
                if normal_failures >= normal_max_attempts:
                    break

    error = LLMError(f"All models exhausted for stage '{stage}': {errors}")
    alerts.notify_llm_error(stage, error)
    raise error
