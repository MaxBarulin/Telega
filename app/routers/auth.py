# -*- coding: utf-8 -*-
"""Статус подключения и вход в Telegram по коду."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter

from ..hub import hub
from ..schemas import PhoneRequest, SignInRequest
from ..telegram_service import telegram

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/status")
async def status():
    return telegram.status()


@router.post("/send-code")
async def send_code(request: PhoneRequest):
    return await telegram.send_code(request.phone)


@router.post("/sign-in")
async def sign_in(request: SignInRequest):
    result = await telegram.sign_in(code=request.code, password=request.password)
    if result.get("authorized"):
        hub.publish("status", telegram.status())
        # Сразу читаем диалоги в фон, чтобы список не ждали при первом открытии.
        asyncio.create_task(telegram.load_dialogs())
    return result


@router.post("/logout")
async def logout():
    await telegram.logout()
    hub.publish("status", telegram.status())
    return {"ok": True}
