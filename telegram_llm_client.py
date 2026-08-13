# -*- coding: utf-8 -*-
"""
Telegram LLM Client - чат-бот с поддержкой памяти о собеседниках.

Особенности:
- Батчинг быстрых сообщений (debounce 15 сек)
- Долгосрочная память о каждом собеседнике (MEMORY.md)
- Поддержка Gemini (с function calling) и KoboldCPP
"""

import os
import sys
import asyncio
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import User

# Модули
from modules.config import MAX_HISTORY, DEBOUNCE_SECONDS
from modules.message_batcher import MessageBatcher
from modules.llm_provider import GeminiProvider, KoboldProvider

load_dotenv()

API_ID = os.getenv("TELEGRAM_API_ID")
API_HASH = os.getenv("TELEGRAM_API_HASH")
SESSION_STRING = os.getenv("TELEGRAM_SESSION_STRING")
SESSION_NAME = os.getenv("TELEGRAM_SESSION_NAME", "anon")

if not API_ID or not API_HASH:
    print("Error: TELEGRAM_API_ID or TELEGRAM_API_HASH not found in .env")
    sys.exit(1)

API_ID = int(API_ID)


async def get_target_chat(client: TelegramClient):
    """Интерактивный выбор чата для мониторинга."""
    while True:
        print("\n--- Выбор чата ---")
        print("1. Показать последние приватные чаты")
        print("2. Ввести username/ID вручную")
        print("q. Выход")
        
        choice = input("Выбор: ").strip().lower()
        
        if choice == 'q':
            sys.exit(0)
            
        if choice == '1':
            print("\nЗагрузка чатов...")
            dialogs = await client.get_dialogs(limit=15)
            users = [d for d in dialogs if isinstance(d.entity, User) and not d.entity.bot]
            
            for i, d in enumerate(users):
                name = f"{d.entity.first_name} {d.entity.last_name or ''}".strip()
                username = f"(@{d.entity.username})" if d.entity.username else ""
                print(f"{i+1}. {name} {username} [ID: {d.entity.id}]")
            
            sel = input("\nВыберите номер (или 'b' назад): ")
            if sel.lower() == 'b':
                continue
                
            try:
                idx = int(sel) - 1
                if 0 <= idx < len(users):
                    return users[idx].entity
            except ValueError:
                pass
            print("Неверный выбор.")

        elif choice == '2':
            target = input("Введите username (@user) или ID: ").strip()
            if not target:
                continue
            
            try:
                if target.lstrip('-').isdigit():
                    target = int(target)
                print(f"Поиск {target}...")
                return await client.get_entity(target)
            except Exception as e:
                print(f"Ошибка: {e}")


