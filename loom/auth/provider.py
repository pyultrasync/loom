"""OAuth provider seam — GitHub ships first, the Protocol keeps it pluggable
(DESIGN §5). ONE fake (tests/fakes/oauth.py) per the one-seam-one-fake rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

import httpx


@dataclass
class UserInfo:
    provider_user_id: str
    login: str
    email: str
    access_token: str  # goes straight into the vault, never logged


class OAuthProvider(Protocol):
    name: str

    def authorize_url(self, state: str) -> str: ...
    def exchange_code(self, code: str) -> UserInfo: ...


class GitHubProvider:
    """github.com OAuth web flow. `repo` scope: runs push as the user
    (DESIGN §5 — no shared bot identity)."""

    name = "github"

    def __init__(self, client_id: str, client_secret: str, *, http: httpx.Client | None = None):
        if not client_id or not client_secret:
            raise ValueError("GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET are required")
        self._id = client_id
        self._secret = client_secret
        self._http = http or httpx.Client(timeout=20)

    def authorize_url(self, state: str) -> str:
        q = urlencode({"client_id": self._id, "state": state, "scope": "repo read:user user:email"})
        return f"https://github.com/login/oauth/authorize?{q}"

    def exchange_code(self, code: str) -> UserInfo:
        tok = self._http.post(
            "https://github.com/login/oauth/access_token",
            data={"client_id": self._id, "client_secret": self._secret, "code": code},
            headers={"Accept": "application/json"},
        )
        tok.raise_for_status()
        access_token = tok.json().get("access_token", "")
        if not access_token:
            raise PermissionError(f"github token exchange failed: {tok.json().get('error', 'no token')}")
        user = self._http.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        user.raise_for_status()
        u = user.json()
        return UserInfo(
            provider_user_id=str(u["id"]), login=u["login"],
            email=u.get("email") or "", access_token=access_token,
        )
