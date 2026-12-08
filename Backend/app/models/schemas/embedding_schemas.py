"""Embedding status, error codes, and dataset search request schemas."""

from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class EmbeddingStatus(str, Enum):
    """Embedding job status."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class ErrorCode(str, Enum):
    """Standardized embedding error codes."""

    MODEL_MISMATCH = "MODEL_MISMATCH"
    DATASET_NOT_FOUND = "DATASET_NOT_FOUND"
    NOT_EMBEDDED = "NOT_EMBEDDED"
    EMBEDDING_IN_PROGRESS = "EMBEDDING_IN_PROGRESS"
    EMBEDDING_FAILED = "EMBEDDING_FAILED"
    INVALID_MODEL = "INVALID_MODEL"


class EmbeddingError(BaseModel):
    """Generic embedding error response."""

    error: str = Field(..., description="Error code from ErrorCode enum")
    message: str = Field(..., description="Human-readable error message")
    details: Optional[Dict[str, Any]] = Field(
        default=None, description="Additional error details"
    )


class SearchDatasetRequest(BaseModel):
    """Request to search dataset vectors."""

    dataset_id: str = Field(..., description="Dataset UUID (REQUIRED)")
    query: str = Field(..., description="Search query text")
    top_k: int = Field(default=10, ge=1, le=100, description="Number of results")
    filter_scenario_type: Optional[str] = Field(default=None)
    filter_test_category: Optional[str] = Field(default=None)
