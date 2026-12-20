import re

from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    line_channel_secret: str = Field(default="", alias="LINE_CHANNEL_SECRET")
    line_channel_access_token: str = Field(default="", alias="LINE_CHANNEL_ACCESS_TOKEN")

    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_model: str = Field(default="deepseek-v4-flash", alias="OPENAI_MODEL")

    minimax_api_key: str = Field(default="", alias="MINIMAX_API_KEY")
    minimax_model: str = Field(default="MiniMax-M2.7", alias="MINIMAX_MODEL")

    # API key for direct /api/capture endpoint (bypasses LINE webhook).
    # Set via Render env var CAPTURE_API_KEY; used by Meta AI artifact push.
    capture_api_key: str = Field(default="", alias="CAPTURE_API_KEY")

    # Jina Reader API key (optional) — anonymous layer rate-limits
    # instagram.com; the key lifts that limit.
    jina_api_key: str = Field(default="", alias="JINA_API_KEY")

    # Tech vault (primary)
    vault_repo_url: str = Field(default="https://github.com/dannytsao/PersonalKM.git", alias="VAULT_REPO_URL")
    vault_branch: str = Field(default="main", alias="VAULT_BRANCH")
    vault_path: Path = Field(default=Path("/tmp/personal-km-vault"), alias="VAULT_PATH")
    # PAT injected at runtime — keep base URL in render.yaml (never lost),
    # PAT in a separate sync:false var (short string, harder to truncate).
    vault_pat: str = Field(default="", alias="VAULT_PAT")

    # Lifestyle vault (P8#32 — food, travel, photography)
    lifestyle_vault_repo_url: str = Field(default="", alias="LIFESTYLE_VAULT_REPO_URL")
    lifestyle_vault_branch: str = Field(default="main", alias="LIFESTYLE_VAULT_BRANCH")
    lifestyle_vault_path: Path = Field(default=Path("/tmp/personal-km-lifestyle-vault"), alias="LIFESTYLE_VAULT_PATH")
    lifestyle_vault_pat: str = Field(default="", alias="LIFESTYLE_VAULT_PAT")

    inbox_dir: str = Field(default="Inbox", alias="INBOX_DIR")

    git_author_name: str = Field(default="LINE Link Bot", alias="GIT_AUTHOR_NAME")
    git_author_email: str = Field(default="line-link-bot@example.com", alias="GIT_AUTHOR_EMAIL")

    request_timeout_seconds: float = Field(default=12.0, alias="REQUEST_TIMEOUT_SECONDS")
    max_page_chars: int = Field(default=8000, alias="MAX_PAGE_CHARS")

    # Google Maps share links (maps.app.goo.gl) route through Jina Reader,
    # which has to fully render the page's client-side JS before returning
    # content — meaningfully heavier than a static IG/Threads fetch.
    # request_timeout_seconds (12s default) was tuned for the latter and is
    # too tight here; a real capture (log 202609201706_00001, 2026-09-20)
    # fell through to the "couldn't extract, paste manually" stub even
    # though the maps.app.goo.gl fix (811eb65) had already landed —
    # plausibly a Jina render timeout, not a broken fix.
    google_maps_timeout_seconds: float = Field(default=30.0, alias="GOOGLE_MAPS_TIMEOUT_SECONDS")

    @model_validator(mode="after")
    def _strip_url_fields(self) -> "Settings":
        """Strip whitespace/newlines and sanitize URLs from env vars.

        Render wraps URL-type secrets in ``@url:`...``` — strip that prefix
        and backticks so the URL is a clean git-usable string.
        """
        url_fields = [
            "vault_repo_url", "lifestyle_vault_repo_url",
            "line_channel_secret", "line_channel_access_token",
            "openai_api_key", "minimax_api_key", "capture_api_key",
        ]
        for field in url_fields:
            value = getattr(self, field, None)
            if isinstance(value, str):
                # 1. Strip Render's @url:`` wrapper first
                cleaned = re.sub(r"^@url:`|`$", "", value)
                # 2. Then strip whitespace/newlines (newline may be inside backticks)
                cleaned = cleaned.strip()
                setattr(self, field, cleaned)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
