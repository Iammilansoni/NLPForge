"""Real API & DB tests for template builder CRUD, strict validation, review workflow, and visibility."""

from __future__ import annotations

from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database_models import AuditLog, Metadata, Parameter, Template

VALID_DESCRIPTION = " ".join(["telecom"] * 510)


def _valid_template_payload(name: str = "Provision SIM") -> dict:
    return {
        "api_name": name,
        "description": VALID_DESCRIPTION,
        "base_url": "https://api.example.com",
        "endpoint": "/v1/sim/provision",
        "method": "POST",
        "parameters": [
            {
                "name": "iccid",
                "type": "string",
                "required": True,
                "example": "8901234567890",
                "description": "Unique SIM integrated circuit card identifier",
            }
        ],
        "sample_requests": [
            {"scenario": "valid", "request": {"iccid": "8901234567890"}},
            {"scenario": "edge_case", "request": {"iccid": "0000000000001"}},
            {"scenario": "error_case", "request": {"iccid": ""}},
        ],
        "sample_responses": [
            {"status": 200, "body": {"activated": True}},
            {"status": 202, "body": {"queued": True}},
            {"status": 400, "body": {"error": "invalid iccid"}},
        ],
        "json_schema": {
            "type": "object",
            "required": ["iccid"],
            "properties": {"iccid": {"type": "string"}},
        },
        "response_schema": {"type": "object", "properties": {"activated": {"type": "boolean"}}},
        "domain_tags": ["telecom", "sim"],
    }


