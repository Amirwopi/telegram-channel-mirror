"""Pydantic v2 request and response schemas with strict validation."""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

MediaFilterType = Literal["all", "video_photo", "video_only", "photo_only", "media_only", "text_only", "zip_media"]


class SetupRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class ChangeCredentialsRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_username: Optional[str] = Field(default=None, min_length=3, max_length=64)
    new_password: Optional[str] = Field(default=None, min_length=8, max_length=128)
    revoke_other_sessions: bool = True


class TelegramConfigRequest(BaseModel):
    api_id: int = Field(..., gt=0)
    api_hash: Optional[str] = Field(default=None, max_length=128)
    phone: str = Field(..., min_length=5, max_length=32)


class TelegramCodeRequest(BaseModel):
    api_id: Optional[int] = Field(default=None, gt=0)
    api_hash: Optional[str] = Field(default=None, max_length=128)
    phone: Optional[str] = Field(default=None, min_length=5, max_length=32)


class TelegramVerifyCodeRequest(BaseModel):
    code: str = Field(..., min_length=3, max_length=16)


class TelegramPasswordRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class ChannelInspectRequest(BaseModel):
    ref: str = Field(..., min_length=1, max_length=256)


class ChannelCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=128)
    about: str = Field(default="", max_length=255)

    @field_validator("title")
    @classmethod
    def clean_title(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("عنوان کانال نمی‌تواند خالی باشد.")
        return cleaned


class ChannelEditRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=128)
    about: Optional[str] = Field(default=None, max_length=255)


class ReplaceRule(BaseModel):
    find: str = Field(..., min_length=1, max_length=256)
    replace: str = Field(default="", max_length=256)


class MirrorPairCreate(BaseModel):
    name: Optional[str] = Field(default="", max_length=120)
    source_ref: str = Field(..., min_length=1, max_length=256)
    destination_ref: Optional[str] = Field(default="", max_length=256)
    create_destination_channel: bool = False
    new_channel_title: Optional[str] = Field(default="", max_length=128)
    new_channel_about: Optional[str] = Field(default="", max_length=255)
    enabled: bool = True
    mode: Literal["copy", "forward"] = "copy"
    sync_history: bool = True
    group_albums: bool = True
    start_from_id: int = Field(default=0, ge=0)
    media_filter: MediaFilterType = "video_photo"
    include_keywords: str = Field(default="", max_length=2000)
    exclude_keywords: str = Field(default="", max_length=2000)
    text_prefix: str = Field(default="", max_length=1000)
    text_suffix: str = Field(default="", max_length=1000)
    replace_rules: List[ReplaceRule] = Field(default_factory=list, max_length=50)

    @field_validator("source_ref")
    @classmethod
    def strip_source_ref(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("کانال مبدا نمی‌تواند خالی باشد.")
        return cleaned


class MirrorPairUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    source_ref: Optional[str] = Field(default=None, min_length=1, max_length=256)
    destination_ref: Optional[str] = Field(default=None, min_length=1, max_length=256)
    enabled: Optional[bool] = None
    mode: Optional[Literal["copy", "forward"]] = None
    sync_history: Optional[bool] = None
    group_albums: Optional[bool] = None
    start_from_id: Optional[int] = Field(default=None, ge=0)
    media_filter: Optional[MediaFilterType] = None
    include_keywords: Optional[str] = Field(default=None, max_length=2000)
    exclude_keywords: Optional[str] = Field(default=None, max_length=2000)
    text_prefix: Optional[str] = Field(default=None, max_length=1000)
    text_suffix: Optional[str] = Field(default=None, max_length=1000)
    replace_rules: Optional[List[ReplaceRule]] = Field(default=None, max_length=50)


class ResetCursorRequest(BaseModel):
    last_message_id: int = Field(default=0, ge=0)
    clear_history: bool = False


class RuntimeSettingsUpdate(BaseModel):
    min_interval_seconds: Optional[float] = Field(default=None, ge=0.0, le=3600.0)
    max_messages_per_minute: Optional[int] = Field(default=None, ge=1, le=300)
    track_interval_seconds: Optional[int] = Field(default=None, ge=10, le=3600)
    auto_start_mirror: Optional[bool] = None
    log_level: Optional[Literal["DEBUG", "INFO", "WARNING", "ERROR"]] = None


class RetryMessageRequest(BaseModel):
    pair_id: int = Field(..., gt=0)
    source_message_id: int = Field(..., gt=0)
