"""Pydantic schemas for Firebase-managed agent API tokens."""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class ApiTokenCreate(BaseModel):
    name: str = Field(max_length=100)

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name is required")
        return stripped


class ApiTokenResponse(BaseModel):
    id: str
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    class Config:
        from_attributes = True


class ApiTokenCreated(ApiTokenResponse):
    token: str
