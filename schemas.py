from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

LOGIN_PATTERN = r"^[A-Za-z0-9_.-]{3,32}$"


class Credentials(BaseModel):
    login: str = Field(pattern=LOGIN_PATTERN)
    password: str = Field(min_length=6, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    login: str
    owns_game: bool
    is_admin: bool
    created_at: datetime


class ReleaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    product: str
    version: str
    notes: str
    size: int
    sha256: str
    created_at: datetime


class AdminUserCreate(Credentials):
    owns_game: bool = False
    is_admin: bool = False


class AdminUserUpdate(BaseModel):
    owns_game: bool | None = None
    is_admin: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)


class NewsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    tag: str
    body: str
    has_image: bool
    published: bool
    created_at: datetime


class UploadInit(BaseModel):
    product: str
    version: str
    notes: str = ""
    filename: str = Field(max_length=255)
    size: int = Field(gt=0)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
