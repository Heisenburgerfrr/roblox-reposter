"""Configuration loader with optional Azure Key Vault fallback."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
TMP_DIR = BASE_DIR / "tmp"
SECRETS_DIR = BASE_DIR / "secrets"
DB_PATH = BASE_DIR / "jobs.db"
ACCOUNTS_PATH = BASE_DIR / "accounts.yaml"

load_dotenv(BASE_DIR / ".env")

# Video processing defaults (tuned for Azure Standard B2ats v2: 2 vCPU, 836 MiB RAM)
VIDEO_FILTER_PRESET = os.getenv("VIDEO_FILTER_PRESET", "subtle").strip().lower() or "subtle"
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "superfast").strip() or "superfast"
FFMPEG_CRF = int(os.getenv("FFMPEG_CRF", "23"))
FFMPEG_AUDIO_BITRATE = os.getenv("FFMPEG_AUDIO_BITRATE", "128k").strip() or "128k"
FFMPEG_THREADS = max(0, int(os.getenv("FFMPEG_THREADS", "1")))
FFMPEG_MAX_FPS = max(0, int(os.getenv("FFMPEG_MAX_FPS", "30")))
FFMPEG_ENABLE_NOISE = os.getenv("FFMPEG_ENABLE_NOISE", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
FFMPEG_X264_PARAMS = os.getenv("FFMPEG_X264_PARAMS", "rc-lookahead=10:ref=1:bframes=0").strip()
FFMPEG_STREAM_COPY = os.getenv("FFMPEG_STREAM_COPY", "never").strip().lower() or "never"
FFMPEG_TIMEOUT = int(os.getenv("FFMPEG_TIMEOUT", "300"))
MAX_CONCURRENT_RENDERS = max(1, int(os.getenv("MAX_CONCURRENT_RENDERS", "1")))
VIDEO_VERTICAL_9_16 = os.getenv("VIDEO_VERTICAL_9_16", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

logger = logging.getLogger(__name__)

_kv_client: Any = None


def _get_kv_client() -> Any:
    """Lazily initialize Azure Key Vault client if AZURE_KEY_VAULT_URL is set."""
    global _kv_client
    if _kv_client is not None:
        return _kv_client

    vault_url = os.getenv("AZURE_KEY_VAULT_URL", "").strip()
    if not vault_url:
        _kv_client = False
        return None

    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient

        credential = DefaultAzureCredential()
        _kv_client = SecretClient(vault_url=vault_url, credential=credential)
        logger.info("Azure Key Vault enabled: %s", vault_url)
        return _kv_client
    except Exception as exc:
        logger.warning("Failed to initialize Azure Key Vault (%s); falling back to env.", exc)
        _kv_client = False
        return None


def get_secret(name: str, default: str = "") -> str:
    """Read a secret from environment first, then Azure Key Vault (converting _ to -)."""
    val = os.getenv(name)
    if val is not None and val != "":
        return val.strip()

    client = _get_kv_client()
    if client:
        kv_name = name.replace("_", "-")
        try:
            secret = client.get_secret(kv_name)
            if secret and secret.value:
                return secret.value.strip()
        except Exception as exc:
            logger.debug("Key Vault lookup failed for %s: %s", kv_name, exc)

    return default


_accounts_cache: dict[str, AccountConfig] | None = None
_accounts_mtime: float = -1.0
_allowed_users_cache: set[int] | None = None


def get_allowed_user_ids() -> set[int]:
    global _allowed_users_cache
    if _allowed_users_cache is not None:
        return _allowed_users_cache
    raw = get_secret("ALLOWED_TELEGRAM_USER_IDS", "")
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    _allowed_users_cache = ids
    return ids


@dataclass(frozen=True)
class AccountConfig:
    key: str
    label: str
    platform: str  # "instagram" | "youtube"
    ig_user_id_env: str = ""
    access_token_env: str = ""
    client_id_env: str = ""
    client_secret_env: str = ""
    refresh_token_env: str = ""
    token_file: str = ""
    default_privacy: str = "public"
    category_id: str = "20"
    made_for_kids: bool = False
    default_hashtags: str = ""


def load_accounts() -> dict[str, AccountConfig]:
    """Load accounts.yaml with mtime-based in-memory caching for instant lookups."""
    global _accounts_cache, _accounts_mtime
    if not ACCOUNTS_PATH.exists():
        return {}
    mtime = ACCOUNTS_PATH.stat().st_mtime
    if _accounts_cache is not None and mtime == _accounts_mtime:
        return _accounts_cache

    with ACCOUNTS_PATH.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    accounts: dict[str, AccountConfig] = {}
    for key, raw in (data.get("accounts") or {}).items():
        accounts[key] = AccountConfig(
            key=key,
            label=str(raw.get("label", key)),
            platform=str(raw["platform"]).lower(),
            ig_user_id_env=str(raw.get("ig_user_id_env", "")),
            access_token_env=str(raw.get("access_token_env", "")),
            client_id_env=str(raw.get("client_id_env", "")),
            client_secret_env=str(raw.get("client_secret_env", "")),
            refresh_token_env=str(raw.get("refresh_token_env", "")),
            token_file=str(raw.get("token_file", "")),
            default_privacy=str(raw.get("default_privacy", "public")),
            category_id=str(raw.get("category_id", "20")),
            made_for_kids=bool(raw.get("made_for_kids", False)),
            default_hashtags=str(raw.get("default_hashtags", "")),
        )
    _accounts_cache = accounts
    _accounts_mtime = mtime
    return accounts
