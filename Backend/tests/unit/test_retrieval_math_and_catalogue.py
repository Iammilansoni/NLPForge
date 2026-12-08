"""Pure unit tests for BM25 lexical search, RRF fusion, pgvector formatting, and generator helpers."""

import pytest

from app.nlp.dataset_generator import EnterpriseDatasetGenerator
from app.nlp.fusion import fuse_result_rows, reciprocal_rank_fusion
from app.nlp.lexical_bm25 import BM25Index, tokenize
from app.services.pgvector_store import to_pgvector, vector_expression


def test_tokenize_splits_alphanumeric_identifiers():
    tokens = tokenize("Call pay_331 and SKU44 endpoint")
    assert "call" in tokens
    assert "pay" in tokens and "331" in tokens
    assert "sku44" in tokens and "sku" in tokens and "44" in tokens


def test_bm25_ranks_exact_identifier_match_first_and_handles_empty_query():
    corpus = [
        "create payment order for checkout flow",
        "check status of order pay_331 and refund invoice",
        "list catalog products and categories",
    ]
    index = BM25Index().build(corpus)
    hits = index.search("pay_331 status", top_k=3)
    assert hits[0][0] == 1
    assert hits[0][1] > 0
    assert index.search("", top_k=3) == []


def test_reciprocal_rank_fusion_combines_ranks_and_validates_weights():
    fused = reciprocal_rank_fusion(
        [["a", "b", "c"], ["b", "c", "d"]],
        k=60,
    )
    # "b" appears at rank 2 + rank 1, beating single-list rank 1 ("a").
    assert fused[0][0] == "b"

    with pytest.raises(ValueError, match="weights"):
        reciprocal_rank_fusion([["a"], ["b"]], weights=[1.0])


def test_fuse_result_rows_preserves_metadata_and_tracks_sources():
    vec_rows = [
        {"redis_key": "r1", "api_name": "Orders", "score": 0.9},
        {"redis_key": "r2", "api_name": "Users", "score": 0.8},
    ]
    lex_rows = [
        {"redis_key": "r2", "api_name": "Users", "bm25": 4.2},
        {"redis_key": "r3", "api_name": "Billing", "bm25": 3.1},
    ]

    rows = fuse_result_rows(vec_rows, lex_rows, top_k=3)
    assert [r["redis_key"] for r in rows] == ["r2", "r1", "r3"]
    assert rows[0]["fusion_sources"] == ["vector", "lexical"]
    assert rows[1]["fusion_sources"] == ["vector"]
    assert rows[0]["rrf_score"] > rows[1]["rrf_score"]


@pytest.mark.parametrize(
    ("dim", "expected_col", "expected_cast"),
    [
        (384, "embedding::vector(384)", "vector"),
        (2000, "embedding::vector(2000)", "vector"),
        (2001, "embedding::halfvec(2001)", "halfvec"),
        (4000, "embedding::halfvec(4000)", "halfvec"),
    ],
)
def test_vector_expression_selects_pgvector_cast_by_dimension(
    dim, expected_col, expected_cast
):
    assert vector_expression(dim) == (expected_col, expected_cast)


def test_to_pgvector_formats_float_sequence():
    assert to_pgvector([0.5, -1.25, 0.0]) == "[0.5,-1.25,0]"


def test_dataset_generator_prompt_and_json_fence_parsing():
    gen = EnterpriseDatasetGenerator()
    tpl = {
        "api_name": "Create Order",
        "method": "POST",
        "endpoint": "/v1/orders",
        "base_url": "https://api.example.com",
        "description": "Creates a customer purchase order.",
        "domain_tags": ["commerce"],
        "parameters": [{"name": "amount", "type": "number", "required": True}],
        "json_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "sample_requests": [{"amount": 10}],
        "sample_responses": [{"id": "ord_1"}],
    }
    prompt = gen._build_user_prompt(
        "Include currency typos",
        5,
        ["edge"],
        tpl,
    )
    assert "Creates a customer purchase order." in prompt
    assert "Include currency typos" in prompt

    raw = 'Here you go:\n```json\n[{"query": "order 50", "scenario_type": "valid"}]\n```'
    parsed = gen._extract_json_from_response(raw)
    assert isinstance(parsed, list)
    assert parsed[0]["query"] == "order 50"
