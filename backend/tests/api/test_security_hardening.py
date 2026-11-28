import pytest
from fastapi.testclient import TestClient

from app.core import rate_limit
from app.core.config import get_settings
from app.core.rate_limit import SlidingWindowLimiter
from app.main import app
from app.services.google_auth_service import create_google_state, new_oauth_nonce


def test_api_responses_carry_a_restrictive_content_security_policy() -> None:
    response = TestClient(app).get("/api/v1")
    assert (
        response.headers["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
    )


def _limit(monkeypatch: pytest.MonkeyPatch, per_subject: int, per_ip: int) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_rate_limit_attempts", per_subject)
    monkeypatch.setattr(settings, "auth_rate_limit_ip_attempts", per_ip)
    monkeypatch.setattr(rate_limit, "_limiter", SlidingWindowLimiter(60))


def test_login_is_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    _limit(monkeypatch, per_subject=2, per_ip=100)
    client = TestClient(app)
    payload = {"email": "nobody@example.com", "password": "wrong-password"}

    assert client.post("/api/v1/auth/login", json=payload).status_code == 401
    assert client.post("/api/v1/auth/login", json=payload).status_code == 401
    blocked = client.post("/api/v1/auth/login", json=payload)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    # Email case does not create a fresh bucket for the same account.
    shouted = {**payload, "email": payload["email"].upper()}
    assert client.post("/api/v1/auth/login", json=shouted).status_code == 429


def test_rate_limit_does_not_lock_out_other_accounts_on_a_shared_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _limit(monkeypatch, per_subject=1, per_ip=100)
    client = TestClient(app)
    first = {"email": "first@example.com", "password": "wrong-password"}
    second = {"email": "second@example.com", "password": "wrong-password"}

    assert client.post("/api/v1/auth/login", json=first).status_code == 401
    assert client.post("/api/v1/auth/login", json=first).status_code == 429
    assert client.post("/api/v1/auth/login", json=second).status_code == 401


def test_one_ip_cannot_cycle_through_unlimited_emails(monkeypatch: pytest.MonkeyPatch) -> None:
    _limit(monkeypatch, per_subject=100, per_ip=3)
    client = TestClient(app)
    for index in range(3):
        payload = {"email": f"user{index}@example.com", "password": "wrong-password"}
        assert client.post("/api/v1/auth/login", json=payload).status_code == 401
    fresh = {"email": "fresh@example.com", "password": "wrong-password"}
    assert client.post("/api/v1/auth/login", json=fresh).status_code == 429


def test_google_callback_rejects_state_without_the_browser_cookie() -> None:
    client = TestClient(app)
    state = create_google_state(new_oauth_nonce())

    response = client.get(
        "/api/v1/auth/google/callback",
        params={"code": "attacker-code", "state": state},
        follow_redirects=False,
    )
    assert response.status_code in {302, 307}
    assert "auth_error" in response.headers["location"]
    assert "oauth_token" not in response.headers["location"]


def test_google_start_binds_state_to_an_httponly_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.parse import parse_qs, urlparse

    from app.core.config import get_settings
    from app.routers import auth as auth_router
    from app.services.google_auth_service import OAUTH_NONCE_COOKIE

    settings = get_settings()
    monkeypatch.setattr(settings, "google_client_id", "client")
    monkeypatch.setattr(settings, "google_client_secret", "secret")
    monkeypatch.setattr(auth_router, "authenticate_google_callback", lambda db, code: "session-jwt")
    client = TestClient(app)

    start = client.get("/api/v1/auth/google/start", follow_redirects=False)
    assert start.status_code == 307
    cookie_header = start.headers["set-cookie"]
    assert OAUTH_NONCE_COOKIE in cookie_header
    assert "HttpOnly" in cookie_header
    assert "samesite=lax" in cookie_header.lower()
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]

    callback = client.get(
        "/api/v1/auth/google/callback",
        params={"code": "code", "state": state},
        follow_redirects=False,
    )
    assert callback.headers["location"].endswith("#oauth_token=session-jwt")
    # The nonce is single-use: the callback clears the cookie.
    assert f'{OAUTH_NONCE_COOKIE}=""' in callback.headers["set-cookie"]
