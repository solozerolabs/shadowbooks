"""Mint a fresh QBO access token from the refresh token, and print both.

QuickBooks access tokens live one hour. The refresh token lives ~100 days and
ROTATES: each refresh may return a NEW refresh token and invalidate the old one
(https://developer.intuit.com/app/developer/qbo/docs/develop/authentication-and-authorization/oauth-2.0).
So this prints BOTH the new access token and the (possibly rotated) refresh
token -- the caller MUST persist the refresh token or the next run cannot
authenticate.

Kept out of qbo.py on purpose: qbo.py is read-only against the books and reads
QBO_ACCESS_TOKEN, nothing more. This is the one place that mints credentials,
and it writes to neither QuickBooks nor Doppler -- it prints, and the caller
decides where the tokens land.

Pure stdlib. Reads QBO_CLIENT_ID, QBO_CLIENT_SECRET, QBO_REFRESH_TOKEN from the
environment. Prints one line to stdout:  <access_token> <refresh_token>
"""
from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

# Same endpoint for sandbox and production; the token itself is realm-scoped.
TOKEN_ENDPOINT = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"


def build_refresh_request(client_id: str, client_secret: str,
                          refresh_token: str) -> urllib.request.Request:
    """The exact HTTP the refresh grant needs: Basic client auth, form body.

    Factored out so the auth encoding is tested without touching the network --
    a wrong Basic header or an unencoded body is the whole failure surface here.
    """
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh_token}).encode()
    req = urllib.request.Request(TOKEN_ENDPOINT, data=body, method="POST")
    req.add_header("Authorization", f"Basic {basic}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    return req


def refresh(client_id: str, client_secret: str, refresh_token: str) -> tuple[str, str]:
    """(access_token, refresh_token). The refresh token returned may be new."""
    with urllib.request.urlopen(
            build_refresh_request(client_id, client_secret, refresh_token),
            timeout=30) as resp:
        payload = json.load(resp)
    # Intuit always returns a refresh_token; fall back to the old one only if a
    # future response ever omits it, rather than crashing on a KeyError.
    return payload["access_token"], payload.get("refresh_token", refresh_token)


def main(argv: list[str] | None = None) -> int:
    cid = os.environ.get("QBO_CLIENT_ID", "")
    secret = os.environ.get("QBO_CLIENT_SECRET", "")
    rtok = os.environ.get("QBO_REFRESH_TOKEN", "")
    if not (cid and secret and rtok):
        print("QBO_CLIENT_ID, QBO_CLIENT_SECRET and QBO_REFRESH_TOKEN must all be set",
              file=sys.stderr)
        return 1
    try:
        access, new_refresh = refresh(cid, secret, rtok)
    except urllib.error.HTTPError as exc:
        print(f"QBO token refresh failed {exc.code}: {exc.read().decode()[:300]}",
              file=sys.stderr)
        return 1
    print(f"{access} {new_refresh}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
