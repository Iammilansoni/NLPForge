"""Unit tests for rule-based and LLM-assisted slot extraction."""

from __future__ import annotations

import json
from typing import Any, Dict

import httpx
import pytest

from app.services.structured_extraction_service import StructuredExtractionService

FLIGHT_SCHEMA = {
    "type": "object",
    "required": ["destination", "passengers", "departure_date"],
    "properties": {
        "destination": {"type": "string"},
        "passengers": {"type": "integer"},
        "departure_date": {"type": "string", "format": "date"},
        "cabin": {"type": "string", "enum": ["economy", "business", "first"]},
        "nonstop": {"type": "boolean"},
    },
}

USER_SCHEMA = {
    "type": "object",
    "required": ["email", "age", "role", "currency"],
    "properties": {
        "email": {"type": "string", "format": "email"},
        "age": {"type": "integer"},
        "role": {"type": "string", "enum": ["admin", "viewer", "editor"]},
        "currency": {"type": "string"},
    },
}


class _FakeLLM:
    """Stub implementing the external ExtractionLLM protocol."""

    def __init__(self, answers: list[str] | Exception) -> None:
        self.name = "fake/test-model"
        self.calls: list[str] = []
        self._answers = answers

    async def generate_json(self, prompt: str, _schema: Dict[str, Any]) -> str:
        self.calls.append(prompt)
        if isinstance(self._answers, Exception):
            raise self._answers
        return self._answers.pop(0)


@pytest.mark.asyncio
async def test_rules_extract_grounded_scalars_without_calling_llm():
    svc = StructuredExtractionService()
    llm = _FakeLLM(["{}"])

    res = await svc.extract(
        "Email alice@example.com, age 29, role admin, currency USD",
        USER_SCHEMA,
        llm=llm,
    )
    assert res.ok is True
    assert res.values == {
        "email": "alice@example.com",
        "age": 29,
        "role": "admin",
        "currency": "USD",
    }
    assert res.attempts == 0
    assert llm.calls == []


@pytest.mark.asyncio
async def test_hybrid_asks_llm_only_for_missing_fields_and_verifies_grounding():
    svc = StructuredExtractionService()
    llm = _FakeLLM([json.dumps({"destination": "Tokyo", "departure_date": "2026-09-14"})])

    res = await svc.extract(
        "Book 2 business tickets to Tokyo leaving 2026-09-14",
        FLIGHT_SCHEMA,
        api_name="Book Flight",
        endpoint="/flights/book",
        llm=llm,
    )
    assert res.ok is True
    assert res.values["destination"] == "Tokyo"
    assert res.values["passengers"] == 2
    assert res.values["departure_date"] == "2026-09-14"
    assert res.values["cabin"] == "business"
    assert res.fields["passengers"]["source"] == "rule"
    assert res.fields["destination"]["source"] == "llm"


@pytest.mark.asyncio
async def test_hybrid_rejects_ungrounded_llm_hallucination():
    svc = StructuredExtractionService()
    # "Paris" does not appear anywhere in the user query.
    llm = _FakeLLM([json.dumps({"destination": "Paris"})])

    res = await svc.extract(
        "Need 1 flight leaving 2026-10-01 please check availability",
        FLIGHT_SCHEMA,
        llm=llm,
    )
    assert res.ok is False
    assert "destination" not in res.values
    assert "destination" in res.unverified
    assert "destination" in res.missing_required


@pytest.mark.asyncio
async def test_hybrid_repairs_invalid_json_once_then_succeeds():
    svc = StructuredExtractionService()
    llm = _FakeLLM(["not-json", json.dumps({"destination": "Berlin", "departure_date": "2026-11-05"})])

    res = await svc.extract(
        "Send 2 flyers to Berlin on 2026-11-05",
        FLIGHT_SCHEMA,
        llm=llm,
    )
    assert res.ok is True
    assert res.values["destination"] == "Berlin"
    assert len(llm.calls) == 2
    assert "not valid JSON" in llm.calls[1]


@pytest.mark.asyncio
async def test_rules_strategy_reports_missing_required_fields():
    svc = StructuredExtractionService()
    res = await svc.extract("Book 2 tickets", FLIGHT_SCHEMA, strategy="rules")
    assert res.ok is False
    assert set(res.missing_required) == {"destination", "departure_date"}


@pytest.mark.asyncio
async def test_empty_schema_returns_empty_ok_result():
    svc = StructuredExtractionService()
    res = await svc.extract("hello", {"type": "object", "properties": {}})
    assert res.ok is True
    assert res.values == {}


@pytest.mark.asyncio
async def test_llm_only_uses_ollama_http_transport_and_sanitises_schema():
    seen_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "response": json.dumps(
                    {
                        "destination": "Osaka",
                        "passengers": 1,
                        "departure_date": "2026-12-01",
                    }
                )
            },
        )

    svc = StructuredExtractionService(model="test-model")
    svc.breaker._client = lambda: None
    svc._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    res = await svc.extract(
        "Fly 1 person to Osaka on 2026-12-01",
        FLIGHT_SCHEMA,
        strategy="llm",
    )
    await svc._client.aclose()

    assert res.ok is True
    assert res.values["destination"] == "Osaka"
    assert len(seen_payloads) == 1
    assert "required" not in seen_payloads[0]["format"]


@pytest.mark.asyncio
async def test_ollama_http_error_or_bad_json_degrades_gracefully():
    def failing_ollama(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="ollama overloaded")

    svc = StructuredExtractionService(model="test-model")
    svc.breaker._client = lambda: None
    svc._client = httpx.AsyncClient(transport=httpx.MockTransport(failing_ollama))

    res = await svc.extract(
        "Need 1 flight leaving 2026-10-01 to Madrid",
        FLIGHT_SCHEMA,
        llm=_FakeLLM(ConnectionError("primary down")),
    )
    await svc._client.aclose()

    assert res.degraded is True
    assert res.values["passengers"] == 1
    assert "departure_date" in res.missing_required
