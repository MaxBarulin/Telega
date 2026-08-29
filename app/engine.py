# -*- coding: utf-8 -*-
"""
Движок ответов: батчинг входящих сообщений, генерация через LLM,
режимы «подсказка» и «авто», обновление памяти о собеседнике.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from .config import ChatMode, store
from .hub import hub
from .llm import LLMError, llm_client
from .memory import add_facts, load_memory, update_summary
from .style import StyleProfile, analyze, humanize, split_reply, style_block
from .telegram_service import TelegramError, entity_title, telegram

MAX_SUGGESTIONS = 200

# Одно длинное сообщение (пересланная статья, разбор от нейросети) легко занимает
# больше всей остальной переписки: в живом чате встречались 12 600 символов при
# 17 000 во всей истории. Модель считает такой текст и темой разговора, и образцом
# того, «как я пишу», — ответы уезжают в сторону. Поэтому режем и сообщение, и всю
# историю целиком, всегда сохраняя свежий хвост.
MAX_MESSAGE_CHARS = 600
MAX_HISTORY_CHARS = 6000
TYPING_CHARS_PER_SECOND = 18.0
MAX_TYPING_SECONDS = 8.0

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)

MEMORY_PROMPT = (
    "Ты извлекаешь факты о собеседнике из переписки. "
    "Верни ТОЛЬКО JSON вида "
    '{"facts": ["короткий факт", ...], "summary": "2-3 предложения о собеседнике"}. '
    "В facts добавляй лишь новые устойчивые факты (имя, возраст, город, работа, интересы, планы), "
    "которых ещё нет в текущей памяти. Если нового нет — верни пустой список. "
    "Без пояснений и markdown."
)


class ReplyEngine:
    def __init__(self) -> None:
        self._debounce: Dict[str, asyncio.Task] = {}
        self._generating: Dict[str, asyncio.Task] = {}
        self._pending_ids: Dict[str, List[int]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self.suggestions: Dict[str, Dict[str, Any]] = {}

    # ---------- служебное ----------

    def _lock(self, chat_key: str) -> asyncio.Lock:
        lock = self._locks.get(chat_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[chat_key] = lock
        return lock

    def pending_suggestions(self, chat_key: Optional[str] = None) -> List[Dict[str, Any]]:
        items = [s for s in self.suggestions.values() if s["status"] == "pending"]
        if chat_key:
            items = [s for s in items if s["chat_id"] == chat_key]
        return sorted(items, key=lambda s: s["created_at"])

    def _remember(self, suggestion: Dict[str, Any]) -> None:
        self.suggestions[suggestion["id"]] = suggestion
        if len(self.suggestions) > MAX_SUGGESTIONS:
            for key in list(self.suggestions)[: len(self.suggestions) - MAX_SUGGESTIONS]:
                self.suggestions.pop(key, None)

    def _drop_pending(self, chat_key: str, reason: str = "superseded") -> None:
        for suggestion in self.pending_suggestions(chat_key):
            suggestion["status"] = reason
            hub.publish("suggestion.resolved", {"id": suggestion["id"], "status": reason})

    async def shutdown(self) -> None:
        for task in list(self._debounce.values()) + list(self._generating.values()):
            task.cancel()
        self._debounce.clear()
        self._generating.clear()

    # ---------- входящие сообщения ----------

    async def handle_incoming(self, message: Dict[str, Any]) -> None:
        chat_key = message.get("chat_id")
        hub.publish("message", message)
        if not chat_key:
            return

        config = store.config
        chat_cfg = config.chat(chat_key)

        if message.get("out"):
            # Ответили сами — подсказка устарела, таймер сбрасываем.
            self._cancel_debounce(chat_key)
            self._drop_pending(chat_key, "obsolete")
            return

        if chat_cfg.mode == "off":
            return

        if config.mark_as_read:
            try:
                await telegram.mark_read(chat_key)
            except Exception:
                pass

        self._pending_ids.setdefault(chat_key, []).append(message["id"])
        self._cancel_debounce(chat_key)
        self._debounce[chat_key] = asyncio.create_task(self._wait_then_reply(chat_key, chat_cfg.mode))
        hub.publish("batch.waiting", {"chat_id": chat_key, "seconds": config.debounce_seconds})

    def _cancel_debounce(self, chat_key: str) -> None:
        task = self._debounce.pop(chat_key, None)
        if task and not task.done():
            task.cancel()

    async def _wait_then_reply(self, chat_key: str, mode: ChatMode) -> None:
        config = store.config
        # Ровно одинаковая задержка перед каждым ответом заметна не меньше,
        # чем мгновенный ответ, — добавляем случайный разброс.
        pause = config.debounce_seconds + random.uniform(0, max(0.0, config.reply_jitter_seconds))
        try:
            await asyncio.sleep(pause)
        except asyncio.CancelledError:
            return

        trigger_ids = self._pending_ids.pop(chat_key, [])
        try:
            suggestion = await self.generate(chat_key, trigger_ids=trigger_ids)
        except (LLMError, TelegramError) as exc:
            hub.publish("error", {"chat_id": chat_key, "message": str(exc)})
            return
        except asyncio.CancelledError:
            return
        except Exception as exc:
            hub.publish("error", {"chat_id": chat_key, "message": f"Неожиданная ошибка: {exc}"})
            return

        if mode == "auto":
            try:
                await self.approve(suggestion["id"])
            except (LLMError, TelegramError) as exc:
                hub.publish("error", {"chat_id": chat_key, "message": str(exc)})

    # ---------- генерация ----------

    async def build_messages(self, chat_key: str) -> List[Dict[str, str]]:
        messages, _ = await self.build_context(chat_key)
        return messages

    @staticmethod
    def _fit_history(blocks: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """Оставляет свежий хвост переписки в пределах бюджета символов."""
        kept: List[Dict[str, str]] = []
        budget = MAX_HISTORY_CHARS
        for block in reversed(blocks):
            size = len(block["content"])
            if kept and size > budget:
                break
            kept.append(block)
            budget -= size
        kept.reverse()
        return kept or blocks[-1:]


    async def build_context(self, chat_key: str) -> tuple[List[Dict[str, str]], StyleProfile]:
        """Сообщения для LLM + профиль стиля владельца аккаунта."""
        config = store.config
        entity = await telegram.resolve(chat_key)
        history = await telegram.history(chat_key, limit=config.generation.history_limit)

        title = entity_title(entity)
        my_name = (telegram.me or {}).get("title") or "я"

        system = config.prompt_for(chat_key)
        system += f"\n\nСобеседник: {title}. Ты пишешь от лица: {my_name}."
        # Пользовательский промпт часто описывает только манеру («отвечай в стиле…»),
        # и без описания самой задачи модель выдаёт стилистически похожий, но
        # не относящийся к разговору текст. Каркас задачи добавляем всегда.
        system += (
            "\n\nЗадача: продолжить переписку — написать ОДНО следующее сообщение"
            " в ответ на последнюю реплику собеседника."
            " Отвечай по существу именно последнего сообщения, не пересказывай историю"
            " и не повторяй уже сказанное. История ниже дана только для контекста."
            " Выведи только текст сообщения, без пояснений, без кавычек и без подписи."
        )

        # Стиль снимаем с собственных сообщений в этом же чате: с разными людьми
        # человек пишет по-разному.
        profile = analyze([item.get("text") or "" for item in history if item.get("out")])
        if config.mimic_style:
            system += style_block(profile)

        memory = load_memory(chat_key).strip()
        if memory:
            system += f"\n\n--- Что известно о собеседнике ---\n{memory}"

        messages: List[Dict[str, str]] = [{"role": "system", "content": system}]
        is_group = format_is_group(entity)

        for item in history:
            text = (item.get("text") or "").strip()
            if not text and item.get("has_media"):
                text = f"[{item.get('media_type') or 'вложение'}]"
            if not text:
                continue
            if len(text) > MAX_MESSAGE_CHARS:
                text = text[:MAX_MESSAGE_CHARS].rsplit(" ", 1)[0] + " […]"


            role = "assistant" if item["out"] else "user"
            if is_group and role == "user":
                text = f"{item.get('sender_name') or 'Собеседник'}: {text}"

            if len(messages) > 1 and messages[-1]["role"] == role:
                messages[-1]["content"] += "\n" + text
            else:
                messages.append({"role": role, "content": text})

        if len(messages) == 1:
            raise LLMError("В чате нет сообщений для контекста.")

        messages = [messages[0]] + self._fit_history(messages[1:])

        # Последняя реплика собеседника теряется в хвосте длинной истории
        # (в живой переписке это сотни коротких «ок» и «ага»), поэтому
        # повторяем её отдельно — это заметно повышает попадание в тему.
        if messages[-1]["role"] == "user":
            last = messages[-1]["content"].strip()
            if len(last) > 400:
                last = last[-400:]
            messages.append({
                "role": "system",
                "content": f"Последнее сообщение собеседника, на которое нужно ответить:\n{last}",
            })

        return messages, profile

    async def generate(
        self,
        chat_key: str,
        trigger_ids: Optional[List[int]] = None,
        instruction: Optional[str] = None,
    ) -> Dict[str, Any]:
        config = store.config
        provider = config.provider()
        if provider is None:
            raise LLMError("Активный LLM-провайдер не настроен.")

        async with self._lock(chat_key):
            messages, profile = await self.build_context(chat_key)
            if instruction:
                messages.append({"role": "system", "content": f"Дополнительное указание: {instruction}"})

            hub.publish("generating", {"chat_id": chat_key, "provider": provider.id})
            started = time.perf_counter()
            raw = await llm_client.complete(provider, messages, config.generation)
            elapsed_ms = int((time.perf_counter() - started) * 1000)

        text = humanize(raw, profile if config.mimic_style else None) if config.humanize else raw
        if not text:
            raise LLMError("После очистки от служебных оборотов ответ оказался пустым.")

        self._drop_pending(chat_key, "superseded")
        suggestion = {
            "id": uuid.uuid4().hex,
            "chat_id": chat_key,
            "text": text,
            "status": "pending",
            "created_at": time.time(),
            "provider": provider.id,
            "model": provider.model,
            "latency_ms": elapsed_ms,
            "trigger_ids": trigger_ids or [],
            # Что выдала модель до очистки — видно в интерфейсе, если отличается.
            "raw": raw if raw != text else None,
        }
        self._remember(suggestion)
        hub.publish("suggestion", suggestion)
        return suggestion

    # ---------- отправка ----------

    async def approve(self, suggestion_id: str, text: Optional[str] = None) -> Dict[str, Any]:
        suggestion = self.suggestions.get(suggestion_id)
        if suggestion is None:
            raise TelegramError("Подсказка не найдена (возможно, устарела).")
        if suggestion["status"] != "pending":
            raise TelegramError(f"Подсказка уже обработана: {suggestion['status']}.")

        final_text = (text or suggestion["text"]).strip()
        if not final_text:
            raise TelegramError("Пустой текст ответа.")

        chat_key = suggestion["chat_id"]
        config = store.config
        reply_to = None
        if config.reply_to_message and suggestion["trigger_ids"]:
            reply_to = suggestion["trigger_ids"][-1]

        chunks = split_reply(final_text) if config.split_long_replies else [final_text]
        sent = None
        for index, chunk in enumerate(chunks):
            if config.typing_simulation:
                try:
                    entity = await telegram.resolve(chat_key)
                    delay = min(len(chunk) / TYPING_CHARS_PER_SECOND, MAX_TYPING_SECONDS)
                    async with telegram.typing(entity):
                        await asyncio.sleep(delay)
                except Exception:
                    pass
            sent = await telegram.send_message(
                chat_key, chunk, reply_to=reply_to if index == 0 else None
            )
            if index < len(chunks) - 1:
                await asyncio.sleep(random.uniform(0.7, 2.0))

        suggestion["status"] = "sent"
        suggestion["text"] = final_text
        hub.publish("suggestion.resolved", {"id": suggestion_id, "status": "sent"})

        if store.config.memory_autoupdate and store.config.chat(chat_key).memory_enabled:
            asyncio.create_task(self._update_memory(chat_key))

        return sent

    def discard(self, suggestion_id: str) -> None:
        suggestion = self.suggestions.get(suggestion_id)
        if suggestion is None:
            raise TelegramError("Подсказка не найдена.")
        suggestion["status"] = "discarded"
        hub.publish("suggestion.resolved", {"id": suggestion_id, "status": "discarded"})

    # ---------- память ----------

    async def _update_memory(self, chat_key: str) -> None:
        config = store.config
        provider = config.provider()
        if provider is None:
            return
        try:
            messages = await self.build_messages(chat_key)
            transcript = "\n".join(
                f"{'Я' if m['role'] == 'assistant' else 'Собеседник'}: {m['content']}"
                for m in messages[1:]
            )[-6000:]
            memory = load_memory(chat_key).strip() or "(пусто)"

            raw = await llm_client.complete(
                provider,
                [
                    {"role": "system", "content": MEMORY_PROMPT},
                    {
                        "role": "user",
                        "content": f"Текущая память:\n{memory}\n\nПереписка:\n{transcript}",
                    },
                ],
                config.generation,
                temperature=0.1,
                max_tokens=400,
            )
            match = _JSON_BLOCK.search(raw)
            if not match:
                return
            data = json.loads(match.group(0))
        except (LLMError, TelegramError, json.JSONDecodeError, ValueError):
            return
        except Exception:
            return

        facts = [str(f) for f in (data.get("facts") or []) if str(f).strip()]
        added = add_facts(chat_key, facts) if facts else []
        summary = (data.get("summary") or "").strip()
        if summary:
            update_summary(chat_key, summary)
        if added or summary:
            hub.publish("memory.updated", {"chat_id": chat_key, "facts": added})


def format_is_group(entity) -> bool:
    from telethon.tl.types import Channel, Chat

    return isinstance(entity, Chat) or (isinstance(entity, Channel) and bool(entity.megagroup))


engine = ReplyEngine()
