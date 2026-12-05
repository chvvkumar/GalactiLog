import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    can_write: bool = False
    # "api" keys authenticate /api/v1, "mcp" keys authenticate /api/mcp.
    scope: Literal["api", "mcp"] = "api"


class ApiKeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    scope: str = "api"
    can_write: bool
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    model_config = {"from_attributes": True}


class ApiKeyCreateResponse(BaseModel):
    """Creation is the only response that ever carries the raw key."""

    key: str
    id: uuid.UUID
    name: str
    prefix: str
    scope: str = "api"
    can_write: bool
    created_at: datetime
