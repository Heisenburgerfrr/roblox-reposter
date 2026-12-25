"""YouTube Shorts publisher using YouTube Data API v3 resumable uploads.

Supports two credential modes:
1. Env / Key Vault (preferred if you used Google OAuth 2.0 Playground):
   client_id_env, client_secret_env, refresh_token_env in accounts.yaml
2. Token JSON file (fallback, from scripts/yt_auth.py):
   token_file in accounts.yaml
"""

from __future__ import annotations

import logging
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from config import BASE_DIR, AccountConfig, get_secret

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
TOKEN_URI = "https://oauth2.googleapis.com/token"


def _load_credentials(account: AccountConfig) -> Credentials:
    # Mode 1: Direct refresh_token from .env / Azure Key Vault (no JSON file needed)
    client_id = get_secret(account.client_id_env) if account.client_id_env else ""
    client_secret = get_secret(account.client_secret_env) if account.client_secret_env else ""
    refresh_token = get_secret(account.refresh_token_env) if account.refresh_token_env else ""

    if client_id and client_secret and refresh_token:
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=client_id,
            client_secret=client_secret,
            scopes=SCOPES,
        )
        creds.refresh(Request())
        return creds

    # Mode 2: Saved OAuth token JSON file
    if account.token_file:
        token_path = Path(account.token_file)
        if not token_path.is_absolute():
            token_path = BASE_DIR / token_path
        if not token_path.exists():
            raise FileNotFoundError(
                f"YouTube credentials missing for '{account.key}': set "
                f"{account.client_id_env}/{account.client_secret_env}/{account.refresh_token_env} "
                f"in .env, or create {token_path} with scripts/yt_auth.py."
            )
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_path.write_text(creds.to_json(), encoding="utf-8")
        if not creds.valid:
            raise RuntimeError(f"YouTube credentials invalid for {token_path}.")
        return creds

    raise RuntimeError(f"No YouTube credentials configured for account '{account.key}'.")


def publish_short(
    account: AccountConfig,
    video_path: Path,
    title: str,
    description: str = "",
) -> tuple[str, str]:
    """
    Upload a Short via YouTube Data API v3 (4 MB chunks for low RAM usage).
    Returns (video_id, shorts_url).
    """
    creds = _load_credentials(account)
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    safe_title = (title or "Roblox Short").strip()[:100]
    safe_desc = (description or "").strip()[:5000]

    body = {
        "snippet": {
            "title": safe_title,
            "description": safe_desc,
            "categoryId": account.category_id,
        },
        "status": {
            "privacyStatus": account.default_privacy,
            "selfDeclaredMadeForKids": account.made_for_kids,
        },
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=4 * 1024 * 1024,
        resumable=True,
    )

    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            logger.info("YT upload progress: %d%%", int(status.progress() * 100))

    video_id = str(response["id"])
    return video_id, f"https://youtube.com/shorts/{video_id}"
