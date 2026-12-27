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
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"summary": "ok", "key_facts": []}'))],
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

    def test_invalid_provider_fails_closed_in_router_and_legacy_clients(self):
        import bot.llm_clients as clients

        os.environ["LLM_PROVIDER"] = "glm4"
        with self.assertRaises(ProviderConfigurationError):
            router.route("test", "hello")
        with self.assertRaises(RuntimeError):
            clients.get_deepseek_client()
        with self.assertRaises(RuntimeError):
            clients.get_default_client()

    def test_default_client_glm_mode_wins_over_other_provider_envs(self):
        import bot.llm_clients as clients

        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model",
                           "OPENAI_BASE_URL": "https://openai.example/v1", "OPENAI_API_KEY": "openai-key",
                           "DEEPSEEK_API_KEY": "deepseek-key"})
        with patch("openai.OpenAI", _FakeOpenAI):
            selected, info = clients.get_default_client()
        self.assertEqual(info.provider, "glm")
        self.assertEqual(selected.default_model, "operator-model")
        self.assertEqual(selected.base_url, "https://operator.example/v1")
        self.assertEqual(_FakeOpenAI.calls[0]["api_key"], "glm-key")

    def test_legacy_glm_missing_each_setting_fails_without_openai_or_deepseek(self):
        import bot.llm_clients as clients

        for missing in ("GLM_API_KEY", "GLM_BASE_URL", "GLM_MODEL"):
            env = {"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                   "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model",
                   "DEEPSEEK_API_KEY": "deepseek-key"}
            env.pop(missing)
            with patch.dict(os.environ, env, clear=True):
                _FakeOpenAI.calls = []
                with patch("openai.OpenAI", _FakeOpenAI):
                    with self.assertRaises(RuntimeError):
                        clients.get_deepseek_client()
                    with self.assertRaises(RuntimeError):
                        clients.get_default_client()
                self.assertEqual(_FakeOpenAI.calls, [])

    def test_glm_whitespace_settings_are_missing(self):
        import bot.llm_clients as clients

        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "   ",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        with self.assertRaises(ProviderConfigurationError):
            router.route("test", "hello")
        with self.assertRaises(RuntimeError):
            clients.get_deepseek_client()

    def test_phase_c_unpriced_glm_stops_before_any_openai_call(self):
        from scripts.distill_cron import run_distill

        vault = Path(self.tmp.name) / "vault"
        page = vault / "wiki" / "entities" / "x.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n" +
                        "\n".join(f"### C{i} (2026-07-0{i})" for i in range(1, 6)), encoding="utf-8")
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model",
                           "PERSONALKM_PHASE_C_BUDGET_FILE": str(Path(self.tmp.name) / "budget.json")})
        with patch("openai.OpenAI", _FakeOpenAI), patch("scripts.distill_cron.run_git"), \
             patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
            result = run_distill(vault, limit=5, dry_run=False)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["exit_code"], 75)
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
        self.assertEqual(budget, 1_000_000)

    def _use_repository_config(self):
        router.CONFIG_PATH = self.ROOT / "config" / "models.yaml"
        router._config.cache_clear()
        router._provider.cache_clear()

    def test_repository_declares_verified_free_glm_attempt_price(self):
        original = router.CONFIG_PATH
        try:
            self._use_repository_config()
            self.assertEqual(router.configured_attempt_price("glm"), 0.0)
        finally:
            router.CONFIG_PATH = original
            router._config.cache_clear()

    def test_phase_c_free_glm_attempt_is_recorded_without_unknown_price_stop(self):
        from scripts.distill_cron import run_distill

        vault = Path(self.tmp.name) / "vault"
        page = vault / "wiki" / "entities" / "x.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n" +
                        "\n".join(f"### C{i} (2026-07-0{i})" for i in range(1, 6)), encoding="utf-8")
        state = Path(self.tmp.name) / "budget.json"
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "dummy-key",
                           "GLM_BASE_URL": "https://dummy.example/v1", "GLM_MODEL": "dummy-model",
                           "PERSONALKM_PHASE_C_BUDGET_FILE": str(state)})
        original = router.CONFIG_PATH
        try:
            self._use_repository_config()
            with patch("openai.OpenAI", _FakeOpenAI), patch("scripts.distill_cron.run_git"), \
                 patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
                result = run_distill(vault, limit=1, dry_run=False)
            self.assertNotEqual((result["status"], result["exit_code"]), ("stopped", 75))
            self.assertEqual(sum("model" in call for call in _FakeOpenAI.calls), 1)
            saved = yaml.safe_load(state.read_text(encoding="utf-8"))
            day = next(iter(saved))
            self.assertEqual(saved[day]["attempts"], 1)
            self.assertEqual(saved[day]["estimated_usd"], 0)
        finally:
            router.CONFIG_PATH = original
            router._config.cache_clear()
            router._provider.cache_clear()

    def test_phase_c_round_limit_still_binds_at_free_glm_price(self):
        from scripts.distill_cron import DistillBudget, run_distill

        vault = Path(self.tmp.name) / "vault"
        for index in range(3):
            page = vault / "wiki" / "entities" / f"x{index}.md"
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n" +
                            "\n".join(f"### C{i} (2026-07-0{i})" for i in range(1, 6)), encoding="utf-8")
        state = Path(self.tmp.name) / "budget.json"
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "dummy-key",
                           "GLM_BASE_URL": "https://dummy.example/v1", "GLM_MODEL": "dummy-model",
                           "PERSONALKM_PHASE_C_BUDGET_FILE": str(state)})
        original = router.CONFIG_PATH
        try:
            self._use_repository_config()
            real_budget = DistillBudget
            with patch("scripts.distill_cron.DistillBudget",
                       side_effect=lambda path, **kwargs: real_budget(path, round_limit=2, **kwargs)), \
                 patch("openai.OpenAI", _FakeOpenAI), patch("scripts.distill_cron.run_git"), \
                 patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
                result = run_distill(vault, limit=0, dry_run=False)
            self.assertEqual(result["status"], "stopped")
            self.assertIn("round attempt limit reached (2)", result["message"])
            self.assertEqual(sum("model" in call for call in _FakeOpenAI.calls), 2)
        finally:
            router.CONFIG_PATH = original
            router._config.cache_clear()
            router._provider.cache_clear()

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

    def test_glm_entity_distillation_skips_paid_minimax_fallback(self):
        class FailingProvider:
            def __init__(self):
                self.calls = 0
            def complete(self, *args, **kwargs):
                self.calls += 1
                raise LLMError("synthetic failure")

        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        config = self._config_with_stage("entity_distillation", {
            "primary": "deepseek/legacy-model",
            "fallback": ["minimax/paid-model"], "json_only": True,
            "fallback_provider_policy": {"glm": "free_only"},
        })
        providers = {"glm": FailingProvider(), "minimax": FailingProvider()}
        with patch.object(router, "_config", return_value=config), \
             patch.object(router, "_provider", side_effect=lambda name: providers[name]), \
             patch.object(router.usage, "is_over_budget", return_value=False), \
             patch.object(router.alerts, "notify_llm_error"):
            with self.assertRaises(LLMError):
                router.route("entity_distillation", "hello", expect_json=True)
            self.assertTrue(router._candidate_allowed("entity_distillation", "minimax/paid-model", "glm") is False)
            self.assertEqual(providers["minimax"].calls, 0)

    def _config_with_stage(self, name, stage):
        cfg = router._config()
        return {**cfg, "stages": {**cfg["stages"], name: stage}}

    def test_glm_request_uses_configured_thinking_disable_and_token_override(self):
        self._use_repository_config()
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        with patch("openai.OpenAI", _FakeOpenAI):
            router.route("entity_distillation", "hello", expect_json=True)
        call = next(c for c in _FakeOpenAI.calls if c.get("model") == "operator-model")
        self.assertEqual(call["max_tokens"], 12000)
        self.assertEqual(call["extra_body"], {"thinking": {"type": "disabled"}})

    def test_glm_stage_default_tokens_used_when_provider_override_missing(self):
        cfg = self._config_with_stage("test", {"primary": "deepseek/legacy-model", "fallback": [], "max_output_tokens": 321})
        cfg["providers"] = {**cfg["providers"], "glm": {**cfg["providers"]["glm"]}}
        cfg["providers"]["glm"].pop("max_output_tokens", None)
        cfg["providers"]["glm"].pop("extra_body", None)
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        with patch.object(router, "_config", return_value=cfg), patch("openai.OpenAI", _FakeOpenAI):
            router.route("test", "hello")
        call = next(c for c in _FakeOpenAI.calls if c.get("model") == "operator-model")
        self.assertEqual(call["max_tokens"], 321)
        self.assertNotIn("extra_body", call)

    def test_phase_c_callback_charges_fallback_provider_price(self):
        from scripts.distill_cron import run_distill

        self._use_repository_config()
        vault = Path(self.tmp.name) / "vault"
        page = vault / "wiki" / "entities" / "x.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n" +
                        "\n".join(f"### C{i} (2026-07-0{i})" for i in range(1, 6)), encoding="utf-8")
        state = Path(self.tmp.name) / "budget.json"
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model",
                           "PERSONALKM_PHASE_C_BUDGET_FILE": str(state)})
        def fake_route(*args, **kwargs):
            kwargs["attempt_callback"]("minimax")
            return {"summary": "ok", "key_facts": []}
        with patch("personalkm.propagate.distill.route", side_effect=fake_route), \
             patch("scripts.distill_cron.run_git"), \
             patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
            result = run_distill(vault, limit=1, dry_run=True)
        self.assertEqual(result["status"], "success")
        saved = yaml.safe_load(state.read_text(encoding="utf-8"))
        self.assertEqual(saved[next(iter(saved))]["estimated_usd"], 0.01)

    def test_repository_policy_blocks_paid_minimax_but_allows_ollama_in_glm_mode(self):
        self._use_repository_config()
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        class Fake:
            def __init__(self, text=None): self.calls, self.text = 0, text
            def complete(self, *args, **kwargs):
                self.calls += 1
                if self.text is None: raise LLMError("synthetic failure")
                from personalkm.llm.base import Completion
                return Completion(self.text, "fake/model", 1, 1)
        glm, minimax = Fake(), Fake()
        ollama = Fake('{"summary":"ok","key_facts":[]}')
        providers = {"glm": glm, "minimax": minimax, "ollama": ollama}
        with patch.object(router, "_provider", side_effect=lambda name: providers[name]), \
             patch.object(router.usage, "is_over_budget", return_value=False), \
             patch.object(router.alerts, "notify_llm_error"):
            result = router.route("entity_distillation", "hello", expect_json=True)
        self.assertEqual(result["summary"], "ok")
        self.assertEqual(minimax.calls, 0)
        self.assertEqual(ollama.calls, 1)

    def test_repository_deepseek_mode_still_reaches_minimax_fallback(self):
        self._use_repository_config()
        os.environ.update({"LLM_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "deepseek-key",
                           "DEEPSEEK_MODEL": "operator-model"})
        class Fake:
            def __init__(self, text=None): self.calls, self.text = 0, text
            def complete(self, *args, **kwargs):
                self.calls += 1
                if self.text is None: raise LLMError("synthetic failure")
                from personalkm.llm.base import Completion
                return Completion(self.text, "fake/model", 1, 1)
        deepseek, minimax = Fake(), Fake('{"summary":"ok","key_facts":[]}')
        with patch.object(router, "_provider", side_effect=lambda name: {"deepseek": deepseek, "minimax": minimax}[name]), \
             patch.object(router.usage, "is_over_budget", return_value=False):
            result = router.route("entity_distillation", "hello", expect_json=True)
        self.assertEqual(result["summary"], "ok")
        self.assertEqual(minimax.calls, 1)

    def test_unpriced_fallback_stops_phase_c_with_exit_75(self):
        from scripts.distill_cron import run_distill
        self._use_repository_config()
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model"})
        vault = Path(self.tmp.name) / "vault"
        page = vault / "wiki" / "entities" / "x.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n" +
                        "\n".join(f"### C{i} (2026-07-0{i})" for i in range(1, 6)), encoding="utf-8")
        state = Path(self.tmp.name) / "budget.json"
        os.environ["PERSONALKM_PHASE_C_BUDGET_FILE"] = str(state)
        def fake_route(*args, **kwargs):
            kwargs["attempt_callback"]("openai")
            return {"summary": "never", "key_facts": []}
        with patch("personalkm.propagate.distill.route", side_effect=fake_route), \
             patch("scripts.distill_cron.run_git"), \
             patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
            result = run_distill(vault, limit=1, dry_run=True)
        self.assertEqual(result["exit_code"], 75)

    def test_stage_scoped_glm_token_override_preserves_other_caps(self):
        self._use_repository_config()
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_API_KEY": "glm-key",
                           "GLM_BASE_URL": "https://operator.example/v1", "GLM_MODEL": "operator-model",
                           "MINIMAX_API_KEY": "minimax-key"})
        with patch("openai.OpenAI", _FakeOpenAI):
            router.route("capture_summary", "hello")
            capture_call = _FakeOpenAI.calls[-1]
            router.route("query_answer", "hello")
            query_call = _FakeOpenAI.calls[-1]
        self.assertEqual(capture_call["max_tokens"], 1000)
        self.assertEqual(query_call["max_tokens"], 1500)
        os.environ["LLM_PROVIDER"] = "deepseek"
        with patch("openai.OpenAI", _FakeOpenAI):
            router.route("entity_distillation", "hello", expect_json=True)
        self.assertEqual(_FakeOpenAI.calls[-1]["max_tokens"], 4000)


if __name__ == "__main__":
    unittest.main()
