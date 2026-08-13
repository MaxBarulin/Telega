# -*- coding: utf-8 -*-
"""Чаты, сообщения, генерация ответов и память."""

from __future__ import annotations

import os
import tempfile
from typing import Optional

from fastapi import APIRouter, File, Form, Query, UploadFile

from ..config import store
from ..engine import engine
from ..hub import hub
from ..memory import clear_memory, load_memory, save_memory
from ..schemas import (
    ApproveRequest,
    ChatConfigUpdate,
    EditMessageRequest,
    GenerateRequest,
    MemoryUpdate,
    ReactionRequest,
    ScheduleMessageRequest,
    SendMessageRequest,
)
from ..telegram_service import entity_key, format_entity, telegram

router = APIRouter(prefix="/api", tags=["chats"])


@router.get("/chats")
async def list_chats(limit: int = Query(default=100, ge=1, le=500)):
    dialogs = await telegram.dialogs(limit=limit)
    config = store.config
    for dialog in dialogs:
        chat_cfg = config.chat(dialog["id"])
        dialog["mode"] = chat_cfg.mode
        dialog["memory_enabled"] = chat_cfg.memory_enabled
    return {"chats": dialogs, "count": len(dialogs)}


@router.get("/chats/{chat_id}")
async def get_chat(chat_id: str):
    entity = await telegram.resolve(chat_id)
    info = format_entity(entity)
    key = entity_key(entity)
    chat_cfg = store.config.chat(key)
    info["mode"] = chat_cfg.mode
    info["system_prompt"] = chat_cfg.system_prompt
    info["memory_enabled"] = chat_cfg.memory_enabled
    info["has_memory"] = bool(load_memory(key).strip())
    return info


@router.patch("/chats/{chat_id}/config")
async def update_chat_config(chat_id: str, request: ChatConfigUpdate):
    entity = await telegram.resolve(chat_id)
    key = entity_key(entity)
    payload = request.model_dump(exclude_none=True)
    payload.setdefault("title", format_entity(entity)["title"])
    chat_cfg = store.set_chat(key, **payload)
    hub.publish("chat.config", {"chat_id": key, **chat_cfg.model_dump()})
    return {"chat_id": key, **chat_cfg.model_dump()}


@router.get("/chats/{chat_id}/messages")
async def get_messages(
    chat_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset_id: Optional[int] = Query(default=None),
    search: Optional[str] = Query(default=None),
):
    messages = await telegram.history(chat_id, limit=limit, offset_id=offset_id, search=search)
    return {"messages": messages, "count": len(messages)}


@router.post("/chats/{chat_id}/messages")
async def send_message(chat_id: str, request: SendMessageRequest):
    return await telegram.send_message(chat_id, request.text, reply_to=request.reply_to)


@router.post("/chats/{chat_id}/schedule")
async def schedule_message(chat_id: str, request: ScheduleMessageRequest):
    return await telegram.send_message(
        chat_id, request.text, schedule_minutes=request.minutes_from_now
    )


@router.put("/chats/{chat_id}/messages/{message_id}")
async def edit_message(chat_id: str, message_id: int, request: EditMessageRequest):
    return await telegram.edit_message(chat_id, message_id, request.text)


@router.delete("/chats/{chat_id}/messages/{message_id}")
async def delete_message(chat_id: str, message_id: int):
    await telegram.delete_message(chat_id, message_id)
    return {"ok": True}


@router.post("/chats/{chat_id}/messages/{message_id}/reaction")
async def send_reaction(chat_id: str, message_id: int, request: ReactionRequest):
    await telegram.react(chat_id, message_id, request.emoji, big=request.big)
    return {"ok": True, "emoji": request.emoji}


@router.post("/chats/{chat_id}/messages/{message_id}/forward")
async def forward_message(chat_id: str, message_id: int, to_chat_id: str = Query(...)):
    ids = await telegram.forward(chat_id, message_id, to_chat_id)
    return {"ok": True, "message_ids": ids}


@router.post("/chats/{chat_id}/read")
async def mark_read(chat_id: str):
    await telegram.mark_read(chat_id)
    return {"ok": True}


@router.post("/chats/{chat_id}/files")
async def send_file(
    chat_id: str,
    file: UploadFile = File(...),
    caption: Optional[str] = Form(default=None),
    voice_note: bool = Form(default=False),
):
    suffix = os.path.splitext(file.filename or "")[1]
    fd, tmp_path = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            while chunk := await file.read(1024 * 1024):
                handle.write(chunk)
        return await telegram.send_file(chat_id, tmp_path, caption=caption, voice_note=voice_note)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# ---------- генерация ответов ----------


@router.post("/chats/{chat_id}/generate")
async def generate(chat_id: str, request: GenerateRequest):
    entity = await telegram.resolve(chat_id)
    return await engine.generate(entity_key(entity), instruction=request.instruction)


@router.get("/suggestions")
async def list_suggestions(chat_id: Optional[str] = Query(default=None)):
    return {"suggestions": engine.pending_suggestions(chat_id)}


@router.post("/suggestions/{suggestion_id}/approve")
async def approve_suggestion(suggestion_id: str, request: ApproveRequest):
    return await engine.approve(suggestion_id, text=request.text)


@router.post("/suggestions/{suggestion_id}/discard")
async def discard_suggestion(suggestion_id: str):
    engine.discard(suggestion_id)
    return {"ok": True}


# ---------- память ----------


@router.get("/chats/{chat_id}/memory")
async def get_memory(chat_id: str):
    entity = await telegram.resolve(chat_id)
    key = entity_key(entity)
    return {"chat_id": key, "content": load_memory(key)}


@router.put("/chats/{chat_id}/memory")
async def put_memory(chat_id: str, request: MemoryUpdate):
    entity = await telegram.resolve(chat_id)
    key = entity_key(entity)
    if request.content.strip():
        save_memory(key, request.content)
    else:
        clear_memory(key)
    return {"chat_id": key, "content": load_memory(key)}


@router.delete("/chats/{chat_id}/memory")
async def delete_memory(chat_id: str):
    entity = await telegram.resolve(chat_id)
    key = entity_key(entity)
    clear_memory(key)
    return {"ok": True}
