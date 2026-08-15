# -*- coding: utf-8 -*-
"""Pydantic-схемы запросов веб-API."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from .config import ChatMode


class PhoneRequest(BaseModel):
    phone: str


class SignInRequest(BaseModel):
    code: Optional[str] = None
    password: Optional[str] = None


class SendMessageRequest(BaseModel):
    text: str
    reply_to: Optional[int] = None


class ScheduleMessageRequest(BaseModel):
    text: str
    minutes_from_now: int = Field(ge=1, le=525600)


class EditMessageRequest(BaseModel):
    text: str


class ReactionRequest(BaseModel):
    emoji: str
    big: bool = False


class GenerateRequest(BaseModel):
    instruction: Optional[str] = None


class ApproveRequest(BaseModel):
    text: Optional[str] = None


class ChatConfigUpdate(BaseModel):
    mode: Optional[ChatMode] = None
    system_prompt: Optional[str] = None
    memory_enabled: Optional[bool] = None
    title: Optional[str] = None


class MemoryUpdate(BaseModel):
    content: str


class ProviderUpdate(BaseModel):
    label: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    # None — не трогать ключ, "" — очистить.
    api_key: Optional[str] = None
    needs_key: Optional[bool] = None


class ProviderCreate(BaseModel):
    id: str = Field(min_length=1, max_length=40, pattern=r"^[\w\-]+$")
    label: str
    base_url: str
    model: str
    api_key: str = ""
    needs_key: bool = True


class GenerationUpdate(BaseModel):
    system_prompt: Optional[str] = None
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_tokens: Optional[int] = Field(default=None, ge=16, le=32768)
    history_limit: Optional[int] = Field(default=None, ge=1, le=200)
    timeout_seconds: Optional[float] = Field(default=None, ge=5, le=900)
    strip_reasoning: Optional[bool] = None


class BehaviourUpdate(BaseModel):
    active_provider: Optional[str] = None
    debounce_seconds: Optional[float] = Field(default=None, ge=0, le=600)
    reply_jitter_seconds: Optional[float] = Field(default=None, ge=0, le=600)
    typing_simulation: Optional[bool] = None
    mimic_style: Optional[bool] = None
    humanize: Optional[bool] = None
    split_long_replies: Optional[bool] = None
    mark_as_read: Optional[bool] = None
    reply_to_message: Optional[bool] = None
    memory_autoupdate: Optional[bool] = None
