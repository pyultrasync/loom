"""THE OAuth fake — one per external seam (V2 doctrine)."""

from __future__ import annotations

from urllib.parse import urlencode

from loom.auth.provider import UserInfo


class FakeOAuthProvider:
    name = "fake"

    def __init__(self, user: UserInfo | None = None):
        self.user = user or UserInfo(
            provider_user_id="424242", login="testuser",
            email="test@loom.test", access_token="gho_faketoken",
        )
        self.exchanged_codes: list[str] = []
        self.fail_exchange = False

    def authorize_url(self, state: str) -> str:
        return f"https://fake.oauth.test/authorize?{urlencode({'state': state})}"

    def exchange_code(self, code: str) -> UserInfo:
        self.exchanged_codes.append(code)
        if self.fail_exchange:
            raise PermissionError("fake exchange refused")
        return self.user
