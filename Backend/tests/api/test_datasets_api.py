"""Real API & DB tests for dataset CSV upload, listing, row filtering, rename, tasks, and validation."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database_models import CSVData, Dataset, Metadata, Template


async def _seed_template(
    db: AsyncSession, user_id: uuid.UUID, *, status_val: str = "draft", name: str = "Orders API"
) -> Template:
    tpl = Template(
        t_id=uuid.uuid4(),
        u_id=user_id,
        api_name=name,
        description=" ".join(["api"] * 505),
        base_url="https://api.example.com",
        endpoint="/v1/orders",
        method="POST",
        json_schema={"type": "object", "properties": {"id": {"type": "string"}}},
        domain_tags=["commerce"],
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(tpl)
    await db.flush()
    db.add(
        Metadata(
            m_id=uuid.uuid4(),
            u_id=user_id,
            t_id=tpl.t_id,
            status=status_val,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    await db.commit()
    await db.refresh(tpl)
    return tpl


@pytest.mark.asyncio
async def test_upload_csv_stores_dataset_and_rows_and_filters_by_scenario(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, temp_datasets_dir, monkeypatch
):
    from app.api.v1 import datasets as datasets_api

    # Avoid spawning background Ollama embedding network calls during upload CRUD test.
    async def _noop_embed(*_args, **_kwargs):
        return None

    monkeypatch.setattr(datasets_api, "embed_uploaded_dataset", _noop_embed)

    user, headers = user_and_headers
    tpl = await _seed_template(test_db, user.u_id, status_val="approved")

    csv_content = (
        "query,api,endpoint,request,response,scenario_type,test_category,notes\n"
        '"create order 1",Orders API,/v1/orders,"{""id"": ""1""}","{""ok"": true}",valid,happy,n1\n'
        '"edge case empty",Orders API,/v1/orders,"{""id"": """"}","{""ok"": false}",edge_case,boundary,n2\n'
    ).encode("utf-8")

    # Path traversal in client filename must never escape temp_datasets_dir.
    resp = await client.post(
        f"/api/v1/datasets/upload?template_id={tpl.t_id}",
        files={"file": ("../../evil.csv", csv_content, "text/csv")},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    dataset_id = body["dataset_id"]
    task_id = body["task_id"]
    assert list(temp_datasets_dir.glob("upload_*.csv"))

    ds = (
        await test_db.execute(select(Dataset).where(Dataset.dataset_id == uuid.UUID(dataset_id)))
    ).scalar_one()
    assert ds.total_rows == 2
    assert ds.t_id == tpl.t_id

    rows_db = (
        await test_db.execute(select(CSVData).where(CSVData.dataset_id == ds.dataset_id))
    ).scalars().all()
    assert len(rows_db) == 2

    listed = await client.get("/api/v1/datasets/db/list", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    filtered = await client.get(
        f"/api/v1/datasets/db/{dataset_id}/rows?scenario_type=edge_case",
        headers=headers,
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["rows"][0]["query"] == "edge case empty"

    tasks_resp = await client.get("/api/v1/datasets/tasks", headers=headers)
    assert tasks_resp.status_code == 200
    assert any(t["task_id"] == task_id for t in tasks_resp.json()["tasks"])


@pytest.mark.asyncio
async def test_upload_rejects_non_csv_and_foreign_template(
    client: AsyncClient, test_db: AsyncSession, user_and_headers, other_user_and_headers, temp_datasets_dir
):
    _, alice_headers = user_and_headers
    bob, _ = other_user_and_headers
    bob_tpl = await _seed_template(test_db, bob.u_id, name="Bob Only")

    bad_ext = await client.post(
        "/api/v1/datasets/upload",
        files={"file": ("payload.txt", b"hello", "text/plain")},
        headers=alice_headers,
    )
    assert bad_ext.status_code == 400

    foreign_tpl = await client.post(
        f"/api/v1/datasets/upload?template_id={bob_tpl.t_id}",
        files={"file": ("ok.csv", b"query\nhi\n", "text/csv")},
        headers=alice_headers,
    )
    assert foreign_tpl.status_code == 404


@pytest.mark.asyncio
async def test_rename_dataset_isolation_and_bad_uuid_400(
    client: AsyncClient,
    test_db: AsyncSession,
    user_and_headers,
    other_user_and_headers,
    temp_datasets_dir,
):
    alice, alice_headers = user_and_headers
    _, bob_headers = other_user_and_headers

    csv_path = temp_datasets_dir / "seed.csv"
    csv_path.write_text("query\nhello\n", encoding="utf-8")
    ds = Dataset(
        dataset_id=uuid.uuid4(),
        u_id=alice.u_id,
        name="Original Name",
        csv_path=str(csv_path),
        total_rows=1,
    )
    test_db.add(ds)
    await test_db.commit()

    renamed = await client.patch(
        f"/api/v1/datasets/db/{ds.dataset_id}/rename",
        json={"name": "Renamed Dataset"},
        headers=alice_headers,
    )
    assert renamed.status_code == 200
    assert renamed.json()["old_name"] == "Original Name"
    assert renamed.json()["new_name"] == "Renamed Dataset"

    # Cross-tenant access hides existence with 404; invalid UUID returns 400.
    assert (
        await client.patch(
            f"/api/v1/datasets/db/{ds.dataset_id}/rename",
            json={"name": "Stolen"},
            headers=bob_headers,
        )
    ).status_code == 404
    assert (
        await client.get("/api/v1/datasets/db/not-a-uuid", headers=alice_headers)
    ).status_code == 400


@pytest.mark.asyncio
async def test_generate_and_query_validation_errors(
    client: AsyncClient, test_db: AsyncSession, user_and_headers
):
    user, headers = user_and_headers
    draft = await _seed_template(test_db, user.u_id, status_val="draft")

    # Missing template -> 404
    missing_tpl = await client.post(
        "/api/v1/datasets/generate",
        json={
            "template_id": str(uuid.uuid4()),
            "num_examples": 10,
            "user_prompt": "valid scenarios",
        },
        headers=headers,
    )
    assert missing_tpl.status_code == 404

    # Unapproved draft template -> 403
    draft_tpl = await client.post(
        "/api/v1/datasets/generate",
        json={
            "template_id": str(draft.t_id),
            "num_examples": 10,
            "user_prompt": "valid scenarios",
        },
        headers=headers,
    )
    assert draft_tpl.status_code == 403

    # Malformed template UUID -> 400
    bad_tpl = await client.post(
        "/api/v1/datasets/generate",
        json={
            "template_id": "not-a-uuid",
            "num_examples": 10,
            "user_prompt": "valid scenarios",
        },
        headers=headers,
    )
    assert bad_tpl.status_code == 400

    # Too few examples -> 422
    too_few = await client.post(
        "/api/v1/datasets/generate",
        json={
            "template_id": str(draft.t_id),
            "num_examples": 2,
            "user_prompt": "valid scenarios",
        },
        headers=headers,
    )
    assert too_few.status_code == 422

    # Invalid UUID filter in semantic search -> 400 (not 500)
    bad_query = await client.post(
        "/api/v1/query/semantic-search",
        json={"query": "create order", "dataset_id": "not-a-uuid"},
        headers=headers,
    )
    assert bad_query.status_code == 400
