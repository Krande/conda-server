"""Auth tests — OIDC upsert logic, session round-trips, admin bootstrap.

Actual OIDC network flow is mocked at the ``authorize_access_token`` boundary
so tests run offline with no IdP.
"""

from __future__ import annotations

import base64
import json
from urllib.parse import quote

import httpx
import pytest
from itsdangerous import TimestampSigner
from starlette.responses import RedirectResponse

from conda_server.api import auth as auth_api
from conda_server.config import get_settings, reset_settings
from conda_server.db import get_sessionmaker
from conda_server.models import User


@pytest.mark.asyncio
async def test_me_requires_auth(client):
    response = await client.get("/api/auth/me")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_logout_clears_session(client):
    response = await client.post("/api/auth/logout")
    assert response.status_code == 200
    assert response.json() == {"status": "logged_out"}


@pytest.mark.asyncio
async def test_login_returns_503_when_oidc_unconfigured(client):
    # Default test settings don't configure OIDC.
    response = await client.get("/api/auth/login", follow_redirects=False)
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_upsert_creates_new_user(app):
    sm = get_sessionmaker()
    async with sm() as session:
        user = await auth_api.upsert_user_from_userinfo(
            session,
            {
                "sub": "authentik|abc123",
                "email": "alice@example.com",
                "preferred_username": "alice",
                "name": "Alice",
            },
        )
        await session.commit()

    assert user.subject == "authentik|abc123"
    assert user.email == "alice@example.com"
    assert user.username == "alice"
    assert user.role == "user"


@pytest.mark.asyncio
async def test_upsert_promotes_admin_from_initial_admins(app, monkeypatch):
    monkeypatch.setenv("CONDA_SERVER_AUTH__INITIAL_ADMINS", '["admin@example.com"]')
    reset_settings()
    assert "admin@example.com" in get_settings().auth.initial_admins

    sm = get_sessionmaker()
    async with sm() as session:
        user = await auth_api.upsert_user_from_userinfo(
            session,
            {
                "sub": "authentik|root",
                "email": "Admin@Example.com",  # case-insensitive match
                "email_verified": True,
                "preferred_username": "root",
            },
        )
        await session.commit()

    assert user.role == "admin"


@pytest.mark.asyncio
async def test_upsert_updates_existing_user_fields(app):
    sm = get_sessionmaker()
    async with sm() as session:
        first = await auth_api.upsert_user_from_userinfo(
            session,
            {"sub": "s1", "email": "old@x.com", "preferred_username": "bob"},
        )
        await session.commit()
        original_id = first.id

        second = await auth_api.upsert_user_from_userinfo(
            session,
            {"sub": "s1", "email": "new@x.com", "preferred_username": "robert"},
        )
        await session.commit()

        assert second.id == original_id
        assert second.email == "new@x.com"
        assert second.username == "robert"


@pytest.mark.asyncio
async def test_upsert_rejects_missing_sub(app):
    sm = get_sessionmaker()
    async with sm() as session:
        with pytest.raises(Exception) as exc_info:
            await auth_api.upsert_user_from_userinfo(session, {"email": "x@y.z"})
        assert "sub" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_session_cookie_identifies_user(app, client):
    # Create a user directly, then set the session cookie as the callback would.
    sm = get_sessionmaker()
    async with sm() as session:
        user = User(subject="authentik|zoe", email="zoe@x.com", username="zoe", role="user")
        session.add(user)
        await session.commit()

    secret = get_settings().auth.session_secret
    signer = TimestampSigner(secret)
    session_data = base64.b64encode(json.dumps({"sub": "authentik|zoe"}).encode()).decode()
    cookie = signer.sign(session_data).decode()

    response = await client.get("/api/auth/me", cookies={"session": cookie})
    assert response.status_code == 200
    body = response.json()
    assert body["subject"] == "authentik|zoe"
    assert body["email"] == "zoe@x.com"


