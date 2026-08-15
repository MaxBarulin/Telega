# -*- coding: utf-8 -*-
"""
Консольный клиент поверх того же движка, что и веб-интерфейс.

    python telegram_llm_client.py

Провайдер, системный промпт, пауза перед ответом и память берутся из общей
конфигурации (data/config.json) — той же, что правится в веб-интерфейсе.
Для большинства задач удобнее веб: uvicorn app.main:app --reload
"""

from __future__ import annotations

import asyncio
import sys
from getpass import getpass

from app.config import store
from app.engine import engine
from app.hub import hub
from app.telegram_service import TelegramError, entity_key, entity_title, telegram


async def ask(prompt: str) -> str:
    """input() без блокировки цикла событий."""
    return (await asyncio.get_running_loop().run_in_executor(None, input, prompt)).strip()


async def ensure_login() -> None:
    status = telegram.status()
    if not status["configured"]:
        print("Ошибка: в .env нет TELEGRAM_API_ID / TELEGRAM_API_HASH")
        sys.exit(1)
    if status["authorized"]:
        return

    print("\n--- Вход в Telegram ---")
    phone = await ask("Номер телефона: ")
    await telegram.send_code(phone)
    code = await ask("Код из Telegram: ")
    result = await telegram.sign_in(code=code)
    if result.get("password_required"):
        password = await asyncio.get_running_loop().run_in_executor(
            None, getpass, "Пароль двухфакторной защиты: "
        )
        result = await telegram.sign_in(password=password)
    if result.get("session_string"):
        print(f"\nНовая строка сессии (положите в .env):\n{result['session_string']}\n")


async def choose_chat():
    while True:
        print("\n--- Выбор чата ---")
        print("1. Последние личные переписки")
        print("2. Ввести username/ID вручную")
        print("3. Все диалоги (включая группы и каналы)")
        print("q. Выход")
        choice = (await ask("Выбор: ")).lower()

        if choice == "q":
            sys.exit(0)

        if choice in ("1", "3"):
            print("Загрузка диалогов…")
            result = await telegram.dialogs(limit=20, kind="private" if choice == "1" else "all")
            dialogs = result["chats"]
            if not dialogs:
                print("Диалогов не найдено.")
                continue
            for index, dialog in enumerate(dialogs, 1):
                unread = f" [{dialog['unread_count']}]" if dialog["unread_count"] else ""
                print(f"{index}. {dialog['title']}{unread} ({dialog['type']}, {dialog['id']})")
            selection = await ask("\nНомер (или 'b' назад): ")
            if selection.lower() == "b":
                continue
            if selection.isdigit() and 1 <= int(selection) <= len(dialogs):
                return await telegram.resolve(dialogs[int(selection) - 1]["id"])
            print("Неверный выбор.")

        elif choice == "2":
            target = await ask("Username (@user) или ID: ")
            if not target:
                continue
            try:
                return await telegram.resolve(target)
            except TelegramError as exc:
                print(f"Ошибка: {exc}")
        else:
            print("Неверный выбор.")


async def handle_suggestion(suggestion: dict, auto: bool) -> None:
    print(f"\n💬 Ответ ({suggestion['model']}, {suggestion['latency_ms']} мс):\n{suggestion['text']}")
    print("-" * 40)

    if auto:
        return  # в авто-режиме движок отправит сам

    text = suggestion["text"]
    while True:
        action = (await ask("[ (S)отправить / (E)редактировать / (I)гнорировать ]: ")).lower()
        if action in ("s", "send", ""):
            try:
                await engine.approve(suggestion["id"], text=text)
                print("Отправлено.")
            except Exception as exc:
                print(f"Не отправлено: {exc}")
            return
        if action in ("e", "edit"):
            new_text = await ask("Новый текст: ")
            if new_text:
                text = new_text
                print(f"Новый текст: {text}")
            continue
        if action in ("i", "ignore", "skip"):
            engine.discard(suggestion["id"])
            print("Пропущено.")
            return
        print("Не понял. Введите S, E или I.")


async def main() -> None:
    print("Подключение к Telegram…")
    await telegram.start()
    await ensure_login()
    print(f"Вход выполнен: {telegram.me['title']}")

    entity = await choose_chat()
    chat_key = entity_key(entity)
    title = entity_title(entity)
    print(f"\nВыбран чат: {title} ({chat_key})")

    auto = (await ask("Автоматический режим (ответы без подтверждения)? [y/N]: ")).lower() == "y"
    if auto:
        print("⚠️  Сообщения будут отправляться без подтверждения.")

    # Режим только на время сессии — конфиг на диске не трогаем.
    store.config.chats[chat_key] = store.config.chat(chat_key).model_copy(
        update={"mode": "auto" if auto else "suggest", "title": title}
    )

    config = store.config
    provider = config.provider()
    print(f"\n🤖 Провайдер: {provider.label} → {provider.model}")
    print(f"⏱️  Пауза перед ответом: {config.debounce_seconds} с")
    print(f"📝 Память: data/memories/{chat_key}.md")
    print("Ctrl+C — выход.\n")

    telegram.on_message(engine.handle_incoming)
    queue = hub.subscribe()

    try:
        while True:
            event = await queue.get()
            payload = event["data"] or {}
            if payload.get("chat_id") != chat_key:
                continue

            if event["type"] == "message" and not payload.get("out"):
                print(f"\n📬 {payload['sender_name']}: {payload.get('text') or '[вложение]'}")
            elif event["type"] == "batch.waiting":
                print(f"⏳ Жду {payload['seconds']} с…")
            elif event["type"] == "generating":
                print("🤔 Генерирую ответ…")
            elif event["type"] == "suggestion":
                await handle_suggestion(payload, auto)
            elif event["type"] == "error":
                print(f"❌ {payload['message']}")
            elif event["type"] == "memory.updated" and payload.get("facts"):
                print(f"💾 Запомнил: {'; '.join(payload['facts'])}")
    finally:
        hub.unsubscribe(queue)
        await engine.shutdown()
        await telegram.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nОстановлено.")
