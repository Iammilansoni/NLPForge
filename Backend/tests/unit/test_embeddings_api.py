"""Unit tests for embeddings settings overview cross-checking catalogue auth health."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.api.v1 import embeddings as embeddings_api
from app.llm.embeddings import EmbeddingError
from app.services.model_access import EmbeddingSelection, ResolvedCredential


@pytest.mark.asyncio
async def test_overview_marks_rejected_deployment_key_disconnected():
    user = SimpleNamespace(u_id=uuid.uuid4())
    active = EmbeddingSelection("ollama", "nomic-embed-text", 768, is_default=True)

    async def fake_resolve(_db, _uid, provider):
        if provider == "google":
            return ResolvedCredential("google", "bad_key", None, "deployment")
        if provider == "ollama":
            return ResolvedCredential("ollama", None, None, "none-needed")
        raise EmbeddingError(f"No key for {provider}", "NO_KEY")

    fake_sources = [
        {
            "provider": "google",
            "scope": "shared",
            "last_error_code": "AUTH",
            "last_error": "Google Gemini rejected the API key. Check that it is correct and still active.",
        },
        {
            "provider": "ollama",
            "scope": "shared",
            "last_error_code": "UNREACHABLE",
            "last_error": "Ollama temporarily unreachable",
        },
    ]

    with (
        patch.object(embeddings_api, "active_embedding", AsyncMock(return_value=active)),
        patch.object(embeddings_api, "embedding_groups", AsyncMock(return_value=[])),
        patch.object(embeddings_api, "deployment_embedder_dimension", AsyncMock(return_value=768)),
        patch.object(embeddings_api, "list_catalog", AsyncMock(return_value=[])),
        patch.object(embeddings_api, "list_sources", AsyncMock(return_value=fake_sources)),
        patch.object(embeddings_api, "resolve_credential", side_effect=fake_resolve),
    ):
        overview = await embeddings_api._overview(db=AsyncMock(), user=user)

    by_id = {p["id"]: p for p in overview["providers"]}
    assert by_id["google"]["connected"] is False
    assert by_id["google"]["credential_source"] == "deployment"
    assert by_id["google"]["last_error_code"] == "AUTH"
    assert "rejected" in by_id["google"]["last_error"]
    # Non-AUTH errors or local none-needed providers stay connected
    assert by_id["ollama"]["connected"] is True
    assert by_id["ollama"]["last_error_code"] is None


@pytest.mark.asyncio
async def test_overview_respects_scope_when_user_has_working_connection():
    user = SimpleNamespace(u_id=uuid.uuid4())
    active = EmbeddingSelection("ollama", "nomic-embed-text", 768, is_default=True)

    async def fake_resolve(_db, _uid, provider):
        if provider == "google":
            return ResolvedCredential("google", "user_ok_key", None, "connection", "cfg-1", "My Google Key")
        raise EmbeddingError(f"No key for {provider}", "NO_KEY")

    # Shared deployment key failed AUTH, but user's own ("yours") key has no AUTH error
    fake_sources = [
        {"provider": "google", "scope": "shared", "last_error_code": "AUTH", "last_error": "Deployment key rejected"},
        {"provider": "google", "scope": "yours", "last_error_code": None, "last_error": None},
    ]

    with (
        patch.object(embeddings_api, "active_embedding", AsyncMock(return_value=active)),
        patch.object(embeddings_api, "embedding_groups", AsyncMock(return_value=[])),
        patch.object(embeddings_api, "deployment_embedder_dimension", AsyncMock(return_value=768)),
        patch.object(embeddings_api, "list_catalog", AsyncMock(return_value=[])),
        patch.object(embeddings_api, "list_sources", AsyncMock(return_value=fake_sources)),
        patch.object(embeddings_api, "resolve_credential", side_effect=fake_resolve),
    ):
        overview = await embeddings_api._overview(db=AsyncMock(), user=user)

    by_id = {p["id"]: p for p in overview["providers"]}
    assert by_id["google"]["connected"] is True
    assert by_id["google"]["credential_source"] == "connection"
    assert by_id["google"]["last_error_code"] is None