@pytest.mark.asyncio
async def test_callback_creates_user_and_sets_session(app, client, monkeypatch):
    """Drive the callback route with a mocked authorize_access_token."""
    monkeypatch.setenv(
        "CONDA_SERVER_AUTH__OIDC__ISSUER", "https://authentik.test/application/o/cs/"
    )
    monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__CLIENT_ID", "fake-id")
    monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__CLIENT_SECRET", "fake-secret")
    reset_settings()
    auth_api.reset_oauth()

    class FakeClient:
        async def authorize_access_token(self, request):
            return {
                "userinfo": {
                    "sub": "authentik|new-user",
                    "email": "new@example.com",
                    "preferred_username": "new",
                }
            }

    class FakeOAuth:
        def create_client(self, name):
            return FakeClient()

    monkeypatch.setattr(auth_api, "get_oauth", lambda: FakeOAuth())

    response = await client.get("/api/auth/callback", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"

    # Row exists
    sm = get_sessionmaker()
    async with sm() as session:
        from sqlalchemy import select

        result = await session.execute(select(User).where(User.subject == "authentik|new-user"))
        assert result.scalar_one_or_none() is not None

    # Cookie-driven /me works
    cookies = response.cookies
    me = await client.get("/api/auth/me", cookies=cookies)
    assert me.status_code == 200
    assert me.json()["subject"] == "authentik|new-user"


# -------- issuer of the discovery document -------------------------------


@pytest.fixture
def discovery(client, monkeypatch):
    """Configure an issuer and mock the discovery document that it serves."""

    def _configure(configured: str, declared: str) -> None:
        monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__ISSUER", configured)
        monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__CLIENT_ID", "client")
        monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__CLIENT_SECRET", "secret")
        reset_settings()
        auth_api.reset_oauth()

        def _answer(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "https://idp.example/app/.well-known/openid-configuration"
            document = {
                "issuer": declared,
                "authorization_endpoint": "https://idp.example/authorize",
                "token_endpoint": "https://idp.example/token",
            }
            return httpx.Response(200, json=document)

        oidc = auth_api.get_oauth().create_client("oidc")
        oidc.client_kwargs["transport"] = httpx.MockTransport(_answer)

    yield _configure
    monkeypatch.undo()
    reset_settings()
    auth_api.reset_oauth()


def _assert_issuer_refused(response, caplog) -> None:
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "auth.oidc.issuer" in detail
    assert "example" not in detail
    [record] = [r for r in caplog.records if "oidc.issuer_mismatch" in r.getMessage()]
    assert record.levelname == "ERROR"
    assert "https://idp.example/app" in record.getMessage()
    assert "https://public.example/app" in record.getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", ["https://idp.example/app", "https://idp.example/app/"])
@pytest.mark.parametrize("declared", ["https://idp.example/app", "https://idp.example/app/"])
async def test_login_accepts_the_declared_issuer(client, discovery, configured, declared):
    discovery(configured, declared)

    response = await client.get("/api/auth/login")

    assert response.status_code == 302
    assert response.headers["location"].startswith("https://idp.example/authorize?")


@pytest.mark.asyncio
async def test_login_refuses_another_issuer(client, discovery, caplog):
    discovery("https://idp.example/app", "https://public.example/app")

    _assert_issuer_refused(await client.get("/api/auth/login"), caplog)


@pytest.mark.asyncio
async def test_callback_after_a_restart_refuses_another_issuer(client, discovery, caplog):
    discovery("https://idp.example/app", "https://idp.example/app")
    login = await client.get("/api/auth/login")
    state = httpx.URL(login.headers["location"]).params["state"]

    # A new process has no metadata yet and fetches it in the callback.
    discovery("https://idp.example/app", "https://public.example/app")
    response = await client.get("/api/auth/callback", params={"code": "c", "state": state})

    _assert_issuer_refused(response, caplog)


# -------- post-login redirect --------------------------------------------


@pytest.fixture
def fake_oidc(monkeypatch):
    """An OIDC client that skips the provider: login redirects, callback succeeds."""

    class FakeClient:
        async def authorize_redirect(self, request, callback_url):
            return RedirectResponse("https://idp.example/authorize", status_code=302)

        async def authorize_access_token(self, request):
            return {"userinfo": {"sub": "sub-1", "email": "one@example.com"}}

    class FakeOAuth:
        def create_client(self, name):
            return FakeClient()

    monkeypatch.setattr(auth_api, "get_oauth", lambda: FakeOAuth())


async def _login(client, query: str = "") -> None:
    response = await client.get(f"/api/auth/login{query}")
    assert response.status_code == 302
    assert response.headers["location"] == "https://idp.example/authorize"


async def _callback_location(client) -> str:
    response = await client.get("/api/auth/callback")
    assert response.status_code == 302
    return response.headers["location"]


# Percent-encoded as they appear in the query string.
REFUSED_REDIRECTS = [
    "https://other.example",
    "https%3A%2F%2Fother.example%2Fpath",
    "https:other.example",
    "//other.example",
    "%2F%2Fother.example",
    "///other.example",
    "/%5Cother.example",
    "%5C%5Cother.example",
    "%5C/other.example",
    "/%09/other.example",
    "/%0A/other.example",
    "/%0D/other.example",
    "/%0D%0A%5Cother.example",
    "%09//other.example",
    "%20//other.example",
    "/path%00",
    "/path%1F",
    "/path%7F",
    "/path%C2%85",
    "javascript:alert(1)",
    "other.example",
    "tokens",
    "%252F%252Fother.example",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", REFUSED_REDIRECTS)
async def test_login_ignores_redirect_that_is_not_a_local_path(client, fake_oidc, value):
    await _login(client, f"?redirect={value}")
    assert await _callback_location(client) == "/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/tokens",
        "/admin/audit",
        "/channels/a%20b/packages/c",
        "/search?q=a%26b&next=https://other.example//x#section-2",
    ],
)
async def test_login_returns_to_local_path(client, fake_oidc, path):
    await _login(client, f"?redirect={quote(path, safe='')}")
    assert await _callback_location(client) == path


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["https://other.example", "//other.example", "/\\other.example"])
async def test_callback_ignores_bad_redirect_already_in_session(client, fake_oidc, value):
    """A cookie signed before the value was checked at login can still hold one."""
    signer = TimestampSigner(get_settings().auth.session_secret)
    data = base64.b64encode(json.dumps({"post_login_redirect": value}).encode())
    client.cookies.set("session", signer.sign(data).decode())
    assert await _callback_location(client) == "/"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?redirect=", "?redirect=//other.example"])
async def test_login_drops_redirect_of_an_abandoned_login(client, fake_oidc, query):
    await _login(client, "?redirect=/tokens")
    await _login(client, query)
    assert await _callback_location(client) == "/"
