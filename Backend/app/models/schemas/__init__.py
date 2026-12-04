"""
Pydantic Schemas for PostgreSQL Models
All request/response validation schemas organized by domain
"""

# Auth schemas
from .auth_schemas import (
    ChangePasswordRequest,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    Token,
    TokenData,
    UserBase,
    UserCreate,
    UserLogin,
    UserResponse,
    VerifyEmailRequest,
)

# Common schemas
from .common_schemas import (
    ErrorResponse,
    HealthResponse,
    MessageResponse,
)

# Embedding schemas
from .embedding_schemas import (
    DatasetEmbeddingStatus,
    DatasetInfo,
    EmbeddingCreate,
    EmbeddingError,
    EmbeddingResponse,
    EmbeddingStatus,
    EmbeddingTask,
    EmbedProgressResponse,
    ErrorCode,
    ModelMismatchError,
    ReembedDatasetRequest,
    ReembedDatasetResponse,
    SearchDatasetRequest,
    SearchDatasetResponse,
    SearchResult,
    VectorSearchRequest,
    VectorSearchResult,
)

# Template schemas
from .template_schemas import (
    ExpectedResponseCreate,
    ExpectedResponseResponse,
    MetadataCreate,
    MetadataResponse,
    ParameterCreate,
    ParameterResponse,
    TemplateCreate,
    TemplateResponse,
    TemplateUpdate,
)

__all__ = [
    # Auth
    "UserBase",
    "UserCreate",
    "UserLogin",
    "UserResponse",
    "Token",
    "TokenData",
    "ForgotPasswordRequest",
    "ResetPasswordRequest",
    "ChangePasswordRequest",
    "VerifyEmailRequest",
    # Templates
    "TemplateCreate",
    "TemplateUpdate",
    "TemplateResponse",
    "ParameterCreate",
    "ParameterResponse",
    "ExpectedResponseCreate",
    "ExpectedResponseResponse",
    "MetadataCreate",
    "MetadataResponse",
    # Embeddings
    "EmbeddingCreate",
    "EmbeddingResponse",
    "VectorSearchRequest",
    "VectorSearchResult",
    "EmbeddingStatus",
    "ErrorCode",
    "ModelMismatchError",
    "EmbeddingError",
    "DatasetInfo",
    "DatasetEmbeddingStatus",
    "ReembedDatasetRequest",
    "SearchDatasetRequest",
    "ReembedDatasetResponse",
    "SearchResult",
    "SearchDatasetResponse",
    "EmbedProgressResponse",
    "EmbeddingTask",
    # Common
    "ErrorResponse",
    "MessageResponse",
    "HealthResponse",
]
