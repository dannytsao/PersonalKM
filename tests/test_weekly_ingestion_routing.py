"""Formal offline contracts for weekly-ingestion provider routing."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from personalkm.llm import router
from personalkm.llm.base import Completion, LLMError, parse_json_strict


class _Provider:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def complete(self, model, prompt, **kwargs):
        self.calls += 1
        response = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(response, BaseException):
            raise response
        return Completion(response, f"fake/{model}", 1, 1)


class _HTTPError(RuntimeError):
    def __init__(self, status_code, *, headers=None, message="synthetic"):
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})


class WeeklyIngestionRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Path(self.tmp.name) / "models.yaml"
        self.config.write_text(
            """providers:
  deepseek: {kind: openai_compat, model_env: DEEPSEEK_MODEL, api_key_env: DEEPSEEK_API_KEY}
  glm: {kind: openai_compat, model_env: GLM_MODEL, api_key_env: GLM_API_KEY, required_env: [GLM_MODEL, GLM_API_KEY]}
  ollama: {kind: ollama, local_only: true}
  minimax: {kind: openai_compat, api_key_env: MINIMAX_API_KEY}
budgets:
  deepseek: {daily_tokens: unlimited}
  glm: {daily_tokens: unlimited}
  ollama: {daily_tokens: unlimited}
  minimax: {daily_tokens: unlimited}
defaults: {max_retries: 2, timeout_s: 1}
stages:
  test: {primary: ollama/qwen, fallback: [minimax/fallback], max_output_tokens: 10}
  entity_extraction: {primary: deepseek/deepseek-flash, fallback: [ollama/qwen], max_output_tokens: 10, json_only: true}
