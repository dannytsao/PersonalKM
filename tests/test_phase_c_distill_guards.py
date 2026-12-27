"""Formal unittest guardrails for the Phase C cost controls."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from personalkm.propagate import distill


def _page(root: Path, name: str, captures: int = 5) -> Path:
    path = root / "wiki" / "entities" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"### Capture {i} (2026-07-0{i})" for i in range(1, captures + 1))
    path.write_text(f"---\ntitle: {name}\ncreated: 2026-06-01\n---\n\n{body}\n", encoding="utf-8")
    return path


class PhaseCDistillGuards(unittest.TestCase):
    def setUp(self):
        self._isolated = tempfile.TemporaryDirectory()
        self._budget_env = patch.dict(
            os.environ,
            {"PERSONALKM_PHASE_C_BUDGET_FILE": str(Path(self._isolated.name) / "budget.json")},
        )
        self._budget_env.start()
        self.addCleanup(self._budget_env.stop)
        self.addCleanup(self._isolated.cleanup)

    def test_hash_skips_second_day_without_new_source(self):
        with tempfile.TemporaryDirectory() as td:
            page = _page(Path(td), "same")
            first = distill.DistillationPreview(page, "same", True, "trigger", 5, "ok", [])
            self.assertTrue(distill.apply_distillation(page, first))
            second = distill.preview_distillation(page, call_llm=False)
            self.assertFalse(second.triggered)
            self.assertIn("unchanged", second.reason)

    def test_capture_added_outside_fold_triggers_again(self):
        with tempfile.TemporaryDirectory() as td:
            page = _page(Path(td), "same")
            first = distill.DistillationPreview(page, "same", True, "trigger", 5, "ok", [])
            self.assertTrue(distill.apply_distillation(page, first))
            page.write_text(page.read_text(encoding="utf-8") + "\n### New (2026-07-06)\nnew source\n", encoding="utf-8")
            second = distill.preview_distillation(page, call_llm=False)
            self.assertTrue(second.triggered)

    def test_shared_budget_is_capped_across_vaults(self):
        with tempfile.TemporaryDirectory() as td:
            from scripts.distill_cron import DistillBudget
            state = Path(td) / "shared.json"
            a = DistillBudget(state, round_limit=50)
            b = DistillBudget(state, round_limit=50)
            for i in range(50):
                (a if i % 2 else b).consume_attempt("deepseek")
            with self.assertRaises(RuntimeError):
                a.consume_attempt("deepseek")

    def test_ollama_attempt_does_not_consume_cloud_daily_budget(self):
        with tempfile.TemporaryDirectory() as td:
            from scripts.distill_cron import DistillBudget
            state = Path(td) / "shared.json"
            budget = DistillBudget(state, round_limit=100)
            for _ in range(50):
                budget.consume_attempt("ollama")
            budget.consume_attempt("deepseek")
            self.assertEqual(json.loads(state.read_text())[next(iter(json.loads(state.read_text())))]["attempts"], 1)

    def test_budget_resets_at_asia_taipei_midnight(self):
        with tempfile.TemporaryDirectory() as td:
            from scripts.distill_cron import DistillBudget
            state = Path(td) / "shared.json"
            now = [datetime(2026, 12, 23, 23, 59)]
            budget = DistillBudget(state, round_limit=100, now_fn=lambda: now[0])
            budget.consume_attempt("deepseek")
            now[0] = datetime(2026, 12, 24, 0, 0)
            budget.consume_attempt("deepseek")
            data = json.loads(state.read_text())
            self.assertEqual(sorted(data), ["2026-12-23", "2026-12-24"])

    def test_default_budget_path_is_outside_vault(self):
        from scripts.distill_cron import default_budget_path
        with patch.dict(os.environ, {}, clear=True), patch(
            "scripts.distill_cron.Path.home", return_value=Path("/fake/home")
        ):
            path = default_budget_path()
        self.assertNotIn("Personalkm-vault", str(path))
        self.assertIn("Library/Application Support/PersonalKM", str(path))
        self.assertEqual(path.name, "phase_c_distill_budget.json")

    def test_round_limiter_counts_retry_attempts_and_budget_state(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "budget.json"
            budget = __import__("scripts.distill_cron", fromlist=["DistillBudget"]).DistillBudget(state, round_limit=2)
            budget.consume_attempt()
            budget.consume_attempt()
            with self.assertRaises(RuntimeError):
                budget.consume_attempt()
            saved = json.loads(state.read_text())
            self.assertEqual(saved[next(iter(saved))]["attempts"], 2)

    def test_daily_budget_stops_at_half_dollar(self):
        with tempfile.TemporaryDirectory() as td:
            from scripts.distill_cron import DistillBudget
            budget = DistillBudget(Path(td) / "budget.json", round_limit=100)
            for _ in range(50):
                budget.consume_attempt()
            with self.assertRaises(RuntimeError):
                budget.consume_attempt()

    def test_fallback_attempt_uses_actual_provider_price_for_daily_cap(self):
        with tempfile.TemporaryDirectory() as td:
            from scripts.distill_cron import DistillBudget
            budget = DistillBudget(Path(td) / "budget.json", daily_usd=0.05, round_limit=50,
                                   usd_per_attempt=0.0)
            budget.consume_attempt("glm", usd_per_attempt=0.0)
            budget.consume_attempt("minimax", usd_per_attempt=0.05)
            with self.assertRaises(RuntimeError):
                budget.consume_attempt("minimax", usd_per_attempt=0.05)
            data = json.loads((Path(td) / "budget.json").read_text())
            self.assertEqual(data[next(iter(data))]["estimated_usd"], 0.05)

    def test_http_402_stops_before_next_candidate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _page(root, "a")
            _page(root, "b")
            calls = []

            class Payment(Exception):
                status_code = 402

            def fail_once(*args, **kwargs):
                calls.append(1)
                raise Payment("HTTP 402")

            with patch("personalkm.propagate.distill.route", side_effect=fail_once), \
                 patch("scripts.distill_cron.run_git"), \
                 patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
                from scripts.distill_cron import run_distill
                result = run_distill(root, limit=50, dry_run=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["exit_code"], 75)

    def test_limit_is_applied_before_llm_calls_for_2900_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for i in range(2900):
                _page(root, f"p{i}")
            calls = []
            fake = {"summary": "ok", "key_facts": []}
            with patch("personalkm.propagate.distill.route", side_effect=lambda *a, **k: (calls.append(a[1]) or fake)), \
                 patch("scripts.distill_cron.run_git"):
                from scripts.distill_cron import run_distill
                result = run_distill(root, limit=50, dry_run=True)
            self.assertEqual(len(calls), 50)
            self.assertEqual(result["status"], "success")

    def test_2900_legacy_pages_migrate_hash_without_llm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for i in range(2900):
                page = _page(root, f"old{i}")
                page.write_text(page.read_text(encoding="utf-8").replace(
                    "created: 2026-06-01", "created: 2026-06-01\nlast_distilled: 2026-12-20\ncaptures_count: 5"
                ), encoding="utf-8")
            with patch("personalkm.propagate.distill.route") as route:
                candidates = distill.scan_for_candidates(root / "wiki", call_llm=False, migrate_legacy=True)
            route.assert_not_called()
            self.assertEqual(candidates, [])

    def test_second_run_has_no_new_calls_after_successful_write(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _page(root, "repeat")
            calls = []
            with patch("personalkm.propagate.distill.route", side_effect=lambda *a, **k: (calls.append(1) or {"summary": "ok", "key_facts": []})), \
                 patch("scripts.distill_cron.run_git"), \
                 patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
                from scripts.distill_cron import run_distill
                first = run_distill(root, limit=50, dry_run=False)
                count_after_first = len(calls)
                second = run_distill(root, limit=50, dry_run=False)
            self.assertEqual(first["pages_distilled"], 1)
            self.assertEqual(second["pages_distilled"], 0)
            self.assertEqual(len(calls), count_after_first)


if __name__ == "__main__":
    unittest.main()
