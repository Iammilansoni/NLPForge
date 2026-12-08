"""Real API & DB tests for LLM configs, embedding settings, encryption key rotation, audit logs, and health."""

from __future__ import annotations

import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.encryption import decrypt_api_key
from app.models.database_models import LLMProviderConfig, UserSettings


@pytest.mark.asyncio
async def test_llm_config_crud_encryption_default_toggle_and_isolation(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, other_user_and_headers
):
    _, alice_headers = user_and_headers
    _, bob_headers = other_user_and_headers

    providers = await client.get("/api/v1/llm-config/providers", headers=alice_headers)
    assert providers.status_code == 200
    assert any(p["id"] == "openai" for p in providers.json().get("providers", providers.json()))

    # Unknown provider rejected cleanly.
    bad = await client.post(
        "/api/v1/llm-config",
        json={
            "name": "Bad One",
            "provider": "nonexistent-cloud",
            "model_name": "m1",
            "api_key": "k",
        },
        headers=alice_headers,
    )
    assert bad.status_code == 422

    # Create first (default) + second (non-default) config -> tests SQLite partial unique index too.
    r1 = await client.post(
        "/api/v1/llm-config",
        json={
            "name": "Alice OpenAI",
            "provider": "openai",
            "model_name": "gpt-4o-mini",
            "api_key": "sk-secret-key-9999",
            "is_default": True,
        },
        headers=alice_headers,
    )
    assert r1.status_code == 201
    c1 = r1.json()
    assert c1["has_api_key"] is True
    assert "9999" in (c1["api_key_masked"] or "")
    assert "sk-secret-key-9999" not in str(c1)

    db_row = (
        await test_db.execute(
            select(LLMProviderConfig).where(LLMProviderConfig.config_id == uuid.UUID(c1["config_id"]))
        )
    ).scalar_one()
    assert db_row.api_key_encrypted != "sk-secret-key-9999"
    assert decrypt_api_key(db_row.api_key_encrypted) == "sk-secret-key-9999"

    r2 = await client.post(
        "/api/v1/llm-config",
        json={
            "name": "Alice Groq",
            "provider": "groq",
            "model_name": "llama-3.1-8b-instant",
            "api_key": "gsk-secret-8888",
            "is_default": False,
        },
        headers=alice_headers,
    )
    assert r2.status_code == 201
    c2 = r2.json()

    # Cross-tenant modification forbidden (403).
    assert (
        await client.put(
            f"/api/v1/llm-config/{c1['config_id']}",
            json={"name": "Hijacked"},
            headers=bob_headers,
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/v1/llm-config/{c1['config_id']}", headers=bob_headers)
    ).status_code == 403

    # Switch default and delete second config.
    set_def = await client.post(
        f"/api/v1/llm-config/{c2['config_id']}/set-default", headers=alice_headers
    )
    assert set_def.status_code == 200
    assert (
        await client.delete(f"/api/v1/llm-config/{c1['config_id']}", headers=alice_headers)
    ).status_code == 200


@pytest.mark.asyncio
async def test_llm_config_test_connection_persists_result(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, monkeypatch
):
    from app.llm.providers.base import BaseLLMProvider

    _, headers = user_and_headers
    created = await client.post(
        "/api/v1/llm-config",
        json={
            "name": "Testable OpenAI",
            "provider": "openai",
            "model_name": "gpt-4o-mini",
            "api_key": "sk-test-conn",
            "is_default": True,
        },
        headers=headers,
    )
    config_id = created.json()["config_id"]

    # External HTTP provider boundary via httpx.MockTransport.
    async def _fake_get_http_client(self, *, base_url=None, headers=None):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
            )

        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=base_url or self.effective_base_url,
                headers=headers or {},
                transport=httpx.MockTransport(handler),
            )
        return self._client

    monkeypatch.setattr(BaseLLMProvider, "_get_http_client", _fake_get_http_client)

    tested = await client.post(f"/api/v1/llm-config/{config_id}/test", headers=headers)
    assert tested.status_code == 200
    assert tested.json()["success"] is True

    test_db.expire_all()
    row = (
        await test_db.execute(
            select(LLMProviderConfig).where(LLMProviderConfig.config_id == uuid.UUID(config_id))
        )
    ).scalar_one()
    assert row.last_test_success == 1
    assert row.last_tested_at is not None


