"""Shared pytest fixtures for NLPForge unit, API, and Postgres tests."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from limits.storage import MemoryStorage
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

# Set safe offline defaults before importing app modules (which read config/env on import).
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("ENVIRONMENT", "testing")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci-minimum-32-chars")
os.environ.setdefault(
    "SECRET_KEY_ENCRYPTION",
    "dGVzdC1lbmNyeXB0aW9uLWtleS1mb3ItY2ktcnVucw==",
)
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("REDIS_PASSWORD", "test_redis_password")
os.environ.setdefault("REDIS_HOST", "localhost")
os.environ.setdefault("CELERY_BROKER_URL", "memory://")
os.environ.setdefault("CELERY_RESULT_BACKEND", "cache+memory://")
os.environ.setdefault("OLLAMA_HOST", "http://localhost:11434")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-google-client-id")

# Block accidental calls to live external APIs or SMTP servers from a local .env.
for _ext_var in (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "NVIDIA_API_KEY",
    "OPENROUTER_API_KEY",
    "HUGGINGFACE_API_KEY",
    "SMTP_USER",
    "SMTP_PASSWORD",
):
    os.environ[_ext_var] = ""

from app.core import postgres as postgres_mod  # noqa: E402
from app.core import token_denylist  # noqa: E402
from app.core.postgres import Base, get_db  # noqa: E402
from app.core.rate_limit import limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.models.database_models import User  # noqa: E402
from app.models.email_verification_models import EmailVerification  # noqa: E402, F401
from app.models.password_reset_models import PasswordReset  # noqa: E402, F401
from app.services.auth_service import AuthService  # noqa: E402

TEST_DATABASE_URL = os.environ["DATABASE_URL"]


# Map Postgres-only column types cleanly to SQLite for offline API tests.
@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(_element, _compiler, **_kwargs) -> str:
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_element, _compiler, **_kwargs) -> str:
    return "JSON"


class _InMemoryAsyncRedis:
    """Minimal Redis stub for the external token-denylist Redis boundary."""

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    async def setex(self, key: str, _ttl: int, value: str) -> bool:
        self._keys[key] = value
        return True

    async def exists(self, key: str) -> int:
        return 1 if key in self._keys else 0


@pytest.fixture(scope="session")
def event_loop():
    """Share one event loop across the session so asyncpg pools stay valid across tests."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(autouse=True)
def _reset_rate_limit_and_app_state(monkeypatch):
    """Use isolated in-memory rate-limit storage and stub the external Redis denylist per test."""
    mem_storage = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", mem_storage)
    monkeypatch.setattr(limiter._limiter, "storage", mem_storage)
    if getattr(limiter, "_fallback_storage", None) is not None:
        limiter._fallback_storage.reset()
    app.state.startup_time = datetime.now(timezone.utc)
    app.state.request_count = 0
    app.state.redis_error = None
    app.state.postgres_error = None
    monkeypatch.setattr(token_denylist, "_client", _InMemoryAsyncRedis())
    monkeypatch.setattr("app.redis_config.get_redis_client", lambda: None)
    yield
    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def test_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an isolated per-test async DB session backed by clean tables."""
    engine_kwargs: dict[str, Any] = {"echo": False}
    if TEST_DATABASE_URL.startswith("sqlite"):
        engine_kwargs["connect_args"] = {"check_same_thread": False}
        engine_kwargs["poolclass"] = StaticPool

    engine = create_async_engine(TEST_DATABASE_URL, **engine_kwargs)
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    old_engine = postgres_mod.engine
    old_factory = postgres_mod.AsyncSessionLocal
    postgres_mod.engine = engine
    postgres_mod.AsyncSessionLocal = session_factory

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = _override_get_db

    async with session_factory() as session:
        yield session

    app.dependency_overrides.pop(get_db, None)
    postgres_mod.engine = old_engine
    postgres_mod.AsyncSessionLocal = old_factory

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def client(test_db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """HTTP test client hitting real FastAPI routes and middleware."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


_DEFAULT_TEST_PASSWORD_HASH = AuthService.hash_password("ValidPass1")


async def create_user_in_db(
    db: AsyncSession,
    *,
    email: str,
    password: str = "ValidPass1",
    user_name: Optional[str] = None,
    verified: bool = True,
    is_admin: bool = False,
    is_expert: bool = False,
) -> User:
    """Insert a real user record directly into the test database."""
    pw_hash = (
        _DEFAULT_TEST_PASSWORD_HASH
        if password == "ValidPass1"
        else AuthService.hash_password(password)
    )
    user = User(
        u_id=uuid.uuid4(),
        email=email.lower(),
        user_name=user_name or email.split("@")[0],
        password=pw_hash,
        email_verified=1 if verified else 0,
        is_active=1,
        is_admin=1 if is_admin else 0,
        is_expert=1 if is_expert else 0,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


def auth_headers_for(user: User) -> dict[str, str]:
    """Create a real HS256 Bearer token header for an existing user."""
    token = AuthService.create_access_token({"sub": str(user.u_id), "email": user.email})
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def user_and_headers(test_db: AsyncSession) -> tuple[User, dict[str, str]]:
    """Create a verified standard user and valid Authorization headers."""
    user = await create_user_in_db(test_db, email="alice@example.com", user_name="alice")
    return user, auth_headers_for(user)


@pytest_asyncio.fixture
async def other_user_and_headers(test_db: AsyncSession) -> tuple[User, dict[str, str]]:
    """Create a second verified user for multi-tenant isolation checks."""
    user = await create_user_in_db(test_db, email="bob@example.com", user_name="bob")
    return user, auth_headers_for(user)


@pytest_asyncio.fixture
async def admin_and_headers(test_db: AsyncSession) -> tuple[User, dict[str, str]]:
    """Create an admin user for admin-only endpoints."""
    user = await create_user_in_db(
        test_db, email="admin@example.com", user_name="admin", is_admin=True, is_expert=True
    )
    return user, auth_headers_for(user)


@pytest.fixture
def temp_datasets_dir(tmp_path: Path, monkeypatch) -> Path:
    """Direct dataset file uploads/writes into a per-test temp directory."""
    from app.api.v1 import datasets as datasets_api

    monkeypatch.setattr(datasets_api, "DATASETS_DIR", str(tmp_path))
    return tmp_path
