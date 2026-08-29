# -*- coding: utf-8 -*-
"""
Обёртка над Telethon: подключение, авторизация по коду, работа с чатами
и раздача событий подписчикам.

Ключ чата везде один — telethon.utils.get_peer_id(entity). Именно его отдаёт
event.chat_id, поэтому подписки на группы и каналы совпадают с их id
(в старом коде для этого использовался entity.id без префикса -100…,
из-за чего события групп терялись).
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from telethon import TelegramClient, events, functions, utils
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat, User

from .config import telegram_settings
from .hub import hub

MessageHandler = Callable[[Dict[str, Any]], Awaitable[None]]


class TelegramError(RuntimeError):
    """Ошибка Telegram, пригодная для показа пользователю."""


def entity_key(entity) -> str:
    """Канонический ключ чата (совпадает с event.chat_id)."""
    return str(utils.get_peer_id(entity))


def entity_title(entity) -> str:
    if isinstance(entity, User):
        name = " ".join(filter(None, [entity.first_name, entity.last_name])).strip()
        if name:
            return name
        if entity.username:
            return f"@{entity.username}"
        return f"User {entity.id}"
    return getattr(entity, "title", None) or f"Chat {getattr(entity, 'id', '?')}"


def format_entity(entity) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "id": entity_key(entity),
        "raw_id": getattr(entity, "id", None),
        "title": entity_title(entity),
        "type": "unknown",
    }
    if isinstance(entity, User):
        result.update(
            type="bot" if entity.bot else "user",
            first_name=entity.first_name,
            last_name=entity.last_name,
            username=entity.username,
            phone=entity.phone,
        )
    elif isinstance(entity, Chat):
        result["type"] = "group"
    elif isinstance(entity, Channel):
        result["type"] = "supergroup" if entity.megagroup else "channel"
        result["username"] = entity.username
    return result


class TelegramService:
    def __init__(self) -> None:
        self.client: Optional[TelegramClient] = None
        self.me: Optional[Dict[str, Any]] = None
        self.error: Optional[str] = None
        self._entity_cache: Dict[str, Any] = {}
        self._handlers: List[MessageHandler] = []
        self._login_phone: Optional[str] = None
        self._login_hash: Optional[str] = None
        self._dialogs_refreshed = False
        self._lock = asyncio.Lock()
        # Полный список диалогов держим в памяти: см. load_dialogs().
        self._dialog_cache: List[Dict[str, Any]] = []
        self._dialogs_loaded_at: float = 0.0
        self._dialogs_lock = asyncio.Lock()
        self.dialogs_loading = False
        self.dialog_scan_limit: int = 5000

    # ---------- жизненный цикл ----------

    @property
    def configured(self) -> bool:
        return telegram_settings.configured

    @property
    def authorized(self) -> bool:
        return self.me is not None

    def on_message(self, handler: MessageHandler) -> None:
        self._handlers.append(handler)

    async def start(self) -> None:
        if not self.configured:
            self.error = "В .env не заданы TELEGRAM_API_ID / TELEGRAM_API_HASH."
            return

        session = (
            StringSession(telegram_settings.session_string)
            if telegram_settings.session_string
            else telegram_settings.session_path
        )
        try:
            self.client = TelegramClient(
                session,
                telegram_settings.api_id,
                telegram_settings.api_hash,
            )
            # connect(), а не start(): start() спрашивает телефон через input()
            # и повесил бы веб-сервер. Логин делается через /api/auth/*.
            await self.client.connect()
        except Exception as exc:
            self.error = f"Не удалось подключиться к Telegram: {exc}"
            self.client = None
            return

        self.client.add_event_handler(self._on_new_message, events.NewMessage())
        self.error = None

        if await self.client.is_user_authorized():
            await self._refresh_me()

    async def stop(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.client = None
        self.me = None
        self._entity_cache.clear()
        self._dialog_cache.clear()
        self._dialogs_loaded_at = 0.0

    async def _refresh_me(self) -> None:
        me = await self.client.get_me()
        self.me = format_entity(me) if me else None

    def status(self) -> Dict[str, Any]:
        return {
            "configured": self.configured,
            "connected": bool(self.client and self.client.is_connected()),
            "authorized": self.authorized,
            "me": self.me,
            "error": self.error,
            "awaiting_code": self._login_hash is not None,
            "session_kind": "string" if telegram_settings.session_string else "file",
            "dialogs_loaded": len(self._dialog_cache),
            "dialogs_loading": self.dialogs_loading,
        }

    def _require_client(self) -> TelegramClient:
        if self.client is None:
            raise TelegramError(self.error or "Telegram-клиент не подключён.")
        return self.client

    def _require_auth(self) -> TelegramClient:
        client = self._require_client()
        if not self.authorized:
            raise TelegramError("Не выполнен вход в Telegram.")
        return client

    # ---------- авторизация ----------

    async def send_code(self, phone: str) -> Dict[str, Any]:
        client = self._require_client()
        phone = phone.strip()
        if not phone:
            raise TelegramError("Укажите номер телефона.")
        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError as exc:
            raise TelegramError("Неверный номер телефона.") from exc
        except FloodWaitError as exc:
            raise TelegramError(f"Слишком много попыток, подождите {exc.seconds} с.") from exc
        except Exception as exc:
            raise TelegramError(str(exc)) from exc

        self._login_phone = phone
        self._login_hash = sent.phone_code_hash
        return {"sent": True, "phone": phone}

    async def sign_in(self, code: Optional[str] = None, password: Optional[str] = None) -> Dict[str, Any]:
        client = self._require_client()
        try:
            if password:
                await client.sign_in(password=password)
            else:
                if not self._login_hash or not self._login_phone:
                    raise TelegramError("Сначала запросите код подтверждения.")
                if not code:
                    raise TelegramError("Укажите код из Telegram.")
                await client.sign_in(
                    phone=self._login_phone,
                    code=code.strip(),
                    phone_code_hash=self._login_hash,
                )
        except SessionPasswordNeededError:
            return {"authorized": False, "password_required": True}
        except PhoneCodeInvalidError as exc:
            raise TelegramError("Неверный код.") from exc
        except PhoneCodeExpiredError as exc:
            self._login_hash = None
            raise TelegramError("Код истёк, запросите новый.") from exc
        except FloodWaitError as exc:
            raise TelegramError(f"Слишком много попыток, подождите {exc.seconds} с.") from exc
        except TelegramError:
            raise
        except Exception as exc:
            raise TelegramError(str(exc)) from exc

        self._login_phone = None
        self._login_hash = None
        await self._refresh_me()

        result: Dict[str, Any] = {"authorized": True, "me": self.me, "password_required": False}
        if telegram_settings.session_string:
            # Сессия из строки живёт только в памяти — отдаём новую строку,
            # чтобы её можно было положить в .env.
            result["session_string"] = self.client.session.save()
        return result

    async def logout(self) -> None:
        client = self._require_client()
        await client.log_out()
        self.me = None
        self._entity_cache.clear()

    # ---------- сущности ----------

    async def resolve(self, chat_id: Union[int, str]):
        client = self._require_auth()
        key = str(chat_id).strip()
        if not key:
            raise TelegramError("Не указан чат.")

        cached = self._entity_cache.get(key)
        if cached is not None:
            return cached

        target: Union[int, str]
        if key.lstrip("-").isdigit():
            target = int(key)
        else:
            target = key.lstrip("@") or key

        async def _lookup():
            return await client.get_entity(target)

        try:
            entity = await _lookup()
        except (ValueError, TypeError):
            # Telethon не знает access_hash — подтягиваем диалоги и пробуем ещё раз.
            if not self._dialogs_refreshed:
                try:
                    await self.load_dialogs()
                except Exception:
                    self._dialogs_refreshed = True
            try:
                entity = await _lookup()
            except Exception as exc:
                raise TelegramError(f"Чат «{chat_id}» не найден: {exc}") from exc
        except Exception as exc:
            raise TelegramError(f"Чат «{chat_id}» не найден: {exc}") from exc

        self._entity_cache[key] = entity
        self._entity_cache[entity_key(entity)] = entity
        return entity

    # ---------- чтение ----------

    @staticmethod
    def matches_kind(chat_type: str, kind: str) -> bool:
        if kind == "all":
            return True
        if kind == "private":
            # Ботов сюда не пускаем: переписка с ними — не то, ради чего это всё.
            return chat_type == "user"
        if kind == "group":
            return chat_type in ("group", "supergroup")
        if kind == "channel":
            return chat_type == "channel"
        return True

    async def load_dialogs(self, scan_limit: Optional[int] = None, force: bool = False) -> int:
        """
        Читает ВЕСЬ список диалогов в память.

        Постранично отдавать диалоги бессмысленно: чтобы найти личную переписку,
        её сначала нужно встретить при обходе, а у активного аккаунта первые сотни
        позиций занимает лента каналов. Поэтому один раз проходим всё и дальше
        фильтруем и ищем по кэшу — мгновенно и по всем чатам сразу.
        """
        client = self._require_auth()
        if self._dialog_cache and not force:
            return len(self._dialog_cache)

        async with self._dialogs_lock:
            if self._dialog_cache and not force:
                return len(self._dialog_cache)

            limit = scan_limit if scan_limit is not None else self.dialog_scan_limit
            self.dialogs_loading = True
            hub.publish("chats.loading", {"loading": True})
            cache: List[Dict[str, Any]] = []
            try:
                async for dialog in client.iter_dialogs(limit=limit):
                    entity = dialog.entity
                    if entity is None:
                        continue
                    key = entity_key(entity)
                    self._entity_cache[key] = entity

                    info = format_entity(entity)
                    info.update(
                        unread_count=dialog.unread_count,
                        pinned=bool(dialog.pinned),
                        archived=bool(dialog.archived),
                        last_message=(dialog.message.message or "")[:120] if dialog.message else "",
                        last_message_date=self._iso(dialog.message.date) if dialog.message else None,
                    )
                    cache.append(info)
            except Exception as exc:
                print(f"[telegram] не удалось прочитать диалоги: {exc}", flush=True)
                if not cache:
                    self.dialogs_loading = False
                    hub.publish("chats.loading", {"loading": False, "error": str(exc)})
                    raise TelegramError(f"Не удалось получить список чатов: {exc}") from exc

            self._dialog_cache = cache
            self._dialogs_loaded_at = time.time()
            self._dialogs_refreshed = True
            self.dialogs_loading = False
            hub.publish(
                "chats.loading",
                {"loading": False, "total": len(cache), "at": self._dialogs_loaded_at},
            )
            return len(cache)

    @staticmethod
    def _matches_query(info: Dict[str, Any], query: str) -> bool:
        haystack = " ".join(
            str(part or "")
            for part in (
                info.get("title"),
                info.get("username"),
                info.get("first_name"),
                info.get("last_name"),
                info.get("phone"),
                info.get("id"),
            )
        ).lower()
        return all(word in haystack for word in query.lower().split())

    async def dialogs(
        self,
        limit: int = 500,
        kind: str = "all",
        query: Optional[str] = None,
        refresh: bool = False,
        scan_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Отфильтрованный список из кэша + сколько всего подходит под фильтр."""
        await self.load_dialogs(scan_limit=scan_limit, force=refresh)

        query = (query or "").strip()
        matched = [
            info
            for info in self._dialog_cache
            if self.matches_kind(info["type"], kind) and (not query or self._matches_query(info, query))
        ]
        return {
            "chats": [dict(info) for info in matched[:limit]],
            "total": len(matched),
            "loaded": len(self._dialog_cache),
            "loaded_at": self._dialogs_loaded_at,
        }

    async def search_chats(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        """
        Поиск среди тех, с кем переписки ещё нет: по контактам и глобально
        по @username. В кэше диалогов такого человека быть не может.
        """
        client = self._require_auth()
        query = query.strip()
        if not query:
            return []

        try:
            found = await client(functions.contacts.SearchRequest(q=query, limit=limit))
        except Exception as exc:
            print(f"[telegram] глобальный поиск не сработал: {exc}", flush=True)
            return []

        known = {info["id"] for info in self._dialog_cache}
        result: List[Dict[str, Any]] = []
        seen: set = set()
        for entity in list(found.users) + list(found.chats):
            key = entity_key(entity)
            if key in seen or key in known:
                continue
            seen.add(key)
            self._entity_cache[key] = entity
            info = format_entity(entity)
            info.update(unread_count=0, last_message="", last_message_date=None, from_search=True)
            result.append(info)
        return result

    def touch_dialog(self, chat_key: str, text: str, out: bool) -> bool:
        """Обновляет превью в кэше при новом сообщении. False — чата в кэше нет."""
        for index, info in enumerate(self._dialog_cache):
            if info["id"] == chat_key:
                info["last_message"] = (text or "")[:120]
                info["last_message_date"] = datetime.now(timezone.utc).isoformat()
                if not out:
                    info["unread_count"] = (info.get("unread_count") or 0) + 1
                # Свежий чат — наверх, как в самом Telegram.
                self._dialog_cache.insert(0, self._dialog_cache.pop(index))
                return True
        return False

    @staticmethod
    def _iso(value: Optional[datetime]) -> Optional[str]:
        return value.isoformat() if value else None

    async def format_message(self, message, chat_key: Optional[str] = None) -> Dict[str, Any]:
        sender_name = None
        sender_id = None
        sender_username = None
        try:
            sender = message.sender or await message.get_sender()
            if sender is not None:
                sender_id = getattr(sender, "id", None)
                sender_name = entity_title(sender)
                sender_username = getattr(sender, "username", None)
        except Exception:
            sender = None

        if sender_id is None:
            sender_id = utils.get_peer_id(message.from_id) if message.from_id else None
        if not sender_name:
            sender_name = "Я" if message.out else (f"ID {sender_id}" if sender_id else "Неизвестно")

        media_type = None
        if message.media is not None:
            media_type = type(message.media).__name__.replace("MessageMedia", "").lower()

        return {
            "id": message.id,
            "chat_id": chat_key or (str(message.chat_id) if message.chat_id else None),
            "date": self._iso(message.date),
            "text": message.message or "",
            "out": bool(message.out),
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sender_username": sender_username,
            "reply_to_msg_id": message.reply_to.reply_to_msg_id if message.reply_to else None,
            "media_type": media_type,
            "has_media": message.media is not None,
        }

    async def history(
        self,
        chat_id: Union[int, str],
        limit: int = 50,
        offset_id: Optional[int] = None,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        client = self._require_auth()
        entity = await self.resolve(chat_id)
        kwargs: Dict[str, Any] = {"limit": limit}
        if offset_id:
            kwargs["offset_id"] = offset_id
        if search:
            kwargs["search"] = search

        key = entity_key(entity)
        messages = await client.get_messages(entity, **kwargs)
        formatted = [await self.format_message(msg, key) for msg in messages]
        formatted.reverse()  # в UI удобнее от старых к новым
        return formatted

    # ---------- запись ----------

    async def send_message(
        self,
        chat_id: Union[int, str],
        text: str,
        reply_to: Optional[int] = None,
        schedule_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        client = self._require_auth()
        if not text or not text.strip():
            raise TelegramError("Пустое сообщение.")
        entity = await self.resolve(chat_id)

        kwargs: Dict[str, Any] = {}
        if reply_to:
            kwargs["reply_to"] = reply_to
        if schedule_minutes:
            # Telethon ждёт UTC; datetime.now() без tz даёт сдвиг на часовой пояс.
            from datetime import timedelta

            kwargs["schedule"] = datetime.now(timezone.utc) + timedelta(minutes=schedule_minutes)

        message = await client.send_message(entity, text, **kwargs)
        payload = await self.format_message(message, entity_key(entity))

        # Свои отправленные сообщения Telethon обычно НЕ присылает обратно как
        # NewMessage (апдейт приходит результатом самого вызова), поэтому в
        # интерфейсе их не было видно — публикуем событие сами.
        # Отложенные сообщения в ленту чата пока не попадают, их не шлём.
        if not schedule_minutes:
            hub.publish("message", payload)
        return payload

    async def edit_message(self, chat_id: Union[int, str], message_id: int, text: str) -> Dict[str, Any]:
        client = self._require_auth()
        entity = await self.resolve(chat_id)
        message = await client.edit_message(entity, message_id, text)
        return await self.format_message(message, entity_key(entity))

    async def delete_message(self, chat_id: Union[int, str], message_id: int) -> None:
        client = self._require_auth()
        entity = await self.resolve(chat_id)
        await client.delete_messages(entity, [message_id])

    async def mark_read(self, chat_id: Union[int, str]) -> None:
        client = self._require_auth()
        entity = await self.resolve(chat_id)
        await client.send_read_acknowledge(entity)

    async def react(self, chat_id: Union[int, str], message_id: int, emoji: str, big: bool = False) -> None:
        from telethon.tl.types import ReactionEmoji

        client = self._require_auth()
        entity = await self.resolve(chat_id)
        await client(
            functions.messages.SendReactionRequest(
                peer=entity,
                msg_id=message_id,
                big=big,
                reaction=[ReactionEmoji(emoticon=emoji)],
            )
        )

    async def send_file(
        self,
        chat_id: Union[int, str],
        path: str,
        caption: Optional[str] = None,
        voice_note: bool = False,
    ) -> Dict[str, Any]:
        client = self._require_auth()
        entity = await self.resolve(chat_id)
        message = await client.send_file(entity, path, caption=caption, voice_note=voice_note)
        return await self.format_message(message, entity_key(entity))

    async def forward(self, chat_id: Union[int, str], message_id: int, to_chat_id: Union[int, str]) -> List[int]:
        client = self._require_auth()
        source = await self.resolve(chat_id)
        target = await self.resolve(to_chat_id)
        result = await client.forward_messages(target, message_id, source)
        # forward_messages возвращает список, если передан список id, иначе — сообщение.
        messages = result if isinstance(result, list) else [result]
        return [m.id for m in messages if m is not None]

    def typing(self, entity):
        """Контекстный менеджер «печатает…»."""
        return self._require_auth().action(entity, "typing")

    # ---------- события ----------

    async def _on_new_message(self, event) -> None:
        try:
            key = str(event.chat_id)
            payload = await self.format_message(event.message, key)

            # Держим кэш диалогов в актуальном состоянии, чтобы список не устаревал.
            if not self.touch_dialog(key, payload["text"], payload["out"]) and self._dialog_cache:
                hub.publish("chats.stale", {"chat_id": key})

            for handler in self._handlers:
                try:
                    await handler(payload)
                except Exception as exc:  # один обработчик не должен ломать остальные
                    print(f"[telegram] ошибка обработчика: {exc}")
        except Exception as exc:
            print(f"[telegram] не удалось обработать событие: {exc}")


telegram = TelegramService()
