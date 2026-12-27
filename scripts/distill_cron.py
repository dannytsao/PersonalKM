#!/usr/bin/env python3
"""
Phase C: Entity Distillation Loop — cron entry point
=====================================================
Non-interactive runner for the Entity Distillation Loop. Called by
``run_mac_mini_distill.sh`` via launchd. Scans wiki/entities/ and
wiki/concepts/ for pages that trigger distillation (>=5 captures or
>=30 days since last_distilled/created), generates an LLM summary, and
writes it back using fold-preserve retention (nothing is ever deleted).

P6#24 (2026-07-27): connects the dry-run-validated distill.py to the
Mac Mini cron schedule. All prerequisites met:
  - #17 over-detection fix ✅
  - #21 LLM merge routing ✅
  - #22 Phase B router migration ✅ (wikilink_analysis stage exists)
  - #23 decay_score_threshold formally omitted ✅

Design decisions:
- **Auto-apply, no per-page confirmation**: this is cron, nobody is
  watching. Fold-preserve retention makes this safe — the entire
  original body is kept verbatim in a collapsed <details> block.
- **Per-run page limit**: distillation is expensive (LLM call per page).
  Default limit=5 to keep each run under ~10 minutes. Pages that aren't
  reached this run will be picked up next run.
- **LLMError handling**: if the LLM call fails for a page (all models
  exhausted), that page is skipped for this run and logged. It will be
  retried next run. The router's alert mechanism (P0#3) handles notification.
- **Git commit + push**: distilled pages are committed with a descriptive
  message and pushed to origin/main.

Usage:
    python scripts/distill_cron.py [--vault /path/to/vault] [--limit 5] [--dry-run]
"""
import argparse
import logging
import os
import sys
import time
import json
import fcntl
import re
import hashlib
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("phase_c")

_UNSET = object()

from personalkm.propagate.distill import DistillRoundStopped


def default_budget_path() -> Path:
    override = os.getenv("PERSONALKM_PHASE_C_BUDGET_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Application Support" / "PersonalKM" / "phase_c_distill_budget.json"


class LegacySidecar:
    """Vault-external index for legacy page source hashes."""

    def __init__(self, path: Path):
        self.path = path
        self.lock_path = path.with_name(path.name + ".lock")
        self.data: dict = {}

    def load(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                if not self.path.exists():
                    self.data = {}
                    return
                raw = self.path.read_text(encoding="utf-8")
                if not raw.strip():
                    self.data = {}
                    return
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise DistillRoundStopped("budget sidecar state corrupted: invalid JSON") from exc
                if not isinstance(parsed, dict):
                    raise DistillRoundStopped("budget sidecar state corrupted: expected JSON object")
                self.data = parsed
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent,
                    prefix=f".{self.path.name}.", delete=False,
                ) as temp:
                    temp_path = Path(temp.name)
                    os.fchmod(temp.fileno(), 0o600)
                    json.dump(self.data, temp, ensure_ascii=False, indent=2)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp_path, self.path)
                os.chmod(self.path, 0o600)
            finally:
                if temp_path and temp_path.exists():
                    temp_path.unlink()
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def key(self, path: Path, vault_root: Path) -> str:
        vault_id = hashlib.sha256(str(vault_root.resolve()).encode("utf-8")).hexdigest()[:16]
        return f"{vault_id}:{path.relative_to(vault_root).as_posix()}"