async def main():
    print("Инициализация Telegram клиента...")
    
    if SESSION_STRING:
        client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
    else:
        client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    
    await client.start()
    
    me = await client.get_me()
    print(f"Вход выполнен: {me.first_name} (@{me.username})")
    
    # Выбор чата
    target_entity = await get_target_chat(client)
    target_name = getattr(target_entity, 'first_name', getattr(target_entity, 'title', 'Unknown'))
    target_id = target_entity.id
    print(f"\nВыбран чат: {target_name} (ID: {target_id})")
    
    # Режим работы
    auto_input = input("Включить автоматический режим? [y/N]: ").strip().lower()
    auto_mode = auto_input == 'y'
    if auto_mode:
        print("⚠️  ВНИМАНИЕ: Автоматический режим. Сообщения отправляются без подтверждения.")
    
    # Выбор LLM провайдера
    print("\n--- Выбор LLM ---")
    print("1. KoboldCPP (локальный)")
    print("2. Google Gemini")
    llm_choice = input("Выбор [1/2]: ").strip()
    
    if llm_choice == '2':
        gemini_api_key = os.getenv("GEMINI_API_KEY")
        if not gemini_api_key:
            gemini_api_key = input("Введите Gemini API Key: ").strip()
            if not gemini_api_key:
                print("Error: API Key обязателен.")
                await client.disconnect()
                return
        llm = GeminiProvider(gemini_api_key)
        provider_name = "Gemini"
    else:
        llm = KoboldProvider()
        provider_name = "KoboldCPP"
    
    print(f"\n🤖 Провайдер: {provider_name}")
    print(f"⏱️  Debounce: {DEBOUNCE_SECONDS} сек")
    print(f"📝 Память: memories/{target_id}_MEMORY.md")
    print("Нажмите Ctrl+C для остановки.\n")
    
    # === Контекст ===
    context_history = []  # [{id, role, text}]
    seen_message_ids = set()
    
    def add_to_history(msg_id: int, role: str, text: str):
        if msg_id in seen_message_ids or not text:
            return
        
        clean_text = text.replace("\n", " ").strip()
        if not clean_text:
            return
            
        context_history.append({"id": msg_id, "role": role, "text": clean_text})
        seen_message_ids.add(msg_id)
        
        # Ограничиваем размер
        while len(context_history) > MAX_HISTORY:
            oldest = context_history.pop(0)
            seen_message_ids.discard(oldest["id"])
    
    # Загрузка начального контекста
    print(f"Загрузка последних {MAX_HISTORY} сообщений...")
    initial_msgs = await client.get_messages(target_entity, limit=MAX_HISTORY)
    for msg in reversed(initial_msgs):
        if msg.text:
            role = "model" if msg.out else "user"
            add_to_history(msg.id, role, msg.text)
    print(f"Загружено {len(context_history)} сообщений в контекст.")
    
    # === Обработка батча ===
    async def on_batch_ready(last_msg_id: int, combined_text: str, count: int):
        """Callback когда батч сообщений готов к обработке."""
        print(f"\n📦 Обработка батча из {count} сообщений...")
        
        # Добавляем объединённый текст в историю
        add_to_history(last_msg_id, "user", combined_text)
        
        # Генерируем ответ
        print("🤔 Генерация ответа...")
        generated_text = await llm.generate(context_history, target_id, target_name)
        
        if not generated_text:
            print("❌ Не удалось сгенерировать ответ")
            return
        
        print(f"\n💬 Ответ:\n{generated_text}")
        print("-" * 40)
        
        if auto_mode:
            print("✅ Отправка...")
            sent_msg = await client.send_message(target_entity, generated_text)
            add_to_history(sent_msg.id, "model", generated_text)
            print("Отправлено!")
        else:
            while True:
                action = await asyncio.get_running_loop().run_in_executor(
                    None, input, "Действие [ (S)отправить / (E)редактировать / (I)гнорировать ]: "
                )
                action = action.lower().strip()
                
                if action in ('s', 'send', ''):
                    print("Отправка...")
                    sent_msg = await client.send_message(target_entity, generated_text)
                    add_to_history(sent_msg.id, "model", generated_text)
                    print("Отправлено!")
                    break
                elif action in ('e', 'edit'):
                    new_text = await asyncio.get_running_loop().run_in_executor(
                        None, input, "Новый текст: "
                    )
                    if new_text.strip():
                        generated_text = new_text.strip()
                        print(f"Новый текст: {generated_text}")
                elif action in ('i', 'ignore', 'skip'):
                    print("Пропущено.")
                    break
    
    # Создаём батчер
    batcher = MessageBatcher(on_batch_ready)
    
    # === Event Handler ===
    @client.on(events.NewMessage(chats=target_entity))
    async def handler(event):
        # Пропускаем уже виденные
        if event.message.id in seen_message_ids:
            return
        
        # Наши сообщения добавляем в историю, но не обрабатываем
        if event.out:
            add_to_history(event.message.id, "model", event.message.text)
            return
        
        # Входящее сообщение — добавляем в батчер
        print(f"\n📬 Сообщение от {target_name}: {event.message.text[:50]}...")
        await batcher.add_message(event.message.id, event.message.text)
    
    # Запуск
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
