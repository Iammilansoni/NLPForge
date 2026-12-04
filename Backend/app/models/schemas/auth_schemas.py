"""
Auth Schemas - User authentication and authorization
Matches: users table
"""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, ValidationInfo, field_validator


def _check_passwords_match(confirm: str, info: ValidationInfo, field: str = "password") -> str:
    if field in info.data and confirm != info.data[field]:
        raise ValueError("Passwords do not match")
    return confirm


class UserBase(BaseModel):
    """Base user schema"""
    model_config = ConfigDict(populate_by_name=True)

    email: EmailStr
    username: str = Field(..., min_length=3, max_length=50, alias="user_name")


class UserCreate(UserBase):
    """User registration schema"""
    password: str = Field(..., min_length=8, max_length=100)
    confirm_password: str = Field(..., min_length=8, max_length=100)

    @field_validator("confirm_password")
    @classmethod
    def passwords_match(cls, v: str, info: ValidationInfo) -> str:
        return _check_passwords_match(v, info, "password")

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.islower() for c in v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        return v


class UserLogin(BaseModel):
    """User login schema"""
    email: EmailStr
    password: str


class GoogleAuthRequest(BaseModel):
    """Body for POST /auth/google: the ID token from Google Identity Services'
    Sign In With Google button (the `credential` field of its callback)."""
    credential: str = Field(..., min_length=1)


class UserResponse(BaseModel):
    """User response schema"""
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    user_id: str
    email: EmailStr
    username: str
    is_expert: bool = False
    is_admin: bool = False
    created_at: datetime

    @classmethod
    def model_validate(cls, obj):
        """Custom validation to handle UUID conversion"""
        if hasattr(obj, 'u_id'):
            data = {
                'user_id': str(obj.u_id),
                'email': obj.email,
                'username': obj.user_name or obj.email.split('@')[0],
                'is_expert': bool(getattr(obj, 'is_expert', 0)),
                'is_admin': bool(getattr(obj, 'is_admin', 0)),
                'created_at': obj.created_at
            }
            return cls(**data)
        return super().model_validate(obj)


class PromoteExpertRequest(BaseModel):
    """Admin-only request to grant expert status to a user"""
    email: EmailStr


class Token(BaseModel):
    """JWT token response"""
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    user: UserResponse


class AuthCookieResponse(BaseModel):
    """Response for cookie-based auth: tokens are in HttpOnly cookies, body has user only."""
    user: UserResponse
    # Registration only: {"email_sent": bool, "code": str | None}. The code is
    # present only when the server has no SMTP settings.
    verification: Optional[dict] = None


class TokenData(BaseModel):
    """Token payload data"""
    email: Optional[str] = None
    user_id: Optional[str] = None


class ForgotPasswordRequest(BaseModel):
    """Forgot password request"""
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    """Reset password request"""
    token: str
    new_password: str = Field(..., min_length=8, max_length=100)
    confirm_password: str = Field(..., min_length=8, max_length=100)

    @field_validator("confirm_password")
    @classmethod
    def passwords_match(cls, v: str, info: ValidationInfo) -> str:
        return _check_passwords_match(v, info, "new_password")


class ChangePasswordRequest(BaseModel):
    """Change password request"""
    current_password: str
    new_password: str = Field(..., min_length=8, max_length=100)
    confirm_password: str = Field(..., min_length=8, max_length=100)

    @field_validator("confirm_password")
    @classmethod
    def passwords_match(cls, v: str, info: ValidationInfo) -> str:
        return _check_passwords_match(v, info, "new_password")


class VerifyEmailRequest(BaseModel):
    """Email verification request"""
    token: str


class RefreshTokenRequest(BaseModel):
    """Refresh token request"""
    refresh_token: str


class ProfileUpdateRequest(BaseModel):
    """Authenticated user profile update request"""
    username: str = Field(..., min_length=3, max_length=50)

    @field_validator("username")
    @classmethod
    def clean_username(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 3:
            raise ValueError("Username must be at least 3 characters")
        return cleaned