class DistillBudget:
    """Cross-process daily cost estimate plus per-run attempt limiter.

    Cloud distillation is conservatively estimated at $0.01 per provider
    attempt (including retries), so 50 attempts is the $0.50 daily ceiling.
    The JSON state is keyed by Asia/Taipei calendar date and written before
    each attempt, making concurrent/next-process runs observe the same cap.
    """

    def __init__(self, state_path: Path, *, daily_usd: float = 0.5,
                 usd_per_attempt: float | None = 0.01, round_limit: int = 50,
                 now_fn=None):
        self.state_path = state_path
        self.daily_usd = daily_usd
        self.usd_per_attempt = usd_per_attempt
        self.round_limit = round_limit
        self.round_attempts = 0
        self.now_fn = now_fn or (lambda: datetime.now(ZoneInfo("Asia/Taipei")))

    def _today(self) -> str:
        return self.now_fn().date().isoformat()

    def _load_locked(self, fh) -> dict:
        fh.seek(0)
        raw = fh.read()
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DistillRoundStopped("budget state corrupted: invalid JSON") from exc
        if not isinstance(data, dict):
            raise DistillRoundStopped("budget state corrupted: expected JSON object")
        return data

    def _save_locked(self, fh, data: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fh.seek(0)
        fh.truncate()
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())

    def validate(self) -> None:
        if self.usd_per_attempt is None:
            raise DistillRoundStopped(
                "no verified token price configured; refusing to spend against the Phase C budget"
            )
        if not self.state_path.exists():
            return
        with self.state_path.open("r+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                raw = fh.read()
                if raw.strip():
                    parsed = json.loads(raw)
                    if not isinstance(parsed, dict):
                        raise DistillRoundStopped("budget state corrupted: expected JSON object")
            except json.JSONDecodeError as exc:
                raise DistillRoundStopped("budget state corrupted: invalid JSON") from exc
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def consume_attempt(self, provider_name: str = "", usd_per_attempt=_UNSET) -> None:
        if self.round_attempts >= self.round_limit:
            raise DistillRoundStopped(f"round attempt limit reached ({self.round_limit})")
        self.round_attempts += 1
        if provider_name == "ollama":
            return
        price = self.usd_per_attempt if usd_per_attempt is _UNSET else usd_per_attempt
        if price is None:
            raise DistillRoundStopped(
                f"no verified token price configured for provider {provider_name!r}; "
                "refusing to spend against the Phase C budget"
            )
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.state_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                today = self._today()
                data = self._load_locked(fh)
                state = data.get(today, {"attempts": 0, "estimated_usd": 0.0})
                spent = float(state.get("estimated_usd", 0.0))
                if spent + price > self.daily_usd + 1e-9:
                    raise DistillRoundStopped(f"daily cloud budget reached (${self.daily_usd:.2f})")
                state["attempts"] = int(state.get("attempts", 0)) + 1
                state["estimated_usd"] = round(spent + price, 6)
                data[today] = state
                self._save_locked(fh, data)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _is_http_402(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    return (getattr(exc, "status_code", None) == 402 or
            getattr(response, "status_code", None) == 402 or
            "HTTP 402" in str(exc))


def _legacy_candidates(wiki_path: Path, vault_root: Path, sidecar: LegacySidecar,
                       preview_distillation, parse_frontmatter, source_hash) -> list:
    candidates = []
    for subdir in ("entities", "concepts"):
        for path in sorted((wiki_path / subdir).glob("*.md")):
            try:
                fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            if not fm.get("last_distilled") or fm.get("distill_source_hash"):
                continue
            key = sidecar.key(path, vault_root)
            current = source_hash(body)
            previous = sidecar.data.get(key)
            if previous is None:
                sidecar.data[key] = {"source_hash": current, "captures_count": len(re.findall(r"^#{2,3}[^\n]*\(\d{4}-\d{2}-\d{2}\)", body, re.MULTILINE))}
                continue
            if not isinstance(previous, dict):
                raise DistillRoundStopped("budget sidecar state corrupted: invalid entry")
            if previous.get("source_hash") == current:
                continue
            candidate = preview_distillation(path, call_llm=False, legacy_source_hash=previous.get("source_hash"))
            candidate.legacy_source_hash = previous.get("source_hash")
            if candidate.triggered:
                candidates.append(candidate)
    return candidates


def run_git(args: list[str], cwd: Path) -> str:
    import subprocess
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "PhaseC-Distill"
    env["GIT_AUTHOR_EMAIL"] = "phase-c@local"
    env["GIT_COMMITTER_NAME"] = env["GIT_AUTHOR_NAME"]
    env["GIT_COMMITTER_EMAIL"] = env["GIT_AUTHOR_EMAIL"]
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        check=True,
        capture_output=True,
    )
    return result.stdout.strip()


def run_distill(
    vault_root: Path,
    limit: int = 5,
    dry_run: bool = False,
) -> dict:
    """
    Main Phase C entry point.

    Args:
        vault_root: Path to the vault (contains wiki/ subfolder)
        limit: Max pages to distill per run (0 = unlimited)
        dry_run: If True, scan and preview but don't write

    Returns summary dict.
    """
    start_time = time.time()
    wiki_path = vault_root / "wiki"

    logger.info("=" * 70)
    logger.info("PHASE C: Entity Distillation Loop")
    logger.info(f"VAULT: {vault_root}")
    logger.info(f"MODE: {'DRY RUN' if dry_run else 'LIVE'}")
    logger.info(f"LIMIT: {limit if limit > 0 else 'unlimited'} pages")
    logger.info("=" * 70)

    if not wiki_path.exists():
        logger.error(f"wiki/ not found at {wiki_path}")
        return {"status": "error", "pages_distilled": 0, "message": "wiki/ not found"}

    # Step 1: Git sync (if not dry-run)
    if not dry_run:
        sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
        try:
            from personalkm.gitstate import ensure_clean_git_state
            repaired = ensure_clean_git_state(vault_root, "main")
            if repaired:
                logger.warning(f"Repaired stranded git state: {repaired}")
        except RuntimeError as e:
            logger.error(f"Vault git state stranded: {e}")
            return {"status": "error", "pages_distilled": 0,
                    "message": f"stranded git state: {e}"}
        except Exception as e:
            logger.warning(f"Git state check failed (continuing): {e}")

        try:
            logger.info("Syncing from GitHub...")
            run_git(["fetch", "origin", "main"], vault_root)
            run_git(["pull", "--ff-only", "origin", "main"], vault_root)
            logger.info("Git sync done.")
        except Exception as e:
            logger.warning(f"Git sync failed (continuing anyway): {e}")

    # Step 2: Scan metadata only. No LLM calls happen until after limit.
    sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
    from personalkm.propagate.distill import (
        scan_for_candidates, apply_distillation, preview_distillation,
        _parse_frontmatter, distillation_source_hash, DistillRoundStopped,
    )

    budget_path = Path(os.getenv("PERSONALKM_PHASE_C_BUDGET_FILE", str(default_budget_path())))
    from personalkm.llm import router as llm_router
    active_provider = llm_router._active_provider()
    # Legacy/fake router fixtures may not declare the active provider. Keep
    # their historical conservative estimate; declared providers must carry a
    # verified price (GLM intentionally does not until the operator supplies it).
    provider_config = llm_router._config().get("providers", {})
    attempt_price = (0.01 if active_provider not in provider_config
                     else llm_router.configured_attempt_price(active_provider))
    budget = DistillBudget(
        budget_path,
        usd_per_attempt=attempt_price,
    )
    try:
        budget.validate()
        sidecar = LegacySidecar(budget_path.with_name("phase_c_distill_sidecar.json"))
        sidecar.load()
    except DistillRoundStopped as exc:
        logger.error("Stopping Phase C round: %s", exc)
        return {"status": "stopped", "exit_code": 75, "message": str(exc), "pages_distilled": 0}

    logger.info("Scanning for distillation candidates...")
    candidates = scan_for_candidates(wiki_path, call_llm=False)
    if not dry_run:
        try:
            candidates.extend(_legacy_candidates(
                wiki_path, vault_root, sidecar, preview_distillation,
                _parse_frontmatter, distillation_source_hash,
            ))
            sidecar.save()
        except DistillRoundStopped as exc:
            logger.error("Stopping Phase C round: %s", exc)
            return {"status": "stopped", "exit_code": 75, "message": str(exc), "pages_distilled": 0}
    logger.info(f"Found {len(candidates)} pages that trigger distillation.")

    if not candidates:
        logger.info("Nothing to distill — all caught up!")
        return {"status": "success", "pages_distilled": 0, "duration_seconds": time.time() - start_time}

    # Step 3: Apply limit before any LLM call.
    if limit > 0 and len(candidates) > limit:
        logger.info(f"Limiting to {limit} pages (of {len(candidates)} candidates)")
        candidates = candidates[:limit]

    # Step 4: Distill each page
    written = 0
    skipped = 0
    errors = 0
    stopped_reason = None

    for candidate in candidates:
        try:
            def charge_attempt(provider_name: str) -> None:
                price = (0.01 if provider_name not in provider_config
                         or provider_config.get(provider_name, {}).get("kind") == "fake"
                         else llm_router.configured_attempt_price(provider_name))
                budget.consume_attempt(
                    provider_name,
                    usd_per_attempt=price,
                )
            p = preview_distillation(candidate.path, call_llm=True,
                                     route_kwargs={"attempt_callback": charge_attempt},
                                     legacy_source_hash=candidate.legacy_source_hash)
        except Exception as e:
            if _is_http_402(e):
                logger.error("HTTP 402 received; stopping entire Phase C round immediately")
                stopped_reason = "HTTP 402 payment required"
                break
            if isinstance(e, DistillRoundStopped):
                logger.warning("Stopping Phase C round: %s", e)
                stopped_reason = str(e)
                break
            p = candidate
            p.error = str(e)
        rel_path = p.path.relative_to(vault_root)
        logger.info(f"Processing: {rel_path} (captures={p.captures_count})")

        if p.error:
            logger.warning(f"  Skipping {rel_path}: LLM error: {p.error}")
            errors += 1
            skipped += 1
            continue

        if not p.proposed_summary:
            logger.warning(f"  Skipping {rel_path}: no summary generated")
            skipped += 1
            continue

        if dry_run:
            logger.info(f"  [DRY RUN] Would distill: {p.proposed_summary[:100]}...")
            continue

        try:
            success = apply_distillation(p.path, p)
            if success:
                logger.info(f"  ✅ Distilled: {rel_path}")
                written += 1
            else:
                logger.warning(f"  ⚠️ apply_distillation returned False for {rel_path}")
                skipped += 1
        except Exception as e:
            logger.exception(f"  ❌ Failed to distill {rel_path}: {e}")
            errors += 1
            skipped += 1

    # Step 5: Git commit + push
    if not dry_run and written > 0:
        try:
            logger.info(f"Committing {written} distilled pages...")
            run_git(["add", "-A"], vault_root)
            status = run_git(["status", "--porcelain"], vault_root)
            if status:
                run_git(
                    ["commit", "-m",
                     f"Phase C: distill {written} entity/concept pages "
                     f"(fold-preserve, {errors} errors)"],
                    vault_root,
                )
                try:
                    run_git(["push", "origin", "main"], vault_root)
                except Exception:
                    # Remote moved ahead during the (possibly hours-long)
                    # distillation run, so the push is rejected as
                    # non-fast-forward. Rebase our fresh commit on top and
                    # retry once — same recovery the monitor runbook uses
                    # (pull --rebase, then push).
                    logger.warning(
                        "Push rejected — rebasing on origin/main and retrying once."
                    )
                    run_git(["pull", "--rebase", "origin", "main"], vault_root)
                    run_git(["push", "origin", "main"], vault_root)
                logger.info("✅ Phase C changes pushed to GitHub")
            else:
                logger.info("No changes to commit")
        except Exception as e:
            logger.warning(f"Git commit/push failed (non-critical): {e}")

    duration = time.time() - start_time
    logger.info("=" * 70)
    logger.info("PHASE C RESULTS")
    logger.info(f"  Pages distilled: {written}")
    logger.info(f"  Pages skipped: {skipped}")
    logger.info(f"  Errors: {errors}")
    logger.info(f"  Duration: {duration:.1f}s")
    logger.info("=" * 70)

    return {
        "status": "stopped" if stopped_reason else "success",
        "exit_code": 75 if stopped_reason else 0,
        "message": stopped_reason or "",
        "pages_distilled": written,
        "pages_skipped": skipped,
        "errors": errors,
        "duration_seconds": duration,
    }


if __name__ == "__main__":
    VAULT_DEFAULT = Path(os.getenv(
        "VAULT_PATH", str(Path.home() / "Documents/PersonalKM/Personalkm-vault")
    ))

    parser = argparse.ArgumentParser(description="Phase C: Entity Distillation Loop (cron)")
    parser.add_argument("--vault", default=str(VAULT_DEFAULT), help="Vault root path")
    parser.add_argument("--limit", type=int, default=5,
                        help="Max pages to distill per run (0 = unlimited, default: 5)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Scan and preview but don't write changes")
    args = parser.parse_args()

    vault_root = Path(args.vault).expanduser()
    result = run_distill(vault_root, limit=args.limit, dry_run=args.dry_run)

    sys.exit(int(result.get("exit_code", 1 if result.get("status") != "success" else 0)))
