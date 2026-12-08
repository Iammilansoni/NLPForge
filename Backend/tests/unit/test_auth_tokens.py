"""Unit tests for password hashing, password rules, JWT tokens, and denylist."""

from datetime import timedelta

import pytest

from app.api.v1.auth import _validate_password_strength
from app.core import token_denylist
from app.services.auth_service import AuthService


def test_password_hashing_and_long_password():
    hashed = AuthService.hash_password("StrongPass1!")
    assert hashed != "StrongPass1!"
    assert AuthService.verify_password("StrongPass1!", hashed) is True
    assert AuthService.verify_password("WrongPass1!", hashed) is False

    # Passwords longer than bcrypt's 72-byte limit are pre-hashed cleanly.
    long_pw = "A" * 100 + "b1!"
    long_hash = AuthService.hash_password(long_pw)
    assert AuthService.verify_password(long_pw, long_hash) is True


@pytest.mark.parametrize(
    "weak_pw",
    [
        "alllowercase1",
        "ALLUPPERCASE1",
        "NoDigitsHere",
    ],
)
def test_validate_password_strength_rejects_weak_passwords(weak_pw):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        _validate_password_strength(weak_pw)
    assert exc.value.status_code == 400


def test_user_create_schema_rejects_short_password():
    from pydantic import ValidationError
    from app.models.schemas.auth_schemas import UserCreate

    short_secret = "Ab1" + "xy"
    with pytest.raises(ValidationError):
        UserCreate(
            email="u@example.com",
            username="shortpw",
            password=short_secret,
            confirm_password=short_secret,
        )


def test_jwt_access_and_refresh_token_claims():
    access = AuthService.create_access_token({"sub": "u-1", "email": "a@example.com"})
    refresh = AuthService.create_refresh_token({"sub": "u-1", "email": "a@example.com"})

    a_payload = AuthService.decode_token(access)
    r_payload = AuthService.decode_token(refresh)

    assert a_payload is not None
    assert a_payload["sub"] == "u-1"
    assert a_payload["type"] == "access"
    assert isinstance(a_payload["jti"], str) and len(a_payload["jti"]) > 10

    assert r_payload is not None
    assert r_payload["type"] == "refresh"
    assert r_payload["jti"] != a_payload["jti"]


def test_decode_token_rejects_expired_and_tampered_tokens():
    expired = AuthService.create_access_token(
        {"sub": "u-1"}, expires_delta=timedelta(seconds=-10)
    )
    assert AuthService.decode_token(expired) is None
    assert AuthService.decode_token("not.a.jwt") is None

    valid = AuthService.create_access_token({"sub": "u-1"})
    tampered = valid[:-4] + ("AAAA" if not valid.endswith("AAAA") else "BBBB")
    assert AuthService.decode_token(tampered) is None


@pytest.mark.asyncio
async def test_token_denylist_revokes_and_fails_open_when_redis_down(monkeypatch):
    assert await token_denylist.is_token_revoked(None) is False

    # External Redis client already stubbed in conftest; test real revoke -> check flow.
    import time

    jti = "jti-revoke-check"
    assert await token_denylist.is_token_revoked(jti) is False
    assert await token_denylist.revoke_token(jti, int(time.time()) + 60) is True
    assert await token_denylist.is_token_revoked(jti) is True

    # Simulate external Redis connection failure -> must fail open (never lock everyone out).
    class _BrokenRedis:
        async def setex(self, *_a):
            raise ConnectionError("redis down")

        async def exists(self, *_a):
            raise ConnectionError("redis down")

    monkeypatch.setattr(token_denylist, "_client", _BrokenRedis())
    assert await token_denylist.revoke_token("jti-2", int(time.time()) + 60) is False
    assert await token_denylist.is_token_revoked("jti-2") is False
