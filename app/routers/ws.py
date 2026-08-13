# -*- coding: utf-8 -*-
"""WebSocket с событиями: новые сообщения, подсказки, статус."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..config import WEB_AUTH_TOKEN
from ..engine import engine
from ..hub import hub
from ..telegram_service import telegram
from .settings import snapshot

router = APIRouter()

PING_INTERVAL = 25.0


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # HTTP-middleware не применяется к websocket-соединениям, проверяем токен здесь.
    if WEB_AUTH_TOKEN and websocket.query_params.get("token") != WEB_AUTH_TOKEN:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    queue = hub.subscribe()
    try:
        await websocket.send_json({"type": "status", "data": telegram.status()})
        await websocket.send_json({"type": "settings", "data": snapshot()})
        await websocket.send_json({"type": "suggestions", "data": engine.pending_suggestions()})

        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=PING_INTERVAL)
            except asyncio.TimeoutError:
                event = {"type": "ping", "data": None}
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    except (RuntimeError, ConnectionError):
        pass
    finally:
        hub.unsubscribe(queue)
