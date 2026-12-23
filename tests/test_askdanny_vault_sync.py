import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personalkm.query import line_bot


class VaultSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vault"
        subprocess.run(["git", "init", "-b", "main", str(self.root)], check=True, capture_output=True)
        self.state = patch.multiple(line_bot, _last_pull_ts=0.0, _PULL_INTERVAL=0, _PULL_BACKOFF_SECONDS=0)
        self.state.start()
        self.sparse = patch.object(line_bot, "_ensure_sparse_checkout", return_value=False)
        self.sparse.start()
        self.sleep = patch.object(line_bot.time, "sleep")
        self.sleep.start()

    def tearDown(self):
        self.sparse.stop()
        self.sleep.stop()
        self.state.stop()
        self.tmp.cleanup()

    def test_timeout_retries_then_succeeds(self):
        calls = []
        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            if len(calls) < 3:
                raise subprocess.TimeoutExpired(command, 30)
            if command[1:3] == ["log", "-1"]:
                return subprocess.CompletedProcess(command, 0, "abc123 2026-12-22T16:00:00+08:00\n", "")
            return subprocess.CompletedProcess(command, 0, "Already up to date.\n", "")
        with patch.object(line_bot.subprocess, "run", side_effect=fake_run):
            line_bot._maybe_pull_vault(self.root)
        pulls = [call for call in calls if call[0][:3] == ["git", "pull", "--ff-only"]]
        self.assertEqual(len(pulls), 3)  # mutation guard: removing retry must fail
        self.assertTrue(all(call[1]["timeout"] == line_bot._PULL_TIMEOUT_SECONDS for call in pulls))
        self.assertEqual(line_bot._last_pull_error, "")
        self.assertEqual(line_bot._last_pull_success_commit, "abc123")

    def test_timeout_retry_exhaustion_is_reported(self):
        calls = []
        def fake_run(command, **kwargs):
            calls.append(command)
            raise subprocess.TimeoutExpired(command, 30)
        with patch.object(line_bot.subprocess, "run", side_effect=fake_run):
            line_bot._maybe_pull_vault(self.root)
        self.assertEqual(len(calls), line_bot._PULL_MAX_ATTEMPTS)
        self.assertIn("timed out", line_bot._last_pull_error)

    def test_sparse_reinit_failure_is_retried(self):
        sparse = patch.object(line_bot, "_ensure_sparse_checkout", side_effect=[False, True, False])
        calls = []
        def fake_run(command, **kwargs):
            calls.append(command)
            if len([c for c in calls if c[1] == "pull"]) == 1:
                return subprocess.CompletedProcess(command, 1, "", "checkout path failed")
            return subprocess.CompletedProcess(command, 0, "ok", "")
        with sparse, patch.object(line_bot.subprocess, "run", side_effect=fake_run):
            line_bot._maybe_pull_vault(self.root)
        self.assertEqual(len([c for c in calls if c[1] == "pull"]), 2)
        self.assertEqual(line_bot._last_pull_error, "")

    def test_stale_index_lock_fails_closed_without_pull(self):
        (self.root / ".git" / "index.lock").touch()
        with patch.object(line_bot.subprocess, "run", side_effect=AssertionError("pull must not run")):
            line_bot._maybe_pull_vault(self.root)
        self.assertEqual(line_bot._last_pull_error, "git pull blocked: .git/index.lock exists")

    def test_status_text_reports_failed_sync_and_last_success(self):
        diagnostics = {
            "vault_found": True, "registry_entry_count": 4,
            "vault_git_commit": "stale999", "vault_git_commit_date": "2026-12-22T09:12:00+08:00",
            "vault_last_successful_commit": "good123", "vault_last_successful_commit_date": "2026-12-22T09:00:00+08:00",
            "vault_sync_status": "failed", "vault_sync_error": "git pull timed out after 30s",
        }
        with patch.object(line_bot, "_vault_diagnostics", return_value=diagnostics):
            text = line_bot._vault_status_text({})
        self.assertIn("版本：stale999", text)
        self.assertIn("最後成功同步：good123", text)
        self.assertIn("同步失敗：git pull timed out", text)


if __name__ == "__main__":
    unittest.main()
