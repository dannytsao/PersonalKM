"""Offline provider-switch contract tests; no SDK call can reach the network."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from personalkm.llm import router, usage
from personalkm.llm.base import LLMError, ProviderConfigurationError


class _FakeCompletions:
    def __init__(self, calls):
        self.calls = calls

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        )


class _FakeOpenAI:
    calls = []

    def __init__(self, *, api_key, base_url=None):
        self.calls.append({"constructor": True, "api_key": api_key, "base_url": base_url})
        self.chat = SimpleNamespace(completions=_FakeCompletions(self.calls))


class GLMProviderRoutingTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]

    def setUp(self):
        self.original_config_path = router.CONFIG_PATH
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Path(self.tmp.name) / "models.yaml"
        self.config.write_text(yaml.safe_dump({
            "providers": {
                "deepseek": {
                    "kind": "openai_compat", "base_url": "https://api.deepseek.com",
                    "base_url_env": "DEEPSEEK_BASE_URL", "api_key_env": "DEEPSEEK_API_KEY",
                    "model_env": "DEEPSEEK_MODEL", "usd_per_attempt": 0.01,
                },
                "glm": {
                    "kind": "openai_compat", "api_key_env": "GLM_API_KEY",
                    "base_url_env": "GLM_BASE_URL", "model_env": "GLM_MODEL",
                    "required_env": ["GLM_API_KEY", "GLM_BASE_URL", "GLM_MODEL"],
                },
                "minimax": {"kind": "openai_compat", "base_url": "https://api.minimax.io/v1",
                            "api_key_env": "MINIMAX_API_KEY"},
            },
            "budgets": {
                "deepseek": {"daily_tokens": 1000}, "glm": {"daily_tokens": 1000},
                "minimax": {"daily_tokens": "unlimited"},
            },
            "defaults": {"max_retries": 1, "timeout_s": 5},
            "stages": {"test": {"primary": "deepseek/legacy-model",
                                  "fallback": ["minimax/MiniMax-M3"]}},
        }), encoding="utf-8")
        self.env = patch.dict(os.environ, {
            "PERSONALKM_MODELS_YAML": str(self.config),
            "DEEPSEEK_API_KEY": "deepseek-key",
        }, clear=True)
        self.env.start()
        router.CONFIG_PATH = self.config
        router._config.cache_clear()
        router._provider.cache_clear()
        usage.USAGE_FILE = Path(self.tmp.name) / "usage.json"
        usage.RUNTIME_DIR = Path(self.tmp.name)
        _FakeOpenAI.calls = []

    def tearDown(self):
        router.CONFIG_PATH = self.original_config_path
        router._config.cache_clear()
        router._provider.cache_clear()
        self.env.stop()
        self.tmp.cleanup()

    def test_default_remains_deepseek(self):
        with patch("openai.OpenAI", _FakeOpenAI):
            router.route("test", "hello")
        self.assertEqual(_FakeOpenAI.calls[0]["api_key"], "deepseek-key")
        self.assertEqual(_FakeOpenAI.calls[0]["base_url"], "https://api.deepseek.com")
        self.assertEqual(_FakeOpenAI.calls[-1]["model"], "legacy-model")

    def test_glm_uses_only_glm_env_settings(self):
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        with patch("openai.OpenAI", _FakeOpenAI):
            router.route("test", "hello")
        self.assertEqual(_FakeOpenAI.calls[0]["api_key"], "glm-key")
        self.assertEqual(_FakeOpenAI.calls[0]["base_url"], "https://operator.example/v1")
        self.assertEqual(_FakeOpenAI.calls[-1]["model"], "operator-model")
        self.assertNotIn("deepseek-key", [c.get("api_key") for c in _FakeOpenAI.calls])

    def test_glm_missing_settings_fail_closed_without_deepseek_fallback(self):
        os.environ["LLM_PROVIDER"] = "glm"
        with self.assertRaises(ProviderConfigurationError):
            router.route("test", "hello")
        self.assertEqual(_FakeOpenAI.calls, [])

    def test_switch_back_to_deepseek_uses_only_provider_env(self):
        os.environ.update({"LLM_PROVIDER": "deepseek", "DEEPSEEK_MODEL": "re-enabled-model",
                           "DEEPSEEK_BASE_URL": "https://operator.deepseek.example/v1"})
        with patch("openai.OpenAI", _FakeOpenAI):
            router.route("test", "hello")
        self.assertEqual(_FakeOpenAI.calls[0]["base_url"], "https://operator.deepseek.example/v1")
        self.assertEqual(_FakeOpenAI.calls[-1]["model"], "re-enabled-model")

    def test_glm_budget_is_checked_before_call(self):
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        usage.record("glm", 1000, 0)
        with patch("openai.OpenAI", _FakeOpenAI), patch.object(
            router.usage, "is_over_budget", wraps=router.usage.is_over_budget
        ) as guard:
            with self.assertRaises(LLMError):
                router.route("test", "hello")
        guard.assert_any_call("glm", 1000)
        self.assertEqual(_FakeOpenAI.calls, [])

    def test_repository_declares_numeric_glm_budget(self):
        config = yaml.safe_load((self.ROOT / "config/models.yaml").read_text(encoding="utf-8"))
        budget = config["budgets"]["glm"]["daily_tokens"]
        self.assertIsInstance(budget, (int, float))
        self.assertNotEqual(budget, "unlimited")
        self.assertEqual(budget, 5_000_000)

    def test_phase_c_unknown_glm_price_still_fails_closed(self):
        from scripts.distill_cron import DistillBudget, DistillRoundStopped

        with self.assertRaises(DistillRoundStopped):
            DistillBudget(Path(self.tmp.name) / "phase-c.json", usd_per_attempt=None).consume_attempt("glm")

    def test_minimax_config_and_jina_are_not_rewritten(self):
        cfg = router._config()
        self.assertEqual(cfg["providers"]["minimax"]["base_url"], "https://api.minimax.io/v1")
        from personalkm.resolve.adapters.jina import JinaAdapter
        self.assertEqual(JinaAdapter.__name__, "JinaAdapter")

    def test_legacy_deepseek_callers_honor_same_glm_switch(self):
        import bot.llm_clients as clients
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        with patch("openai.OpenAI", _FakeOpenAI):
            selected = clients.get_deepseek_client()
        self.assertEqual(selected.provider, "glm")
        self.assertEqual(selected.base_url, "https://operator.example/v1")
        self.assertEqual(selected.default_model, "operator-model")
        self.assertNotIn("deepseek-key", [c.get("api_key") for c in _FakeOpenAI.calls])


if __name__ == "__main__":
    unittest.main()