@pytest.mark.asyncio
async def test_embedding_settings_put_measures_dim_and_delete_resets(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, monkeypatch
):
    from app.llm import embeddings

    user, headers = user_and_headers
    user_id = user.u_id

    # Save an OpenAI key first so PUT /embeddings/settings can resolve the credential cleanly.
    await client.post(
        "/api/v1/llm-config",
        json={
            "name": "My OpenAI",
            "provider": "openai",
            "model_name": "gpt-4o-mini",
            "api_key": "sk-embed-1234",
        },
        headers=headers,
    )

    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == "Bearer bad-key":
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]},
        )

    monkeypatch.setattr(
        embeddings.httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(handler), **kw),
    )

    # Chat-only provider returns 400 INVALID_MODEL.
    bad_prov = await client.put(
        "/api/v1/embeddings/settings",
        json={"provider": "anthropic", "model_id": "claude-3-5-sonnet"},
        headers=headers,
    )
    assert bad_prov.status_code == 400

    # Valid provider probes dimension from external response (len == 4) and saves UserSettings.
    ok = await client.put(
        "/api/v1/embeddings/settings",
        json={"provider": "openai", "model_id": "text-embedding-3-small"},
        headers=headers,
    )
    assert ok.status_code == 200
    assert ok.json()["active"]["provider"] == "openai"
    assert ok.json()["active"]["dimension"] == 4

    row = (
        await test_db.execute(select(UserSettings).where(UserSettings.u_id == user_id))
    ).scalar_one()
    assert row.embedding_dimension == 4

    reset = await client.delete("/api/v1/embeddings/settings", headers=headers)
    assert reset.status_code == 200
    test_db.expire_all()
    row = (
        await test_db.execute(select(UserSettings).where(UserSettings.u_id == user_id))
    ).scalar_one()
    assert row.embedding_provider is None


@pytest.mark.asyncio
async def test_rotate_encryption_key_requires_admin_and_reencrypts_rows(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, admin_and_headers
):
    admin, admin_headers = admin_and_headers
    admin_id = admin.u_id
    _, user_headers = user_and_headers

    await client.post(
        "/api/v1/llm-config",
        json={
            "name": "Rotate Target",
            "provider": "openai",
            "model_name": "gpt-4o-mini",
            "api_key": "sk-original-secret",
        },
        headers=admin_headers,
    )

    new_key = Fernet.generate_key().decode()
    assert (
        await client.post(
            "/api/v1/admin/rotate-encryption-key",
            json={"new_key": new_key},
            headers=user_headers,
        )
    ).status_code == 403

    bad_len = await client.post(
        "/api/v1/admin/rotate-encryption-key",
        json={"new_key": "short"},
        headers=admin_headers,
    )
    assert bad_len.status_code == 422

    rotated = await client.post(
        "/api/v1/admin/rotate-encryption-key",
        json={"new_key": new_key},
        headers=admin_headers,
    )
    assert rotated.status_code == 200
    assert rotated.json()["rotated_count"] == 1
    assert new_key not in rotated.text

    test_db.expire_all()
    cfg = (
        await test_db.execute(
            select(LLMProviderConfig).where(LLMProviderConfig.u_id == admin_id)
        )
    ).scalar_one()
    assert Fernet(new_key.encode()).decrypt(cfg.api_key_encrypted.encode()).decode() == "sk-original-secret"


@pytest.mark.asyncio
async def test_audit_logs_crud_tenant_isolation_and_health_stats(
    client: AsyncClient, user_and_headers, other_user_and_headers
):
    alice, alice_headers = user_and_headers
    bob, bob_headers = other_user_and_headers

    created = await client.post(
        "/api/v1/audit/logs",
        json={
            "action": "create_template",
            "resource_type": "template",
            "user_id": str(bob.u_id),  # Must be ignored in favor of authenticated user.
            "payload": {"note": "created in test"},
        },
        headers=alice_headers,
    )
    assert created.status_code == 200 and created.json()["success"] is True

    alice_logs = await client.get("/api/v1/audit/logs", headers=alice_headers)
    assert alice_logs.status_code == 200
    assert alice_logs.json()["total"] == 1
    assert alice_logs.json()["logs"][0]["user_id"] == str(alice.u_id)

    bob_logs = await client.get("/api/v1/audit/logs", headers=bob_headers)
    assert bob_logs.status_code == 200 and bob_logs.json()["total"] == 0

    audit_stats = await client.get("/api/v1/audit/stats", headers=alice_headers)
    assert audit_stats.status_code == 200
    assert audit_stats.json()["total_actions"] >= 1

    health = await client.get("/api/v1/health")
    assert health.status_code == 200
    assert "status" in health.json()

    stats = await client.get("/api/v1/stats", headers=alice_headers)
    assert stats.status_code == 200
    assert stats.json()["vector_store"] == "pgvector"
