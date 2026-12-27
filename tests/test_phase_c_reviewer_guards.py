"""Integration guards that exercise the real router/cron wiring."""
import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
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
    def setUp(self):
        self._isolated = tempfile.TemporaryDirectory()
        self._budget_env = patch.dict(
            os.environ,
            {"PERSONALKM_PHASE_C_BUDGET_FILE": str(Path(self._isolated.name) / "budget.json")},
        )
        self._budget_env.start()
        self.addCleanup(self._budget_env.stop)
        self.addCleanup(self._isolated.cleanup)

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

    def test_corrupt_budget_states_fail_closed_without_llm(self):
        from scripts.distill_cron import run_distill
        for payload in ("{broken", "[]"):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                page = root / "wiki" / "entities" / "x.md"
                page.parent.mkdir(parents=True)
                page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n### C (2026-07-01)\n", encoding="utf-8")
                state = root / "budget.json"
                state.write_text(payload, encoding="utf-8")
                with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), patch("personalkm.propagate.distill.route") as route, patch("personalkm.gitstate.ensure_clean_git_state", return_value=None), patch("scripts.distill_cron.run_git"):
                    result = run_distill(root, limit=1, dry_run=True)
                self.assertEqual(result["status"], "stopped")
                route.assert_not_called()
                self.assertEqual(state.read_text(), payload)

    def test_corrupt_sidecar_states_fail_closed_without_llm(self):
        from scripts.distill_cron import run_distill
        for payload in ("{broken", "[]"):
            with tempfile.TemporaryDirectory() as td:
                root, state = Path(td) / "vault", Path(td) / "state" / "budget.json"
                page = root / "wiki" / "entities" / "x.md"
                page.parent.mkdir(parents=True)
                page.write_text("---\ntitle: X\ncreated: 2026-01-01\n---\n\n### C (2026-07-01)\n", encoding="utf-8")
                state.parent.mkdir(parents=True)
                sidecar = state.with_name("phase_c_distill_sidecar.json")
                sidecar.write_text(payload, encoding="utf-8")
                with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), patch("personalkm.propagate.distill.route") as route, patch("personalkm.gitstate.ensure_clean_git_state", return_value=None), patch("scripts.distill_cron.run_git"):
                    result = run_distill(root, limit=1, dry_run=False)
                self.assertEqual(result["exit_code"], 75)
                route.assert_not_called()
                self.assertEqual(sidecar.read_text(), payload)
        with tempfile.TemporaryDirectory() as td:
            from scripts.distill_cron import LegacySidecar
            root, state = Path(td) / "vault", Path(td) / "state" / "budget.json"
            page = root / "wiki" / "entities" / "x.md"
            page.parent.mkdir(parents=True)
            page.write_text("---\ntitle: X\ncreated: 2026-01-01\nlast_distilled: 2026-12-20\ncaptures_count: 1\n---\n\n### C (2026-07-01)\n", encoding="utf-8")
            state.parent.mkdir(parents=True)
            sidecar = LegacySidecar(state.with_name("phase_c_distill_sidecar.json"))
            sidecar.path.write_text(json.dumps({sidecar.key(page, root): []}), encoding="utf-8")
            with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), patch("personalkm.propagate.distill.route") as route, patch("personalkm.gitstate.ensure_clean_git_state", return_value=None), patch("scripts.distill_cron.run_git"):
                result = run_distill(root, limit=1, dry_run=False)
            self.assertEqual(result["exit_code"], 75)
            route.assert_not_called()

    def test_empty_and_missing_budget_are_valid_and_created_0600(self):
        from scripts.distill_cron import DistillBudget
        with tempfile.TemporaryDirectory() as td:
            for existing in (False, True):
                state = Path(td) / ("empty.json" if existing else "missing.json")
                if existing:
                    state.write_text("", encoding="utf-8")
                DistillBudget(state).consume_attempt("deepseek")
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)

    def test_locked_concurrent_updates_preserve_exact_count(self):
        from scripts.distill_cron import DistillBudget
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "budget.json"
            def consume(_):
                DistillBudget(state, round_limit=100).consume_attempt("deepseek")
            with ThreadPoolExecutor(max_workers=10) as pool:
                list(pool.map(consume, range(20)))
            data = json.loads(state.read_text())
            self.assertEqual(data[next(iter(data))]["attempts"], 20)

    def test_sidecar_atomic_write_preserves_original_on_replace_failure(self):
        from scripts.distill_cron import LegacySidecar
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sidecar.json"
            path.write_text('{"old": 1}', encoding="utf-8")
            sidecar = LegacySidecar(path)
            sidecar.data = {"new": 2}
            with patch("scripts.distill_cron.os.replace", side_effect=OSError("injected")):
                with self.assertRaises(OSError):
                    sidecar.save()
            self.assertEqual(path.read_text(encoding="utf-8"), '{"old": 1}')

    def test_sidecar_is_external_and_0600(self):
        from scripts.distill_cron import run_distill
        with tempfile.TemporaryDirectory() as td:
            root, state = Path(td) / "vault", Path(td) / "state" / "budget.json"
            page = root / "wiki" / "entities" / "old.md"
            page.parent.mkdir(parents=True)
            page.write_text("---\ntitle: Old\ncreated: 2026-01-01\nlast_distilled: 2026-12-20\ncaptures_count: 1\n---\n\n### C (2026-07-01)\n", encoding="utf-8")
            with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), patch("scripts.distill_cron.run_git"), patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
                result = run_distill(root, limit=1, dry_run=False)
            sidecar = state.with_name("phase_c_distill_sidecar.json")
            self.assertEqual(result["pages_distilled"], 0)
            self.assertTrue(sidecar.exists())
            self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)
            self.assertFalse(sidecar.is_relative_to(root))

    def test_same_relative_page_in_two_vaults_has_distinct_sidecar_keys(self):
        from scripts.distill_cron import LegacySidecar
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a, b = root / "a", root / "b"
            sidecar = LegacySidecar(root / "sidecar.json")
            key_a = sidecar.key(a / "wiki/entities/x.md", a)
            key_b = sidecar.key(b / "wiki/entities/x.md", b)
            self.assertNotEqual(key_a, key_b)

    def test_legacy_changed_page_is_distilled_once_then_hash_skips(self):
        from scripts.distill_cron import run_distill
        with tempfile.TemporaryDirectory() as td:
            root, state = Path(td) / "vault", Path(td) / "state" / "budget.json"
            page = root / "wiki" / "entities" / "old.md"
            page.parent.mkdir(parents=True)
            page.write_text("---\ntitle: Old\ncreated: 2026-01-01\nlast_distilled: 2026-12-20\ncaptures_count: 1\n---\n\n### C (2026-07-01)\nold\n", encoding="utf-8")
            with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), patch("scripts.distill_cron.run_git"), patch("personalkm.gitstate.ensure_clean_git_state", return_value=None):
                run_distill(root, limit=1, dry_run=False)
                page.write_text(page.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")
                with patch("personalkm.propagate.distill.route", return_value={"summary": "new", "key_facts": []}) as route:
                    result = run_distill(root, limit=1, dry_run=False)
                    self.assertEqual(route.call_count, 1)
                self.assertEqual(result["pages_distilled"], 1)
                self.assertIn("distill_source_hash:", page.read_text(encoding="utf-8"))
                with patch("personalkm.propagate.distill.route") as route:
                    run_distill(root, limit=1, dry_run=False)
                    route.assert_not_called()

    def test_distilled_page_skips_then_new_capture_reselects(self):
        from scripts.distill_cron import run_distill
        with tempfile.TemporaryDirectory() as td:
            root, state = Path(td) / "vault", Path(td) / "state" / "budget.json"
            page = root / "wiki" / "entities" / "x.md"
            page.parent.mkdir(parents=True)
            page.write_text(
                "---\ntitle: X\ncreated: 2026-12-01\n---\n\n"
                + "\n".join(f"### C{i} (2026-12-0{i})" for i in range(1, 6)),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), \
                 patch("scripts.distill_cron.run_git"), \
                 patch("personalkm.gitstate.ensure_clean_git_state", return_value=None), \
                 patch("personalkm.propagate.distill.route", return_value={"summary": "ok", "key_facts": []}) as route:
                first = run_distill(root, limit=1, dry_run=False)
                second = run_distill(root, limit=1, dry_run=False)
                page.write_text(page.read_text(encoding="utf-8") + "\n### C6 (2026-12-27)\n", encoding="utf-8")
                third = run_distill(root, limit=1, dry_run=False)
                fourth = run_distill(root, limit=1, dry_run=False)
            self.assertEqual(first["pages_distilled"], 1)
            self.assertEqual(second["pages_distilled"], 0)
            self.assertEqual(third["pages_distilled"], 1)
            self.assertEqual(fourth["pages_distilled"], 0)
            self.assertEqual(route.call_count, 2)

    def test_fold_hash_ignores_wrapper_newlines_and_nested_fold(self):
        from personalkm.propagate.distill import check_trigger, distillation_source_hash, _parse_frontmatter
        source = "## Capture (2026-12-01)\n\nbody"
        folded = (
            "\n## 濃縮摘要（2026-12-27）\n\nsummary\n\n- fact (2026-12-01)\n\n"
            "<details>\n<summary>原始 Captures</summary>\n\n"
            + source
            + "\n\n</details>\n\n### New (2026-12-27)\nnew"
        )
        expected_source = source + "\n### New (2026-12-27)\nnew"
        self.assertEqual(distillation_source_hash(expected_source), distillation_source_hash(folded))
        fm, folded_body = _parse_frontmatter("---\ndistill_source_hash: " + distillation_source_hash(expected_source) + "\n---\n" + folded)
        self.assertFalse(check_trigger(fm, folded_body).should_trigger)

    def test_nested_fold_depths_unwrap_and_apply_keeps_one_fold(self):
        from personalkm.propagate.distill import DistillationPreview, apply_distillation, distillation_source_hash
        source = "BEFORE SUMMARY\n\n### Original (2026-12-01)\nkeep-me"
        body = source
        for depth in range(3):
            body = f"## 濃縮摘要（2026-12-27）\n\nsummary-{depth}\n\n<details>\n<summary>x</summary>\n\n{body}\n\n</details>"
        self.assertEqual(distillation_source_hash(source), distillation_source_hash(body))
        for depth in range(5):
            body = f"## 濃縮摘要（2026-12-27）\n\nsummary-{depth}\n\n<details>\n<summary>x</summary>\n\n{body}\n\n</details>"
        self.assertEqual(distillation_source_hash(source), distillation_source_hash(body))

        with tempfile.TemporaryDirectory() as td:
            page = Path(td) / "nested.md"
            page.write_text("---\ntitle: Nested\ncreated: 2026-12-01\n---\n\n" + body, encoding="utf-8")
            preview = DistillationPreview(page, "Nested", True, "test", 1, proposed_summary="new")
            self.assertTrue(apply_distillation(page, preview))
            written = page.read_text(encoding="utf-8")
            self.assertEqual(written.count("<details>"), 1)
            self.assertIn("BEFORE SUMMARY", written)
            self.assertIn("keep-me", written)

    def test_prefix_before_generated_summary_is_hashed(self):
        from personalkm.propagate.distill import distillation_source_hash
        body = "prefix-edit\n\n## 濃縮摘要（2026-12-27）\n\nsummary\n\n<details>\n<summary>x</summary>\n\nsource\n\n</details>"
        changed = body.replace("prefix-edit", "different-prefix")
        self.assertNotEqual(distillation_source_hash(body), distillation_source_hash(changed))

    def test_orphan_closings_are_dropped_without_losing_text(self):
        from personalkm.propagate.distill import check_trigger, distillation_source_hash
        body = "## 濃縮摘要（2026-12-27）\n\nsummary\n\n<details>\n<summary>原始 Captures</summary>\n\nOPEN\n</details>\n</details>\nTEXT"
        source = "OPEN\nTEXT"
        self.assertEqual(distillation_source_hash(body), distillation_source_hash(source))
        self.assertFalse(check_trigger({"distill_source_hash": distillation_source_hash(source)}, body).should_trigger)

    def test_user_fold_and_later_generated_fold_are_distinguished(self):
        from personalkm.propagate.distill import distillation_source_hash
        body = (
            "<details>\n<summary>LABEL</summary>\nUSER\n</details>\n"
            "## 濃縮摘要（2026-12-27）\n\nsummary\n\n"
            "<details>\n<summary>原始 Captures (x)</summary>\n\nSOURCE\n</details>"
        )
        source = "<details>\n<summary>LABEL</summary>\nUSER\n</details>\nSOURCE"
        self.assertEqual(distillation_source_hash(body), distillation_source_hash(source))

    def test_nested_summary_does_not_strip_outer_text(self):
        from personalkm.propagate.distill import distillation_source
        body = "## 濃縮摘要（2026-12-27）\n\nsummary\n\n<details>\nOUTER TEXT\n<details>\n<summary>LABEL</summary>INNER\n</details>\n</details>"
        extracted = distillation_source(body)
        self.assertIn("OUTER TEXT", extracted)
        self.assertIn("LABEL", extracted)

    def test_apply_preserves_capture_paragraph_breaks(self):
        from personalkm.propagate.distill import DistillationPreview, apply_distillation
        with tempfile.TemporaryDirectory() as td:
            page = Path(td) / "paragraphs.md"
            page.write_text("---\ntitle: P\ncreated: 2026-12-01\n---\n\n### Capture 1 (2026-12-01)\n\nParagraph one.\n\nParagraph two.", encoding="utf-8")
            apply_distillation(page, DistillationPreview(page, "P", True, "test", 1, proposed_summary="new"))
            self.assertIn("Paragraph one.\n\nParagraph two.", page.read_text(encoding="utf-8"))

    def test_user_details_survives_source_and_apply(self):
        from personalkm.propagate.distill import DistillationPreview, apply_distillation, distillation_source
        user = "<details>\n<summary>LABEL</summary>\nx\n</details>"
        self.assertIn(user, distillation_source(user))
        with tempfile.TemporaryDirectory() as td:
            page = Path(td) / "user.md"
            page.write_text("---\ntitle: User\ncreated: 2026-12-01\n---\n\n" + user, encoding="utf-8")
            apply_distillation(page, DistillationPreview(page, "User", True, "test", 1, proposed_summary="new"))
            self.assertIn(user, page.read_text(encoding="utf-8"))

    def test_generated_fold_after_user_fold_is_processed_after_first_fold(self):
        from personalkm.propagate.distill import distillation_source, distillation_source_hash
        user = "<details>\n<summary>LABEL</summary>\nx\n</details>"
        body = user + "\n## 濃縮摘要（2026-12-27）\n\nsummary\n\n<details>\n<summary>原始 Captures</summary>\n\nCAPTURE\n</details>"
        extracted = distillation_source(body)
        self.assertIn(user, extracted)
        self.assertIn("CAPTURE", extracted)
        self.assertNotIn("## 濃縮摘要", extracted)
        self.assertEqual(distillation_source_hash(body), distillation_source_hash(extracted))

    def test_2900_legacy_pages_two_runs_keep_vault_clean(self):
        from scripts.distill_cron import run_distill
        with tempfile.TemporaryDirectory() as td:
            root, state = Path(td) / "vault", Path(td) / "state" / "budget.json"
            for i in range(2900):
                page = root / "wiki" / "entities" / f"old{i}.md"
                page.parent.mkdir(parents=True, exist_ok=True)
                page.write_text("---\ntitle: Old\ncreated: 2026-01-01\nlast_distilled: 2026-12-20\ncaptures_count: 1\n---\n\n### C (2026-07-01)\n", encoding="utf-8")
            with patch.dict("os.environ", {"PERSONALKM_PHASE_C_BUDGET_FILE": str(state)}), \
                 patch("scripts.distill_cron.run_git") as git, \
                 patch("personalkm.gitstate.ensure_clean_git_state", return_value=None), \
                 patch("personalkm.propagate.distill.route") as route:
                first = run_distill(root, limit=50, dry_run=False)
                second = run_distill(root, limit=50, dry_run=False)
            self.assertEqual((first["pages_distilled"], second["pages_distilled"]), (0, 0))
            route.assert_not_called()
            self.assertFalse(any("commit" in str(call) or "add" in str(call) for call in git.call_args_list))


if __name__ == "__main__":
    unittest.main()
