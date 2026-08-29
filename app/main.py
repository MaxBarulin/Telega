# -*- coding: utf-8 -*-
"""
Точка входа веб-приложения.

    uvicorn app.main:app --reload
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .config import WEB_AUTH_TOKEN, store
from .engine import engine
from .hub import hub
from .llm import LLMError, llm_client
from .jobs.service import jobs
from .routers import auth, chats, jobs as jobs_router, settings, ws
from .telegram_service import TelegramError, telegram

STATIC_DIR = Path(__file__).resolve().parent / "static"


async def _preload_dialogs() -> None:
    try:
        total = await telegram.load_dialogs()
        log(f"💬 Диалогов загружено: {total}")
    except Exception as exc:
        log(f"⚠️  Не удалось загрузить список диалогов: {exc}")
        return

    # Вкладка «Подработки»: подключаем источники и разбираем последние N сообщений.
    config = store.config.jobs
    if not config.enabled:
        return
    try:
        await jobs.start()
        if not config.auto_collect:
            log(f"🧰 Подработки: {len(jobs.sources)} источников, слежение выключено — ждём «Обновить»")
            return
        result = await jobs.refresh()
        log(f"🧰 Подработки: источников {result['sources']}, в разбор ушло {result['queued']} сообщений")
    except Exception as exc:
        log(f"⚠️  Подработки: {exc}")


def log(message: str) -> None:
    # flush=True: под uvicorn stdout буферизуется, иначе стартовые строки
    # появляются в консоли с большой задержкой.
    print(message, flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await telegram.start()
    telegram.on_message(engine.handle_incoming)
    telegram.on_message(jobs.handle_message)

    status = telegram.status()
    preload: Optional[asyncio.Task] = None
    if not status["configured"]:
        log("⚠️  Telegram не настроен: заполните TELEGRAM_API_ID/TELEGRAM_API_HASH в .env")
    elif status["authorized"]:
        log(f"✅ Telegram: вошли как {status['me']['title']}")
        # Список диалогов читается целиком и небыстро — греем кэш заранее,
        # чтобы интерфейс открылся сразу со всеми чатами.
        preload = asyncio.create_task(_preload_dialogs())
    else:
        log("🔑 Telegram подключён, требуется вход — откройте веб-интерфейс")

    provider = store.config.provider()
    if provider:
        log(f"🤖 LLM: {provider.label} → {provider.model} ({provider.base_url})")
    if WEB_AUTH_TOKEN:
        log("🔒 Включён WEB_AUTH_TOKEN: открывайте интерфейс как /?token=…")

    hub.publish("status", status)
    try:
        yield
    finally:
        if preload and not preload.done():
            preload.cancel()
        await engine.shutdown()
        await jobs.stop()
        await llm_client.aclose()
        await telegram.stop()


app = FastAPI(
    title="Telegram LLM Bridge",
    description="Веб-интерфейс и HTTP API для Telegram с ответами от LLM",
    version=__version__,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # allow_credentials с «*» несовместимо по спецификации CORS; куки не используем.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    if WEB_AUTH_TOKEN and request.url.path.startswith("/api"):
        token = request.headers.get("x-auth-token") or request.query_params.get("token")
        if token != WEB_AUTH_TOKEN:
            return JSONResponse({"detail": "Неверный токен доступа."}, status_code=401)
    return await call_next(request)


@app.exception_handler(TelegramError)
async def telegram_error_handler(request: Request, exc: TelegramError):
    return JSONResponse({"detail": str(exc), "kind": "telegram"}, status_code=400)


@app.exception_handler(LLMError)
async def llm_error_handler(request: Request, exc: LLMError):
    return JSONResponse({"detail": str(exc), "kind": "llm"}, status_code=502)


app.include_router(auth.router)
app.include_router(chats.router)
app.include_router(settings.router)
app.include_router(jobs_router.router)
app.include_router(ws.router)


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "version": __version__,
        "telegram": telegram.status(),
        "clients": hub.subscriber_count,
    }


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


class RevalidatingStatic(StaticFiles):
    """
    Отдаёт статику с Cache-Control: no-cache.

    Браузер иначе держит старые app.js/jobs.js после обновления кода, и
    интерфейс падает на функциях, которых в его копии ещё нет. no-cache не
    запрещает кэш, а требует проверять актуальность — ответы остаются
    дешёвыми (304), но всегда свежими.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", RevalidatingStatic(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
