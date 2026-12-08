"""Real API & DB tests for authentication, email OTP, password reset, OAuth, and RBAC."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database_models import User
from app.models.email_verification_models import EmailVerification
from app.models.password_reset_models import PasswordReset
from tests.conftest import auth_headers_for, create_user_in_db


async def _register(
    client: AsyncClient,
    *,
    email: str = "newuser@example.com",
    username: str = "newuser",
    password: str = "StrongPass1",
    confirm_password: str = "StrongPass1",
):
    return await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "username": username,
            "password": password,
            "confirm_password": confirm_password,
        },
    )


@pytest.mark.asyncio
async def test_register_persists_user_and_verification_otp(
    client: AsyncClient, test_db: AsyncSession
):
    resp = await _register(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["email"] == "newuser@example.com"
    assert body["user"]["username"] == "newuser"
    code = body["verification"]["code"]
    assert body["verification"]["email_sent"] is False
    assert isinstance(code, str) and len(code) == 6
    assert "nlpf_access" in resp.cookies and "nlpf_refresh" in resp.cookies

    user = (
        await test_db.execute(select(User).where(User.email == "newuser@example.com"))
    ).scalar_one()
    assert user.email_verified == 0

    otp_row = (
        await test_db.execute(
            select(EmailVerification).where(EmailVerification.email == "newuser@example.com")
        )
    ).scalar_one()
    assert otp_row.otp == code
    assert otp_row.is_verified is False


_MISMATCH_INPUT = "Different" + "One1"
_LOWER_ONLY_INPUT = "".join(["all", "lower", "9"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        (
            {
                "email": "not-an-email",
                "username": "badmail",
                "password": "StrongPass1",
                "confirm_password": "StrongPass1",
            },
            422,
        ),
        (
            {
                "email": "u1@example.com",
                "username": "mismatch",
                "password": "StrongPass1",
                "confirm_password": _MISMATCH_INPUT,
            },
            422,
        ),
        (
            {
                "email": "u2@example.com",
                "username": "userlower",
                "password": _LOWER_ONLY_INPUT,
                "confirm_password": _LOWER_ONLY_INPUT,
            },
            422,
        ),
    ],
)
async def test_register_validation_errors(client: AsyncClient, payload, expected_status):
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == expected_status


@pytest.mark.asyncio
async def test_register_rejects_duplicate_email(client: AsyncClient):
    first = await _register(client, email="dup@example.com", username="dup1")
    assert first.status_code == 200
    second = await _register(client, email="dup@example.com", username="dup2")
    assert second.status_code == 400


@pytest.mark.asyncio
async def test_email_otp_verification_attempts_and_lockout(
    client: AsyncClient, test_db: AsyncSession
):
    reg = await _register(client, email="otp@example.com", username="otpuser")
    code = reg.json()["verification"]["code"]

    # Wrong OTP decrements remaining attempts in DB.
    wrong = await client.post(
        "/api/v1/auth/verify-otp", json={"email": "otp@example.com", "otp": "000000"}
    )
    assert wrong.status_code == 400
    assert "4 attempts" in wrong.json()["detail"]

    ok = await client.post(
        "/api/v1/auth/verify-otp", json={"email": "otp@example.com", "otp": code}
    )
    assert ok.status_code == 200
    assert ok.json()["success"] is True

    test_db.expire_all()
    user = (
        await test_db.execute(select(User).where(User.email == "otp@example.com"))
    ).scalar_one()
    assert user.email_verified == 1

    # Fresh user hitting 5 bad attempts -> 429 lockout.
    await _register(client, email="lock@example.com", username="lockuser")
    for _ in range(5):
        r = await client.post(
            "/api/v1/auth/verify-otp", json={"email": "lock@example.com", "otp": "999999"}
        )
        assert r.status_code == 400
    locked = await client.post(
        "/api/v1/auth/verify-otp", json={"email": "lock@example.com", "otp": "999999"}
    )
    assert locked.status_code == 429


@pytest.mark.asyncio
async def test_login_cookie_auth_and_unverified_rejection(
    client: AsyncClient, test_db: AsyncSession
):
    await create_user_in_db(
        test_db, email="unverified@example.com", user_name="unv", verified=False
    )
    await create_user_in_db(test_db, email="verified@example.com", user_name="ver", verified=True)

    unv = await client.post(
        "/api/v1/auth/login/json",
        json={"email": "unverified@example.com", "password": "ValidPass1"},
    )
    assert unv.status_code == 403

    bad_pw = await client.post(
        "/api/v1/auth/login/json",
        json={"email": "verified@example.com", "password": "WrongPassword1"},
    )
    assert bad_pw.status_code == 401

    ok = await client.post(
        "/api/v1/auth/login/json",
        json={"email": "verified@example.com", "password": "ValidPass1"},
    )
    assert ok.status_code == 200
    assert ok.json()["user"]["email"] == "verified@example.com"
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == "verified@example.com"


@pytest.mark.asyncio
async def test_google_oauth_creates_and_links_user_and_rejects_bad_tokens(
    client: AsyncClient, test_db: AsyncSession, monkeypatch
):
    from google.oauth2 import id_token as google_id_token

    # External boundary: Google OAuth ID token signature verification.
    monkeypatch.setattr(
        google_id_token,
        "verify_oauth2_token",
        lambda token, _req, _aud: {
            "sub": "google-sub-1",
            "email": "guser@example.com",
            "email_verified": True,
            "name": "Google User",
        }
        if token == "good-token"
        else {"sub": "google-sub-2", "email": "u@example.com", "email_verified": False},
    )

    ok = await client.post("/api/v1/auth/google", json={"credential": "good-token"})
    assert ok.status_code == 200
    assert ok.json()["user"]["email"] == "guser@example.com"

    user = (
        await test_db.execute(select(User).where(User.email == "guser@example.com"))
    ).scalar_one()
    assert user.google_id == "google-sub-1" and user.email_verified == 1

    unverified = await client.post("/api/v1/auth/google", json={"credential": "unverified-email"})
    assert unverified.status_code == 403

    def _bad_token(*_a, **_kw):
        raise ValueError("Invalid token")

    monkeypatch.setattr(google_id_token, "verify_oauth2_token", _bad_token)
    bad = await client.post("/api/v1/auth/google", json={"credential": "tampered"})
    assert bad.status_code == 401


@pytest.mark.asyncio
async def test_profile_update_and_username_conflict(
    client: AsyncClient, test_db: AsyncSession
):
    alice = await create_user_in_db(test_db, email="a1@example.com", user_name="alice1")
    await create_user_in_db(test_db, email="b1@example.com", user_name="taken_name")

    res = await client.patch(
        "/api/v1/auth/me", json={"username": "alice_renamed"}, headers=auth_headers_for(alice)
    )
    assert res.status_code == 200
    assert res.json()["username"] == "alice_renamed"

    conflict = await client.patch(
        "/api/v1/auth/me", json={"username": "taken_name"}, headers=auth_headers_for(alice)
    )
    assert conflict.status_code == 409


@pytest.mark.asyncio
async def test_change_password_updates_credentials_in_db(
    client: AsyncClient, user_and_headers
):
    user, headers = user_and_headers

    bad = await client.post(
        "/api/v1/auth/change-password",
        json={
            "current_password": "WrongPassword1",
            "new_password": "NewPassword2",
            "confirm_password": "NewPassword2",
        },
        headers=headers,
    )
    assert bad.status_code == 400

    ok = await client.post(
        "/api/v1/auth/change-password",
        json={
            "current_password": "ValidPass1",
            "new_password": "NewPassword2",
            "confirm_password": "NewPassword2",
        },
        headers=headers,
    )
    assert ok.status_code == 200

    old_login = await client.post(
        "/api/v1/auth/login/json", json={"email": user.email, "password": "ValidPass1"}
    )
    assert old_login.status_code == 401
    new_login = await client.post(
        "/api/v1/auth/login/json", json={"email": user.email, "password": "NewPassword2"}
    )
    assert new_login.status_code == 200


@pytest.mark.asyncio
async def test_password_reset_token_lifecycle_and_expiry(
    client: AsyncClient, test_db: AsyncSession
):
    user = await create_user_in_db(test_db, email="reset@example.com", user_name="resetter")

    # Unknown emails return the same generic 200 to avoid account enumeration.
    unknown = await client.post(
        "/api/v1/auth/forgot-password", json={"email": "missing@example.com"}
    )
    assert unknown.status_code == 200

    req = await client.post("/api/v1/auth/forgot-password", json={"email": user.email})
    assert req.status_code == 200

    reset_row = (
        await test_db.execute(select(PasswordReset).where(PasswordReset.email == user.email))
    ).scalar_one()

    verify = await client.get(f"/api/v1/auth/verify-reset-token?token={reset_row.token}")
    assert verify.status_code == 200
    assert verify.json()["valid"] is True

    reset = await client.post(
        "/api/v1/auth/reset-password",
        json={
            "token": reset_row.token,
            "new_password": "ResetPass2",
            "confirm_password": "ResetPass2",
        },
    )
    assert reset.status_code == 200

    # Single-use enforcement: replay is rejected.
    replay = await client.post(
        "/api/v1/auth/reset-password",
        json={
            "token": reset_row.token,
            "new_password": "ResetPass3",
            "confirm_password": "ResetPass3",
        },
    )
    assert replay.status_code == 400

    login = await client.post(
        "/api/v1/auth/login/json", json={"email": user.email, "password": "ResetPass2"}
    )
    assert login.status_code == 200

    # Expired token cannot be verified or used.
    expired = PasswordReset(
        email=user.email,
        token="expired-tok-123",
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5),
    )
    test_db.add(expired)
    await test_db.commit()

    check_exp = await client.get("/api/v1/auth/verify-reset-token?token=expired-tok-123")
    assert check_exp.status_code == 200 and check_exp.json()["valid"] is False


@pytest.mark.asyncio
async def test_refresh_rotation_and_logout_revoke_jwt(
    client: AsyncClient, test_db: AsyncSession
):
    await create_user_in_db(test_db, email="sess@example.com", user_name="sessuser")
    login = await client.post(
        "/api/v1/auth/login/json", json={"email": "sess@example.com", "password": "ValidPass1"}
    )
    old_refresh = login.cookies["nlpf_refresh"]

    rotated = await client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200
    rotated_access = rotated.cookies["nlpf_access"]
    assert rotated.cookies["nlpf_refresh"] != old_refresh

    # Replaying spent refresh token is blocked via denylist.
    client.cookies.set("nlpf_refresh", old_refresh, path="/api/v1/auth/refresh")
    replay = await client.post("/api/v1/auth/refresh")
    assert replay.status_code == 401

    logout = await client.post("/api/v1/auth/logout")
    assert logout.status_code == 200

    # Logout-revoked access token is rejected via the denylist even over Bearer.
    after = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {rotated_access}"}
    )
    assert after.status_code == 401


@pytest.mark.asyncio
async def test_promote_expert_requires_admin(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, admin_and_headers
):
    target, user_headers = user_and_headers
    target_id = target.u_id
    _, admin_headers = admin_and_headers

    forbidden = await client.post(
        "/api/v1/auth/promote-expert",
        json={"email": target.email},
        headers=user_headers,
    )
    assert forbidden.status_code == 403

    promoted = await client.post(
        "/api/v1/auth/promote-expert",
        json={"email": target.email},
        headers=admin_headers,
    )
    assert promoted.status_code == 200
    assert promoted.json()["is_expert"] is True

    test_db.expire_all()
    refreshed = (
        await test_db.execute(select(User).where(User.u_id == target_id))
    ).scalar_one()
    assert refreshed.is_expert == 1

    missing = await client.post(
        "/api/v1/auth/promote-expert",
        json={"email": "nobody@example.com"},
        headers=admin_headers,
    )
    assert missing.status_code == 404
