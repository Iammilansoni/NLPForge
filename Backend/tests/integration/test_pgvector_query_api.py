"""PostgreSQL + pgvector end-to-end semantic search and dataset vector cleanup tests."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.postgres import AsyncSessionLocal
from app.core.tenancy import tenant_session
from app.main import app
from app.models.database_models import CSVData, Dataset, Metadata, Template, User, UserSettings
from app.services.auth_service import AuthService
from app.services.pgvector_store import PgVectorStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("DATABASE_URL", "").startswith("postgresql"),
        reason="pgvector semantic search requires PostgreSQL",
    ),
]

DIM = 384


@pytest.mark.asyncio
async def test_semantic_search_api_end_to_end_and_delete_dataset_cleanup(monkeypatch):
    from app.llm import embeddings as emb_mod
    from app.services import structured_extraction_service as ses_mod

    user_id = uuid.uuid4()
    tpl_id = uuid.uuid4()
    ds_id = uuid.uuid4()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Mock ONLY external HTTP boundaries: Ollama /api/embed & Ollama /api/generate.
    real_async_client = httpx.AsyncClient

    def _ollama_embed_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/embed")
        return httpx.Response(200, json={"embeddings": [[0.85] * DIM]})

    monkeypatch.setattr(
        emb_mod.httpx,
        "AsyncClient",
        lambda *a, **kw: real_async_client(
            *a,
            **{**kw, "transport": kw.get("transport") or httpx.MockTransport(_ollama_embed_handler)},
        ),
    )

    def _ollama_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": json.dumps({"order_id": "ORD-77"})})

    svc = ses_mod.get_structured_extraction_service()
    svc.breaker._client = lambda: None
    svc._client = real_async_client(transport=httpx.MockTransport(_ollama_handler))

    async with AsyncSessionLocal() as db:
        user = User(
            u_id=user_id,
            email=f"pgvec-{user_id.hex[:8]}@example.com",
            user_name=f"pgvec_{user_id.hex[:8]}",
            password=AuthService.hash_password("ValidPass1"),
            email_verified=1,
            is_active=1,
            created_at=now,
        )
        db.add(user)
        db.add(
            UserSettings(
                u_id=user_id,
                embedding_provider="ollama",
                default_embedding_model="test-vec",
                embedding_dimension=DIM,
                created_at=now,
            )
        )
        await db.commit()

    store = PgVectorStore()
    async with tenant_session(user_id) as tdb:
        tdb.add(
            Template(
                t_id=tpl_id,
                u_id=user_id,
                api_name="Cancel Order",
                description="Cancels an order",
                base_url="https://api.example.com",
                endpoint="/v1/orders/cancel",
                method="POST",
                json_schema={
                    "type": "object",
                    "required": ["order_id"],
                    "properties": {"order_id": {"type": "string"}},
                },
                domain_tags=["orders"],
                created_at=now,
            )
        )
        tdb.add(Metadata(m_id=uuid.uuid4(), u_id=user_id, t_id=tpl_id, status="approved", created_at=now))
        tdb.add(
            Dataset(
                dataset_id=ds_id,
                u_id=user_id,
                t_id=tpl_id,
                name="Orders Vector DS",
                csv_path="/tmp/orders.csv",
                embedding_provider="ollama",
                embedding_model="test-vec",
                embedding_dimension=DIM,
                embedding_status="completed",
                total_rows=1,
                embedded_rows=1,
                created_at=now,
            )
        )
        tdb.add(
            CSVData(
                csv_id=uuid.uuid4(),
                u_id=user_id,
                t_id=tpl_id,
                dataset_id=ds_id,
                query="Cancel order ORD-77",
                api_name="Cancel Order",
                endpoint="/v1/orders/cancel",
                is_embedded=1,
                created_at=now,
            )
        )
        await tdb.flush()
        await store.upsert_rows(
            tdb,
            [
                {
                    "dataset_id": str(ds_id),
                    "t_id": str(tpl_id),
                    "query": "Cancel order ORD-77",
                    "api_name": "Cancel Order",
                    "endpoint": "/v1/orders/cancel",
                    "method": "POST",
                    "request": {"order_id": "ORD-77"},
                    "response": {"cancelled": True},
                    "scenario_type": "valid",
                }
            ],
            [[0.85] * DIM],
            embedding_model="test-vec",
            dimension=DIM,
            embedding_provider="ollama",
        )

    token = AuthService.create_access_token({"sub": str(user_id), "email": user.email})
    headers = {"Authorization": f"Bearer {token}"}

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            search = await ac.post(
                "/api/v1/query/semantic-search",
                json={"query": "Please cancel order ORD-77", "dataset_id": str(ds_id), "top_k": 5},
                headers=headers,
            )
            assert search.status_code == 200
            data = search.json()
            assert data["success"] is True, f"semantic search failed: {data}"
            assert data["final_output"]["api_name"] == "Cancel Order"
            assert data["final_output"]["extracted_request_body"]["order_id"] == "ORD-77"

            deleted = await ac.delete(f"/api/v1/datasets/db/{ds_id}", headers=headers)
            assert deleted.status_code == 200
            assert deleted.json()["vectors_cleaned"] == 1
    finally:
        async with tenant_session(user_id) as tdb:
            await store.delete_by_dataset(tdb, ds_id)
        async with AsyncSessionLocal() as db:
            await db.execute(text("DELETE FROM users WHERE u_id = :u"), {"u": str(user_id)})
            await db.commit()
