"""Integration guards that exercise the real router/cron wiring."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personalkm.llm import router
from personalkm.llm.base import Completion


class FakeProvider:
    def __init__(self, text="{\"summary\": \"ok\", \"key_facts\": []}", error=None):
        self.text, self.error, self.calls = text, error, 0

    def complete(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return Completion(self.text, "fake/model", 1, 1)


class PaymentRequired(Exception):
    status_code = 402


class PhaseCReviewerGuards(unittest.TestCase):
    def _config(self):
        return {
            "providers": {"a": {"kind": "fake"}, "b": {"kind": "fake"}},
            "budgets": {"a": {"daily_tokens": "unlimited"}, "b": {"daily_tokens": "unlimited"}},
            "defaults": {"max_retries": 2, "timeout_s": 1},
            "stages": {"guard": {"primary": "a/model", "fallback": ["b/model"], "json_only": True}},
        }

    def test_retry_attempt_callback_counts_each_unparseable_attempt(self):
        a, b = FakeProvider("not-json"), FakeProvider("not-json")
        counts = []
        with patch.object(router, "_config", return_value=self._config()), \
             patch.object(router, "_provider", side_effect=lambda name: {"a": a, "b": b}[name]), \
             patch.object(router.usage, "is_over_budget", return_value=False), \
             patch.object(router.alerts, "notify_llm_error"):
            with self.assertRaises(Exception):
                router.route("guard", "prompt", expect_json=True, attempt_callback=lambda name: counts.append(name))
        self.assertEqual(counts, ["a", "a", "b", "b"])

    def test_http_402_has_no_retry_or_fallback(self):
        a, b = FakeProvider(error=PaymentRequired("402")), FakeProvider()
        with patch.object(router, "_config", return_value=self._config()), \
             patch.object(router, "_provider", side_effect=lambda name: {"a": a, "b": b}[name]), \
             patch.object(router.usage, "is_over_budget", return_value=False):
            with self.assertRaises(Exception):
                router.route("guard", "prompt", expect_json=True)
        self.assertEqual(a.calls, 1)
        self.assertEqual(b.calls, 0)

    def test_run_distill_passes_callback_into_real_router(self):
        root = Path(tempfile.mkdtemp())
        page = root / "wiki" / "entities" / "x.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n" +
                        "\n".join(f"### C{i} (2026-07-0{i})" for i in range(1, 6)), encoding="utf-8")
        provider = FakeProvider()
        state = root / "outside-budget.json"
        with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), \
             patch.object(router, "_config", return_value={
                 "providers": {"a": {"kind": "fake"}},
                 "budgets": {"a": {"daily_tokens": "unlimited"}},
                 "defaults": {"max_retries": 2, "timeout_s": 1},
                 "stages": {"entity_distillation": {"primary": "a/model", "fallback": [], "json_only": True}},
             }), \
             patch.object(router, "_provider", return_value=provider), \
             patch.object(router.usage, "is_over_budget", return_value=False), \
             patch("personalkm.gitstate.ensure_clean_git_state", return_value=None), \
             patch("scripts.distill_cron.run_git"):
            from scripts.distill_cron import run_distill
            result = run_distill(root, limit=1, dry_run=True)
        self.assertEqual(result["status"], "success")
        self.assertEqual(json.loads(state.read_text())[next(iter(json.loads(state.read_text())))]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
