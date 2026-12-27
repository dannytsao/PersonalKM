"""Provider-agnostic LLM interface.

Pipeline code must ONLY depend on this module and `router`.
Provider SDKs (anthropic, ollama HTTP, gemini, ...) live in sibling modules
that implement `Provider`. Rule 2 in AGENTS.md.
"""
from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass


class LLMError(RuntimeError):
    """Raised when a stage cannot get a valid completion from any model.

    Callers must NOT catch this and silently continue (skip_llm is a bug).
    Let it propagate; the runner reports it and the raw note stays pending.
    """


class PaymentRequiredError(LLMError):
    """Provider rejected the request because payment/quota is required."""


class ProviderConfigurationError(LLMError):
    """A selected provider is missing required operator-supplied settings."""


@dataclass
class Completion:
    text: str
    model: str            # e.g. "claude/claude-sonnet-4-6"
    input_tokens: int
    output_tokens: int


class Provider(ABC):
    """One concrete backend (Anthropic API, local Ollama, ...)."""

    name: str  # provider key from models.yaml, e.g. "claude"

    @abstractmethod
    def complete(
        self,
        model: str,
        prompt: str,
        *,
        system: str | None = None,
        images: list[bytes] | None = None,
        max_output_tokens: int = 1000,
        timeout_s: int = 120,
        json_mode: bool = False,
    ) -> Completion:
        """Return a completion or raise (any exception => router falls back).

        When ``images`` is provided, the model is expected to have vision
        capability. Each entry is raw image bytes (PNG/JPEG). Providers
        convert to their API's required format (base64 data URI, etc.).
        """


def parse_json_strict(text: str) -> dict | list:
    """Parse JSON out of an LLM reply. Tolerates ```json fences and stray
    prose before/after ONE top-level object/array. Raises LLMError otherwise.
    """
    # Reasoning-capable providers may put a private chain-of-thought block
    # before the structured answer.  Only remove a *leading, closed* block;
    # malformed/unclosed reasoning remains invalid JSON and fails closed.
    cleaned = re.sub(r"^\s*<think>.*?</think>\s*", "", text, count=1, flags=re.DOTALL)
    cleaned = re.sub(r"```(?:json)?", "", cleaned).strip().strip("`").strip()
    if re.search(r"</?think\b", cleaned, re.IGNORECASE):
        raise LLMError(f"Model returned unparseable JSON: {text[:200]!r}")
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # last resort: grab the outermost {...} or [...]
    m = re.search(r"(\{.*\}|\[.*\])", cleaned, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    raise LLMError(f"Model returned unparseable JSON: {text[:200]!r}")
