"""One-time helper to authorize a YouTube channel and save its OAuth token JSON.

Supports both headless VM (default, no browser needed) and local browser mode.

Usage on memoxz (headless SSH):
    python3 scripts/yt_auth.py secrets/client_secret.json secrets/yt_roblox.json

Usage on a PC with a browser:
    python scripts/yt_auth.py secrets/client_secret.json secrets/yt_roblox.json --browser
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
HEADLESS_REDIRECT = "http://localhost:8080/"


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--browser"]
    use_browser = "--browser" in sys.argv[1:]

    if len(args) != 2:
        print(
            "Usage: python scripts/yt_auth.py <client_secret.json> <output_token.json> [--browser]"
        )
        sys.exit(1)

    client_secret = Path(args[0])
    output_token = Path(args[1])
    output_token.parent.mkdir(parents=True, exist_ok=True)

    if use_browser:
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    else:
        # Allow http://localhost redirect URL without TLS
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
        flow = InstalledAppFlow.from_client_secrets_file(
            str(client_secret),
            SCOPES,
            redirect_uri=HEADLESS_REDIRECT,
        )
        auth_url, _ = flow.authorization_url(
            access_type="offline",
            prompt="consent",
            include_granted_scopes="true",
        )
        print("\n1. Open this URL in any browser (PC or phone):\n")
        print(auth_url)
        print(
            "\n2. Sign in and click Allow.\n"
            "3. Your browser will redirect to http://localhost:8080/?code=... "
            "(it may say 'Site can't be reached' — that is normal).\n"
            "4. Copy the FULL URL from the browser address bar and paste it below.\n"
        )
        redirect_response = input("Paste full redirect URL here: ").strip()
        flow.fetch_token(authorization_response=redirect_response)
        creds = flow.credentials

    output_token.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(output_token, 0o600)
    except OSError:
        pass
    print(f"\nSaved YouTube token to {output_token}")


if __name__ == "__main__":
    main()