""",
            encoding="utf-8",
        )
        self.old_config = router.CONFIG_PATH
        router.CONFIG_PATH = self.config
        router._config.cache_clear()
        router._provider.cache_clear()
        self.env = patch.dict(os.environ, {"LLM_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "key"}, clear=True)
        self.env.start()

    def tearDown(self):
        router.CONFIG_PATH = self.old_config
        router._config.cache_clear()
        router._provider.cache_clear()
        self.env.stop()
        self.tmp.cleanup()

    def _route_with(self, providers, stage="test", **kwargs):
        with patch.object(router, "_provider", side_effect=lambda name: providers[name]), \
             patch.object(router.usage, "is_over_budget", return_value=False), \
             patch.object(router.usage, "record"):
            return router.route(stage, "prompt", **kwargs)

    def _repository_config(self):
        path = Path(__file__).resolve().parents[1] / "config" / "models.yaml"
        router.CONFIG_PATH = path
        router._config.cache_clear()
        router._provider.cache_clear()

    def test_render_and_opt_out_skip_ollama_but_mac_tries_it(self):
        ollama, fallback = _Provider('{"ok": true}'), _Provider('{"fallback": true}')
        os.environ["RENDER"] = "true"
        self._route_with({"ollama": ollama, "minimax": fallback})
        self.assertEqual(ollama.calls, 0)
        self.assertEqual(fallback.calls, 1)

        del os.environ["RENDER"]
        ollama, fallback = _Provider('{"ok": true}'), _Provider('{"fallback": true}')
        self._route_with({"ollama": ollama, "minimax": fallback})
        self.assertEqual(ollama.calls, 1)
        self.assertEqual(fallback.calls, 0)

        os.environ[router.LOCAL_PROVIDER_OPTOUT_ENV] = "1"
        ollama, fallback = _Provider('{"ok": true}'), _Provider('{"fallback": true}')
        self._route_with({"ollama": ollama, "minimax": fallback})
        self.assertEqual(ollama.calls, 0)

    def test_glm_mode_entity_extraction_calls_glm_first(self):
        os.environ.update({"LLM_PROVIDER": "glm", "GLM_MODEL": "glm-model", "GLM_API_KEY": "key"})
        glm, ollama = _Provider('{"ok": true}'), _Provider('{"wrong": true}')
        result = self._route_with({"glm": glm, "ollama": ollama}, stage="entity_extraction", expect_json=True)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(glm.calls, 1)
        self.assertEqual(ollama.calls, 0)

    def test_repository_config_render_skips_ollama(self):
        self._repository_config()
        os.environ["RENDER"] = "true"
        ollama, fallback = _Provider('{"wrong": true}'), _Provider('{"ok": true}')
        result = self._route_with(
            {"ollama": ollama, "minimax": fallback}, stage="wikilink_analysis"
        )
        self.assertEqual(result.text, '{"ok": true}')
        self.assertEqual(ollama.calls, 0)
        self.assertEqual(fallback.calls, 1)

    def test_repository_config_glm_and_deepseek_entity_extraction_primaries(self):
        self._repository_config()
        os.environ.update({
            "LLM_PROVIDER": "glm", "GLM_MODEL": "glm-model", "GLM_API_KEY": "key",
            "GLM_BASE_URL": "https://operator.example/v1",
        })
        glm = _Provider('{"ok": true}')
        result = self._route_with({"glm": glm}, stage="entity_extraction", expect_json=True)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(glm.calls, 1)

        os.environ.update({"LLM_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "key"})
        deepseek = _Provider('{"ok": true}')
        result = self._route_with({"deepseek": deepseek}, stage="entity_extraction", expect_json=True)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(deepseek.calls, 1)

    def test_json_parser_strips_think_and_fences_but_rejects_garbage(self):
        self.assertEqual(
            parse_json_strict('<think>{"internal": "reasoning"}</think>\n{"ok": true}'),
            {"ok": True},
        )
        self.assertEqual(parse_json_strict('```json\n{"ok": true}\n```'), {"ok": True})
        with self.assertRaises(LLMError):
            parse_json_strict("not json at all")
        for leaked in (
            '<think>Let me output {"leaked_draft": true} wait truncated',
            '<think>first</think><think>{"leaked_draft": true}</think>{"ok": true}',
        ):
            with self.assertRaises(LLMError):
                parse_json_strict(leaked)

    def test_rate_limit_retries_with_increasing_delays_and_charges_attempts(self):
        provider = _Provider(_HTTPError(429), _HTTPError(429), '{"ok": true}')
        charged = []
        with patch("personalkm.llm.router.time.sleep") as sleep, patch("personalkm.llm.router.random.uniform", return_value=0):
            result = self._route_with({"ollama": provider}, attempt_callback=charged.append)
        self.assertEqual(result.text, '{"ok": true}')
        self.assertEqual(sleep.call_args_list[0].args, (2.0,))
        self.assertEqual(sleep.call_args_list[1].args, (4.0,))
        self.assertEqual(provider.calls, 3)
        self.assertEqual(charged, ["ollama"] * 3)

    def test_retry_after_is_honored(self):
        provider = _Provider(_HTTPError(429, headers={"Retry-After": "7"}), '{"ok": true}')
        with patch("personalkm.llm.router.time.sleep") as sleep:
            self._route_with({"ollama": provider})
        sleep.assert_called_once_with(7.0)

    def test_retry_after_nonfinite_uses_computed_backoff(self):
        provider = _Provider(_HTTPError(429, headers={"Retry-After": "nan"}), '{"ok": true}')
        with patch("personalkm.llm.router.time.sleep") as sleep, patch(
            "personalkm.llm.router.random.uniform", return_value=0
        ):
            self._route_with({"ollama": provider})
        sleep.assert_called_once_with(2.0)

    def test_boolean_local_provider_flags_and_string_rate_code(self):
        os.environ["RENDER"] = "true"
        self.assertFalse(router._local_provider_allowed("ollama", {"local_only": True}))
        for value in ("", "0", "false", "no", "off"):
            os.environ["RENDER"] = value
            self.assertTrue(router._local_provider_allowed("ollama", {"local_only": True}))
        os.environ["RENDER"] = "true"
        self.assertTrue(router._local_provider_allowed("other", {"local_only": False}))
        self.assertTrue(router._is_rate_limited(SimpleNamespace(code="1305")))
        self.assertFalse(router._is_rate_limited(RuntimeError("13050 and 429")))

    def test_normal_failures_get_max_retries_after_rate_limit(self):
        provider = _Provider(_HTTPError(429), LLMError("bad json"), LLMError("bad json"), '{"ok": true}')
        with patch("personalkm.llm.router.time.sleep"), patch(
            "personalkm.llm.router.random.uniform", return_value=0
        ):
            with self.assertRaises(LLMError):
                self._route_with({"ollama": provider, "minimax": _Provider(LLMError("fallback"))})
        self.assertEqual(provider.calls, 3)

    def test_rate_limit_exhaustion_falls_through_and_non429_does_not_backoff(self):
        first = _Provider(_HTTPError(429), _HTTPError(429), _HTTPError(429))
        fallback = _Provider('{"ok": true}')
        with patch("personalkm.llm.router.time.sleep") as sleep:
            self._route_with({"ollama": first, "minimax": fallback})
        self.assertEqual(first.calls, 3)
        self.assertEqual(fallback.calls, 1)
        self.assertEqual(sleep.call_count, 2)

        failing = _Provider(_HTTPError(500), _HTTPError(500))
        with patch("personalkm.llm.router.time.sleep") as sleep:
            fallback = _Provider('{"ok": true}')
            self._route_with({"ollama": failing, "minimax": fallback}, stage="test")
        self.assertEqual(sleep.call_count, 0)
        self.assertEqual(failing.calls, 2)
        self.assertEqual(fallback.calls, 1)

    def test_callback_round_limit_stops_before_an_extra_provider_call(self):
        provider = _Provider(_HTTPError(429), _HTTPError(429), '{"ok": true}')
        charged = []

        def charge(name):
            charged.append(name)
            if len(charged) > 2:
                raise RuntimeError("round limit")

        with patch("personalkm.llm.router.time.sleep"):
            with self.assertRaises(RuntimeError):
                self._route_with({"ollama": provider}, attempt_callback=charge)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(charged), 3)


if __name__ == "__main__":
    unittest.main()
