"""Shared session helper: log in ONCE and reuse the token.

The bridge keeps a single bot session; every ``auth/login`` destroys the
previous one and disconnects the bot.  Repeatedly calling login from test
scripts is what kept kicking the bot out of the world.  This helper caches the
token on disk and only logs in when the cached token is invalid.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from mcagent.api import MinecraftClient, MinecraftError

API_URL = os.environ.get("MC_AGENT_API_URL", "http://127.0.0.1:18900/api/v1")
USER = os.environ.get("MC_AGENT_USERNAME", "Test_Bot")
PASS = os.environ.get("MC_AGENT_PASSWORD", "change-me")
TOKEN_FILE = Path(__file__).resolve().parent.parent / "test" / "api_token.json"


def _load_token() -> str | None:
    try:
        data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        tok = data.get("token")
        return tok if isinstance(tok, str) and tok else None
    except (OSError, ValueError):
        return None


def _save_token(token: str) -> None:
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(json.dumps({"token": token}), encoding="utf-8")
    except OSError:
        pass


def connect() -> MinecraftClient:
    """Return a client with a working token, reusing the cached one.

    The bridge's session is single: logging in kicks the bot out of the world,
    so a valid cached token is always preferred.
    """
    api = MinecraftClient(API_URL)
    token = _load_token()
    if token:
        api.token = token
        try:
            st = api.observe("status", None) or {}
            if st.get("pos") is not None or api.last_request.get("error_code") is None:
                # token works (either the bot is in a world or at least the
                # session is alive); never log in again for this run
                return api
        except MinecraftError as exc:
            if exc.code not in ("invalid_token", "token_expired", "unauthorized"):
                return api      # not_connected: session exists, bot just idle
    api.login(USER, PASS)
    _save_token(api.token or "")
    return api
