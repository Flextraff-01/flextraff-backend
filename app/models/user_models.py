"""Pydantic request/response models for users, auth, junctions and access grants."""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

ROLE_PATTERN = "^(ADMIN|OPERATOR|OBSERVER)$"
ACCESS_PATTERN = "^(OPERATOR|OBSERVER)$"


# ── Users ────────────────────────────────────────────────────────────────────


class UserBase(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    full_name: str = Field(..., min_length=2, max_length=100)
    email: Optional[EmailStr] = None

    @field_validator("email", mode="before")
    @classmethod
    def _blank_email(cls, v):
        return None if isinstance(v, str) and not v.strip() else v


class UserCreate(UserBase):
    """Admin creates a user, optionally with junction grants in the same call (F12)."""

    password: str = Field(..., min_length=8, max_length=72)
    role: str = Field(..., pattern=ROLE_PATTERN)
    junction_ids: List[int] = Field(default_factory=list, max_length=500)
    access_level: Optional[str] = Field(None, pattern=ACCESS_PATTERN)


class UserUpdate(BaseModel):
    full_name: Optional[str] = Field(None, min_length=2, max_length=100)
    email: Optional[EmailStr] = None
    is_active: Optional[bool] = None
    role: Optional[str] = Field(None, pattern=ROLE_PATTERN)


class JunctionAccessResponse(BaseModel):
    id: int
    junction_id: int
    access_level: str
    granted_at: datetime
    granted_by: Optional[int] = None


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    full_name: str
    email: Optional[str] = None
    role: str
    is_active: bool
    is_2fa_enabled: bool = False
    must_change_password: bool = False
    last_login: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class UserDetailedResponse(UserResponse):
    junctions: List[JunctionAccessResponse] = []


class UserListResponse(BaseModel):
    users: List[UserResponse]
    total: int
    page: int
    page_size: int


# ── Auth ─────────────────────────────────────────────────────────────────────


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)


class TokenRefreshRequest(BaseModel):
    """Body fallback for clients that cannot use the httpOnly cookie."""

    refresh_token: Optional[str] = Field(None, max_length=200)


class AdminPasswordReset(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=72)
    # Required when resetting another ADMIN's password (B10)
    admin_password: Optional[str] = Field(None, max_length=128)


class OwnPasswordChange(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=72)


# ── Junction access ──────────────────────────────────────────────────────────


class JunctionAccessCreate(BaseModel):
    junction_id: int = Field(..., ge=1)
    access_level: str = Field(..., pattern=ACCESS_PATTERN)


class AdminBulkAccessGrant(BaseModel):
    junction_ids: List[int] = Field(..., min_length=1, max_length=500)
    access_level: str = Field(..., pattern=ACCESS_PATTERN)


class AdminBulkAccessRevoke(BaseModel):
    junction_ids: List[int] = Field(..., min_length=1, max_length=500)


class UserJunctionsResponse(BaseModel):
    user_id: int
    junctions: List[JunctionAccessResponse]


# ── Junctions (B9) ───────────────────────────────────────────────────────────


class JunctionCreate(BaseModel):
    junction_name: str = Field(..., min_length=2, max_length=120)
    city: str = Field(..., min_length=1, max_length=120)
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    description: Optional[str] = Field(None, max_length=1000)

    @field_validator("junction_name", "city")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class JunctionUpdate(BaseModel):
    junction_name: Optional[str] = Field(None, min_length=2, max_length=120)
    city: Optional[str] = Field(None, min_length=1, max_length=120)
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    description: Optional[str] = Field(None, max_length=1000)
    status: Optional[str] = Field(None, pattern="^(active|maintenance|inactive)$")
    static_green_time: Optional[int] = Field(None, ge=10, le=120)
