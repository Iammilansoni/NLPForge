"""Standardized API response and error envelopes."""

from datetime import datetime, timezone
from typing import List, Optional

from pydantic import BaseModel, Field


class ResponseMeta(BaseModel):
    """Metadata attached to API responses."""

    request_id: Optional[str] = None
    trace_id: Optional[str] = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ErrorDetail(BaseModel):
    """Machine-readable error descriptor included in all error responses."""

    code: str
    category: str
    request_id: Optional[str] = None
    trace_id: Optional[str] = None
    user_message: str
    developer_message: Optional[str] = None
    recovery_suggestions: List[str] = Field(default_factory=list)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ErrorResponse(BaseModel):
    """Standard error envelope returned by failing API calls."""

    success: bool = False
    error: ErrorDetail

    @property
    def detail(self) -> str:
        return self.error.user_message


class MessageResponse(BaseModel):
    """Lightweight success response carrying a human message."""

    success: bool = True
    message: str
    meta: ResponseMeta = Field(default_factory=ResponseMeta)
