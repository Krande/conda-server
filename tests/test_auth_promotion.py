"""Covers the login-time admin promotion path for users who existed before
their email was added to ``auth.initial_admins``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from conda_server.api import auth as auth_api
from conda_server.config import reset_settings
from conda_server.db import get_sessionmaker
from conda_server.models import User


@pytest.mark.asyncio
async def test_existing_user_promoted_when_email_added_later(app, monkeypatch):
    # User signs in before their email is in initial_admins.
    sm = get_sessionmaker()
    async with sm() as session:
        user = await auth_api.upsert_user_from_userinfo(
            session,
            {
                "sub": "s-promote",
                "email": "kristoffer@example.com",
                "email_verified": True,
                "preferred_username": "k",
            },
        )
        await session.commit()
        assert user.role == "user"

    # Config is updated.
    monkeypatch.setenv(
        "CONDA_SERVER_AUTH__INITIAL_ADMINS",
        '["kristoffer@example.com"]',
    )
    reset_settings()

    # Next login promotes them.
    async with sm() as session:
        refreshed = await auth_api.upsert_user_from_userinfo(
            session,
            {
                "sub": "s-promote",
                "email": "kristoffer@example.com",
                "email_verified": True,
                "preferred_username": "k",
            },
        )
        await session.commit()
        assert refreshed.role == "admin"
        assert refreshed.id == user.id


@pytest.mark.asyncio
async def test_admin_not_demoted_when_email_removed(app, monkeypatch):
    # Seed an admin.
    monkeypatch.setenv(
        "CONDA_SERVER_AUTH__INITIAL_ADMINS",
        '["boss@example.com"]',
    )
    reset_settings()

    sm = get_sessionmaker()
    async with sm() as session:
        user = await auth_api.upsert_user_from_userinfo(
            session,
            {
                "sub": "s-boss",
                "email": "boss@example.com",
                "email_verified": True,
                "preferred_username": "b",
            },
        )
        await session.commit()
        assert user.role == "admin"

    # Remove from config.
    monkeypatch.setenv("CONDA_SERVER_AUTH__INITIAL_ADMINS", "[]")
    reset_settings()

    # Subsequent login keeps the admin role.
    async with sm() as session:
        refreshed = await auth_api.upsert_user_from_userinfo(
            session,
            {
                "sub": "s-boss",
                "email": "boss@example.com",
                "email_verified": True,
                "preferred_username": "b",
            },
        )
        await session.commit()
        assert refreshed.role == "admin"

    # Sanity: DB really shows admin.
    async with sm() as session:
        row = (await session.execute(select(User).where(User.subject == "s-boss"))).scalar_one()
        assert row.role == "admin"


async def _sign_in(**claims) -> User:
    async with get_sessionmaker()() as session:
        user = await auth_api.upsert_user_from_userinfo(
            session, {"sub": "s-listed", "email": "listed@example.com", **claims}
        )
        await session.commit()
        return user


@pytest.fixture
def listed(app, monkeypatch):
    monkeypatch.setenv("CONDA_SERVER_AUTH__INITIAL_ADMINS", '["listed@example.com"]')
    reset_settings()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [{}, *({"email_verified": v} for v in (False, None, "false", "", "yes", [True]))],
)
async def test_a_listed_email_that_is_not_verified_makes_no_admin(listed, caplog, claims):
    assert (await _sign_in(**claims)).role == "user"
    # Nor when they sign in again, and the log says why.
    assert (await _sign_in(**claims)).role == "user"
    assert "trust_unverified_email" in caplog.text
    assert "listed@example.com" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, "true"])
async def test_a_listed_email_counts_once_it_is_verified(listed, verified):
    assert (await _sign_in(email_verified=False)).role == "user"
    assert (await _sign_in(email_verified=verified)).role == "admin"
    # An admin stays one, also when the issuer stops sending the claim.
    assert (await _sign_in()).role == "admin"


@pytest.mark.asyncio
async def test_an_issuer_can_be_trusted_without_the_claim(listed, monkeypatch):
    monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__TRUST_UNVERIFIED_EMAIL", "true")
    reset_settings()
    assert (await _sign_in()).role == "admin"


@pytest.mark.asyncio
async def test_a_verified_email_that_is_not_listed_makes_no_admin(listed):
    assert (await _sign_in(email="other@example.com", email_verified=True)).role == "user"
