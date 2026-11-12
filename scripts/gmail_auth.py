"""One-time Gmail OAuth helper. Prints ONLY the refresh token (to stdout).

Usage (PowerShell, from the repo root):
    .venv\\Scripts\\python.exe scripts\\gmail_auth.py [path\\to\\client_secret_XXXX.json]

Without an argument the client id/secret come from the GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET
environment variables (or .env). Nothing is written to disk: no token.json, no files in the repo.
Sign in with the DEDICATED help desk Gmail account, not a personal one.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"


def client_config(client_id: str, client_secret: str) -> dict:
    return {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
            "redirect_uris": ["http://localhost"],
        }
    }


def load_client_config(path: str | None, environ=os.environ) -> dict:
    """Client config from a downloaded client_secret*.json, else from the environment."""
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        cfg = data.get("installed") or data.get("web")
        if not cfg or not cfg.get("client_id") or not cfg.get("client_secret"):
            raise SystemExit("error: that file has no client_id/client_secret (use an OAuth 'Desktop app' client)")
        return client_config(cfg["client_id"], cfg["client_secret"])
    cid, secret = environ.get("GMAIL_CLIENT_ID", ""), environ.get("GMAIL_CLIENT_SECRET", "")
    if not (cid and secret):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        try:  # fall back to .env via the app settings
            from app.config import get_settings

            s = get_settings()
            cid = s.GMAIL_CLIENT_ID.get_secret_value()
            secret = s.GMAIL_CLIENT_SECRET.get_secret_value()
        except Exception:
            pass
    if not (cid and secret):
        raise SystemExit(
            "error: pass the path to client_secret*.json, or set GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET"
        )
    return client_config(cid, secret)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cfg = load_client_config(args[0] if args else None)

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(cfg, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        print(
            "error: Google returned no refresh token. Remove this app at "
            "https://myaccount.google.com/permissions and run the script again.",
            file=sys.stderr,
        )
        return 1
    print(
        "\nDone. Paste the value printed below into Render as GMAIL_REFRESH_TOKEN\n"
        "(Dashboard > your service > Environment), and into .env for local use.\n"
        "Treat it like a password; it was not saved anywhere.\n",
        file=sys.stderr,
    )
    print(creds.refresh_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
