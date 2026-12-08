"""Tests for external LLM providers, embedding HTTP clients, and model discovery boundaries."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.llm import embeddings, model_discovery, provider_registry
from app.llm.embeddings import EmbeddingError, embed_texts
from app.llm.model_discovery import DiscoveryError, _openrouter_entry, check_base_url
from app.llm.provider_factory import LLMProviderFactory
from app.llm.providers.anthropic_provider import AnthropicProvider
from app.llm.providers.base import (
    AuthenticationError,
    ProviderError,
    RateLimitError,
    TransientError,
)
from app.llm.providers.custom_provider import CustomHTTPProvider
from app.llm.providers.google_provider import GoogleProvider
from app.llm.providers.huggingface_provider import HuggingFaceProvider
from app.llm.providers.ollama_provider import OllamaLLMProvider
from app.llm.providers.openai_provider import OpenAIProvider


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("factory_fn", "expected_path", "resp_body", "expected_text"),
    [
        (
            lambda: OpenAIProvider(model="gpt-4o-mini", api_key="sk-test"),
            "/chat/completions",
            {
                "choices": [{"message": {"content": "hello openai"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
            "hello openai",
        ),
        (
            lambda: AnthropicProvider(model="claude-3-5-sonnet-20241022", api_key="sk-ant"),
            "/v1/messages",
            {
                "content": [{"type": "text", "text": "hello claude"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 3},
            },
            "hello claude",
        ),
        (
            lambda: OllamaLLMProvider(model="llama3.2:3b", auto_pull=False),
            "/api/chat",
            {
                "message": {"content": "hello ollama"},
                "done_reason": "stop",
                "prompt_eval_count": 3,
                "eval_count": 2,
            },
            "hello ollama",
        ),
        (
            lambda: CustomHTTPProvider(model="local-vllm", base_url="http://localhost:8001/v1"),
            "/chat/completions",
            {"choices": [{"message": {"content": "hello custom"}, "finish_reason": "stop"}]},
            "hello custom",
        ),
    ],
)
async def test_http_llm_providers_parse_real_transport_responses(
    factory_fn, expected_path, resp_body, expected_text
):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json=resp_body)

    provider = factory_fn()
    provider._client = httpx.AsyncClient(
        base_url=provider.effective_base_url,
        transport=httpx.MockTransport(handler),
    )

    resp = await provider.generate("Ping", system_prompt="Be brief")
    await provider.close()

    assert seen["path"].endswith(expected_path)
    assert resp.content == expected_text
    assert resp.usage["total_tokens"] >= 0


@pytest.mark.asyncio
async def test_openai_provider_retries_429_and_succeeds(monkeypatch):
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429,
                headers={"retry-after": "1"},
                json={"error": {"message": "rate limit"}},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "recovered"}, "finish_reason": "stop"}]},
        )

    sleep = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleep)

    provider = OpenAIProvider(model="gpt-4o-mini", api_key="sk-test", max_retries=2)
    provider._client = httpx.AsyncClient(
        base_url=provider.effective_base_url,
        transport=httpx.MockTransport(handler),
    )

    resp = await provider.generate("Hi")
    await provider.close()

    assert resp.content == "recovered"
    assert calls["n"] == 2
    sleep.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "exc_cls", "expected_calls"),
    [
        (401, AuthenticationError, 1),  # Auth errors must not retry
        (429, RateLimitError, 2),       # Exhausts retries (1 initial + 1 retry)
        (500, TransientError, 2),       # Server errors exhaust retries
    ],
)
async def test_openai_provider_maps_external_http_failures(
    monkeypatch, status_code, exc_cls, expected_calls
):
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(status_code, json={"error": {"message": f"err-{status_code}"}})

    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    provider = OpenAIProvider(model="gpt-4o-mini", api_key="bad", max_retries=1)
    provider._client = httpx.AsyncClient(
        base_url=provider.effective_base_url,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(exc_cls):
        await provider.generate("Hi")
    await provider.close()
    assert calls["n"] == expected_calls


@pytest.mark.asyncio
async def test_openai_provider_handles_external_timeout(monkeypatch):
    def timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream timeout")

    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    provider = OpenAIProvider(model="gpt-4o-mini", api_key="sk-test", max_retries=1)
    provider._client = httpx.AsyncClient(
        base_url=provider.effective_base_url,
        transport=httpx.MockTransport(timeout_handler),
    )

    with pytest.raises(TransientError, match="timed out"):
        await provider.generate("Hi")
    await provider.close()


@pytest.mark.asyncio
async def test_google_and_huggingface_external_sdk_boundaries(monkeypatch):
    import google.generativeai as genai

    fake_response = SimpleNamespace(
        text="gemini answer",
        prompt_feedback=SimpleNamespace(block_reason=None),
        candidates=[
            SimpleNamespace(
                finish_reason="STOP",
                content=SimpleNamespace(parts=[SimpleNamespace(function_call=None)]),
            )
        ],
        usage_metadata=SimpleNamespace(
            prompt_token_count=3, candidates_token_count=2, total_token_count=5
        ),
    )
    fake_model = MagicMock()
    fake_model.generate_content = MagicMock(return_value=fake_response)
    monkeypatch.setattr(genai, "configure", MagicMock())
    monkeypatch.setattr(genai, "GenerativeModel", MagicMock(return_value=fake_model))

    google_p = GoogleProvider(model="gemini-2.5-flash", api_key="g-key")
    resp = await google_p.generate("Hello")
    assert resp.content == "gemini answer"
    assert resp.usage["total_tokens"] == 5

    def hf_handler(request: httpx.Request) -> httpx.Response:
        assert "/v1/chat/completions" in request.url.path
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "hf answer"}, "finish_reason": "stop"}]},
        )

    hf_p = HuggingFaceProvider(
        model="meta-llama/Llama-3.1-8B-Instruct",
        api_key="hf-key",
        base_url="https://router.huggingface.co",
    )
    hf_p._client = httpx.AsyncClient(
        base_url=hf_p.effective_base_url,
        transport=httpx.MockTransport(hf_handler),
    )
    hf_resp = await hf_p.generate("Hi")
    await hf_p.close()
    assert hf_resp.content == "hf answer"


def test_provider_factory_rejects_unknown_provider():
    with pytest.raises(ProviderError, match="not a chat provider"):
        LLMProviderFactory.create(provider_type="unknown-cloud", model="m", api_key="k")


def _serve_embeddings(handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(embeddings.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_embed_texts_nvidia_and_gemini_payloads():
    seen = {}

    def nvidia_handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ]
            },
        )

    with _serve_embeddings(nvidia_handler):
        vecs = await embed_texts("nvidia", "nvidia/nv-embedqa-e5-v5", ["a", "b"], api_key="nv-k")
    assert seen["url"] == "https://integrate.api.nvidia.com/v1/embeddings"
    assert seen["auth"] == "Bearer nv-k"
    assert vecs == [[1.0, 0.0], [0.0, 1.0]]

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers.get("x-goog-api-key") == "g-k"
        return httpx.Response(
            200,
            json={"embeddings": [{"values": [0.1, 0.2]} for _ in body["requests"]]},
        )

    with _serve_embeddings(gemini_handler):
        g_vecs = await embed_texts("google", "gemini-embedding-001", ["a", "b", "c"], api_key="g-k")
    assert len(g_vecs) == 3

    for spec in provider_registry.PROVIDERS:
        assert spec.api in embeddings._EMBEDDERS or not spec.embeddings, spec.id


@pytest.mark.asyncio
async def test_embed_texts_handles_429_401_and_missing_key(monkeypatch):
    def always_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "quota exceeded"}})

    monkeypatch.setattr(embeddings.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(embeddings, "MAX_RETRIES", 2)
    with _serve_embeddings(always_429):
        with pytest.raises(EmbeddingError) as rate_err:
            await embed_texts("google", "gemini-embedding-001", ["x"], api_key="k")
    assert rate_err.value.code == "RATE_LIMITED"

    with _serve_embeddings(lambda _r: httpx.Response(401, json={"error": {"message": "bad key"}})):
        with pytest.raises(EmbeddingError) as auth_err:
            await embed_texts("openai", "text-embedding-3-small", ["x"], api_key="bad")
    assert auth_err.value.code == "AUTH"

    with pytest.raises(EmbeddingError) as no_key_err:
        await embed_texts("openai", "text-embedding-3-small", ["x"])
    assert no_key_err.value.code == "NO_KEY"


def test_model_discovery_ssrf_guard_and_openrouter_pricing():
    with pytest.raises(DiscoveryError, match="not allowed"):
        check_base_url("custom", "http://169.254.169.254/latest/meta-data")

    with pytest.raises(DiscoveryError, match="http://"):
        check_base_url("custom", "ftp://example.com/v1")

    assert check_base_url("custom", "http://127.0.0.1:8080/v1") == "http://127.0.0.1:8080/v1"
    assert check_base_url("openai", "http://169.254.169.254") is None

    entry = _openrouter_entry(
        {
            "id": "meta-llama/llama-free",
            "name": "Llama Free",
            "context_length": 8192,
            "pricing": {"prompt": "0", "completion": "0"},
            "expiration_date": "2099-01-01",
        },
        kind="llm",
    )
    assert entry.is_free is True
    assert entry.shutdown_date is None
    assert model_discovery._classify_by_name("text-embedding-3-small") == "embedding"
