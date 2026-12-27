"""
User model for authentication system.
"""

from pydantic import BaseModel, EmailStr, Field
from typing import Any, List, Literal, Optional
from datetime import datetime


class User(BaseModel):
    """User account model"""
    user_id: str
    email: EmailStr
    password_hash: str
    account_type: str = "free"  # free, paid, superadmin
    company_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class UserCreate(BaseModel):
    """User registration request"""
    email: EmailStr
    password: str
    company_name: Optional[str] = None
    # Cloudflare Turnstile token from the landing widget (action "signup").
    # Checked by app.services.turnstile before the account is created.
    turnstile_token: Optional[str] = None
    # Optional first-party attribution payload from `av_attr` cookie.
    # Typed as Any so malformed client data is sanitized/ignored rather than
    # rejecting registration with HTTP 422.
    attribution: Optional[Any] = None


class UserLogin(BaseModel):
    """User login request"""
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    """User response (no password)"""
    user_id: str
    email: EmailStr
    account_type: str
    company_name: Optional[str] = None
    created_at: datetime
    # The account confirmed its email address before this token was issued.
    email_verified: bool = False
    # Module allowlist for restricted (demo) accounts; None for everyone else.
    allowed_modules: Optional[List[str]] = None
    # Subscription and completion flags
    tier: str = "free"  # free, snapshot, blueprint, operator, enterprise
    is_subscribed: bool = False
    has_diagnostic: bool = False
    has_snapshot: bool = False
    has_blueprint: bool = False
    credits: int = 0
    credits_max: int = 0


class Session(BaseModel):
    """User session model"""
    session_id: str
    user_id: str
    refresh_token: str
    expires_at: datetime
    created_at: datetime


class TokenPair(BaseModel):
    """JWT token pair"""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class EmailCode(BaseModel):
    """The code mailed by POST /auth/email/code"""
    code: str


class ForgotPassword(BaseModel):
    """Which form it came from is only logged; the account decides the link."""
    email: str = Field(max_length=320)
    audience: Optional[Literal["user", "admin"]] = None


class PasswordReset(BaseModel):
    """The token from the mailed link and the new password"""
    token: str = Field(max_length=200)
    new_password: str


class TokenRefreshRequest(BaseModel):
    """Token refresh request"""
    refresh_token: str


class AuthResponse(BaseModel):
    """Authentication response"""
    user: UserResponse
    tokens: TokenPair