@pytest.mark.asyncio
async def test_create_draft_and_list_filters(
    client: AsyncClient, test_db: AsyncSession, user_and_headers
):
    user, headers = user_and_headers

    draft_resp = await client.post(
        "/api/v1/templates/draft",
        json={
            "api_name": "Draft Telecom API",
            "endpoint": "/v1/draft",
            "method": "GET",
            "domain_tags": ["telecom"],
            "parameters": [
                {
                    "name": "id",
                    "type": "string",
                    "required": True,
                    "example": "42",
                    "description": "Resource ID",
                }
            ],
        },
        headers=headers,
    )
    assert draft_resp.status_code == 200
    draft_data = draft_resp.json()
    assert draft_data["status"] == "draft"
    assert draft_data["user_id"] == str(user.u_id)

    tid = UUID(draft_data["template_id"])
    meta = (await test_db.execute(select(Metadata).where(Metadata.t_id == tid))).scalar_one()
    params = (
        await test_db.execute(select(Parameter).where(Parameter.t_id == tid))
    ).scalars().all()
    assert meta.status == "draft"
    assert len(params) == 1 and params[0].name == "id"

    listed = await client.get(
        "/api/v1/templates/?status_filter=draft&domain_tag=telecom", headers=headers
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    stats = await client.get("/api/v1/templates/stats", headers=headers)
    assert stats.status_code == 200
    assert stats.json()["total_templates"] == 1
    assert stats.json()["by_status"]["draft"] == 1


@pytest.mark.asyncio
async def test_strict_create_rejects_incomplete_payload_and_allows_complete(
    client: AsyncClient, user_and_headers
):
    _, headers = user_and_headers

    bad = _valid_template_payload()
    bad["description"] = "too short description"
    r_bad = await client.post("/api/v1/templates/", json=bad, headers=headers)
    assert r_bad.status_code == 422

    r_ok = await client.post("/api/v1/templates/", json=_valid_template_payload(), headers=headers)
    assert r_ok.status_code == 201
    assert r_ok.json()["api_name"] == "Provision SIM"


@pytest.mark.asyncio
async def test_template_cross_tenant_isolation_and_bad_uuid_400(
    client: AsyncClient, user_and_headers, other_user_and_headers
):
    _, alice_headers = user_and_headers
    _, bob_headers = other_user_and_headers

    created = await client.post(
        "/api/v1/templates/draft", json={"api_name": "Alice Private"}, headers=alice_headers
    )
    tid = created.json()["template_id"]

    # Cross-tenant reads/mutations return 404 (never leaking resource existence).
    assert (await client.get(f"/api/v1/templates/{tid}", headers=bob_headers)).status_code == 404
    assert (
        await client.put(
            f"/api/v1/templates/{tid}", json={"api_name": "Hacked"}, headers=bob_headers
        )
    ).status_code == 404
    assert (await client.delete(f"/api/v1/templates/{tid}", headers=bob_headers)).status_code == 404

    # Invalid UUID format returns 400 (not 500) across GET/PUT/DELETE/submit/approve.
    for method, url in (
        ("GET", "/api/v1/templates/not-a-uuid"),
        ("PUT", "/api/v1/templates/not-a-uuid"),
        ("DELETE", "/api/v1/templates/not-a-uuid"),
        ("POST", "/api/v1/templates/not-a-uuid/submit"),
        ("POST", "/api/v1/templates/not-a-uuid/approve"),
    ):
        resp = await client.request(
            method,
            url,
            json={} if method in ("PUT", "POST") else None,
            headers=alice_headers,
        )
        assert resp.status_code == 400, f"{method} {url} -> {resp.status_code}"


@pytest.mark.asyncio
async def test_validate_endpoint_distinguishes_draft_and_complete_templates(
    client: AsyncClient, user_and_headers
):
    _, headers = user_and_headers

    draft = await client.post(
        "/api/v1/templates/draft", json={"api_name": "Incomplete"}, headers=headers
    )
    v1 = await client.get(
        f"/api/v1/templates/{draft.json()['template_id']}/validate", headers=headers
    )
    assert v1.status_code == 200
    assert v1.json()["is_valid"] is False
    assert v1.json()["can_generate_dataset"] is False
    assert len(v1.json()["errors"]) >= 4

    full = await client.post("/api/v1/templates/", json=_valid_template_payload(), headers=headers)
    v2 = await client.get(
        f"/api/v1/templates/{full.json()['template_id']}/validate", headers=headers
    )
    assert v2.status_code == 200
    assert v2.json()["is_valid"] is True
    assert v2.json()["can_generate_dataset"] is False  # Still in draft until approved.


@pytest.mark.asyncio
async def test_review_reject_resubmit_and_approve_state_machine(
    client: AsyncClient, test_db: AsyncSession, user_and_headers
):
    _, headers = user_and_headers

    # Submitting an incomplete draft fails with 400 validation detail.
    bad_draft = await client.post(
        "/api/v1/templates/draft", json={"api_name": "Too Sparse"}, headers=headers
    )
    bad_sub = await client.post(
        f"/api/v1/templates/{bad_draft.json()['template_id']}/submit", headers=headers
    )
    assert bad_sub.status_code == 400

    # Complete draft goes through submit -> review (locks edits & deletes) -> reject -> resubmit -> approve.
    created = await client.post(
        "/api/v1/templates/", json=_valid_template_payload("Order API"), headers=headers
    )
    tid = created.json()["template_id"]

    sub = await client.post(f"/api/v1/templates/{tid}/submit", headers=headers)
    assert sub.status_code == 200 and sub.json()["status"] == "review"

    assert (
        await client.put(
            f"/api/v1/templates/{tid}", json={"api_name": "Locked"}, headers=headers
        )
    ).status_code == 403
    assert (await client.delete(f"/api/v1/templates/{tid}", headers=headers)).status_code == 403

    rej = await client.post(
        f"/api/v1/templates/{tid}/reject",
        json={"rejection_reason": "Add explicit timeout assertion"},
        headers=headers,
    )
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"

    # Rejected templates become editable again and can re-enter review.
    edit = await client.put(
        f"/api/v1/templates/{tid}", json={"api_name": "Order API v2"}, headers=headers
    )
    assert edit.status_code == 200 and edit.json()["api_name"] == "Order API v2"

    assert (await client.post(f"/api/v1/templates/{tid}/submit", headers=headers)).status_code == 200
    app_resp = await client.post(f"/api/v1/templates/{tid}/approve", headers=headers)
    assert app_resp.status_code == 200 and app_resp.json()["status"] == "approved"

    # Second approve returns 400.
    assert (await client.post(f"/api/v1/templates/{tid}/approve", headers=headers)).status_code == 400

    # Verify DB timestamps & audit rows were persisted cleanly.
    meta = (
        await test_db.execute(select(Metadata).where(Metadata.t_id == UUID(tid)))
    ).scalar_one()
    assert meta.status == "approved"
    assert meta.submitted_at is not None and meta.rejected_at is not None and meta.approved_at is not None

    audit_actions = {
        row.action
        for row in (
            await test_db.execute(select(AuditLog).where(AuditLog.resource_id == UUID(tid)))
        )
        .scalars()
        .all()
    }
    assert {
        "template_submitted_for_review",
        "template_rejected",
        "template_approved",
    } <= audit_actions


@pytest.mark.asyncio
async def test_visibility_disable_enable_and_toggle_and_draft_delete(
    client: AsyncClient, test_db: AsyncSession, user_and_headers
):
    _, headers = user_and_headers

    tid = (
        await client.post("/api/v1/templates/", json=_valid_template_payload(), headers=headers)
    ).json()["template_id"]
    await client.post(f"/api/v1/templates/{tid}/submit", headers=headers)
    await client.post(f"/api/v1/templates/{tid}/approve", headers=headers)

    dis = await client.post(f"/api/v1/templates/{tid}/disable", headers=headers)
    assert dis.status_code == 200 and dis.json()["status"] == "draft"
    assert (
        await client.post(f"/api/v1/templates/{tid}/disable", headers=headers)
    ).status_code == 400

    en = await client.post(f"/api/v1/templates/{tid}/enable", headers=headers)
    assert en.status_code == 200 and en.json()["status"] == "approved"

    tog_off = await client.post(f"/api/v1/templates/{tid}/toggle-visibility", headers=headers)
    assert tog_off.status_code == 200 and tog_off.json()["status"] == "draft"

    # Reverted to draft -> can now be deleted cleanly (cascading Metadata).
    deleted = await client.delete(f"/api/v1/templates/{tid}", headers=headers)
    assert deleted.status_code == 204
    assert (
        await test_db.execute(select(Template).where(Template.t_id == UUID(tid)))
    ).scalar_one_or_none() is None
