"""One-time OAuth consent: ``service-upload-authorize``.

Run this on a desktop with a browser, signed in as the church's YouTube
account. It writes ``token.json`` (which holds a live refresh token), and you
then copy that file to the container. Never commit it.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path

from .upload import SCOPES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="service-upload-authorize",
        description="Authorise YouTube uploads once, on a desktop, and write token.json.",
    )
    parser.add_argument(
        "--client-secrets",
        default="client_secrets.json",
        type=Path,
        help="OAuth client file downloaded from Google Cloud (default: %(default)s)",
    )
    parser.add_argument(
        "--token", default="token.json", type=Path, help="where to write the token (default: %(default)s)"
    )
    args = parser.parse_args(argv)

    if not args.client_secrets.is_file():
        print(f"client secrets not found: {args.client_secrets}", file=sys.stderr)
        return 1

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(args.client_secrets), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        print("no refresh token returned; revoke the app's access in your Google account and retry", file=sys.stderr)
        return 1
    args.token.write_text(creds.to_json(), encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(args.token, 0o600)
    print(f"wrote {args.token}. Copy it to the container (e.g. /var/lib/service-upload/token.json, mode 600).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
