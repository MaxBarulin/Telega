# -*- coding: utf-8 -*-
"""
Сбор объявлений из чатов-источников.

Разбираем не всю историю, а последние N сообщений (N задаёт пользователь:
10 / 20 / 50). Новые сообщения из тех же чатов долетают в реальном времени.

Тяжёлая часть (запрос к LLM и геокодирование) вынесена в очередь с одним
воркером: так мы не устраиваем шквал запросов ни к модели, ни к Nominatim.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..config import store as config_store
from ..hub import hub
from ..llm import LLMError, llm_client
from ..telegram_service import TelegramError, entity_key, format_entity, telegram
from .geocode import geocoder
from .parser import LLM_PROMPT, ParsedJob, merge, parse_llm_response, parse_rules
from .store import JobStore


class JobService:
    def __init__(self) -> None:
        self.store = JobStore()
        self.sources: Dict[str, Dict[str, Any]] = {}  # chat_key -> инфо об источнике
        self.last_error: Optional[str] = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        self._retry_task: Optional[asyncio.Task] = None
        self._busy = False
        # Прогресс текущей пачки: сколько сообщений взяли в разбор и сколько прошли
        self._batch_total = 0
        self._batch_done = 0
        self._batch_added = 0
        self._last_status = 0.0
        # Сколько объявлений в пачке модель не осилила и разобрали регулярками
        self._llm_failures = 0
        self._llm_off_for_batch = False

    # ---------- жизненный цикл ----------

    async def start(self) -> None:
        cfg = config_store.config.jobs
        self.store.keep = cfg.keep
        geocoder.enabled = cfg.geocode
        if not cfg.enabled:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._worker_loop())
        await self.resolve_sources()

    async def stop(self) -> None:
        for task in (self._worker, self._retry_task):
            if task and not task.done():
                task.cancel()
        self._worker = None
        self._retry_task = None
        self.store.save()
        await geocoder.aclose()

    def status(self) -> Dict[str, Any]:
        cfg = config_store.config.jobs
        return {
            "enabled": cfg.enabled,
            "limit": cfg.limit,
            "use_llm": cfg.use_llm,
            "geocode": cfg.geocode,
            "sources": list(self.sources.values()),
            "configured_sources": cfg.sources,
            "total": len(self.store.all()),
            "without_geo": sum(1 for job in self.store.all() if job.get("lat") is None),
            "queued": self._queue.qsize(),
            "busy": self._busy,
            "batch_total": self._batch_total,
            "batch_done": self._batch_done,
            "batch_added": self._batch_added,
            "llm_failures": self._llm_failures,
            "llm_off_for_batch": self._llm_off_for_batch,
            "auto_collect": cfg.auto_collect,
            "geocache": geocoder.cache_size,
            "last_error": self.last_error,
        }

    # ---------- источники ----------

    async def resolve_sources(self) -> List[Dict[str, Any]]:
        """Превращает @username из настроек в реальные чаты."""
        resolved: Dict[str, Dict[str, Any]] = {}
        errors: List[str] = []

        for source in config_store.config.jobs.sources:
            try:
                entity = await telegram.resolve(source)
            except TelegramError as exc:
                errors.append(f"{source}: {exc}")
                continue
            key = entity_key(entity)
            info = format_entity(entity)
            resolved[key] = {
                "id": key,
                "title": info["title"],
                "username": info.get("username"),
                "source": source,
            }

        self.sources = resolved
        self.last_error = "; ".join(errors) or None
        return list(resolved.values())

    def is_source(self, chat_key: Optional[str]) -> bool:
        return bool(chat_key) and chat_key in self.sources

    # ---------- сбор ----------

    async def refresh(self, limit: Optional[int] = None, force: bool = False) -> Dict[str, Any]:
        """Перечитывает последние N сообщений каждого источника."""
        cfg = config_store.config.jobs
        limit = limit or cfg.limit
        if not self.sources:
            await self.resolve_sources()
        if not self.sources:
            raise TelegramError(self.last_error or "Не задан ни один чат-источник.")

        if self._queue.empty():
            self._batch_total = self._batch_done = self._batch_added = 0
            self._llm_failures = 0
            self._llm_off_for_batch = False

        queued = 0
        for key, info in self.sources.items():
            messages = await telegram.history(key, limit=limit)
            # Свежие — вперёд, чтобы они первыми появились в списке.
            for message in reversed(messages):
                if self._enqueue(message, info, force=force):
                    queued += 1

        hub.publish("jobs.status", self.status())
        return {"queued": queued, "limit": limit, "sources": len(self.sources)}

    async def handle_message(self, payload: Dict[str, Any]) -> None:
        """Новое сообщение из Telegram (подписка на события)."""
        cfg = config_store.config.jobs
        # Слежение выключено — новые сообщения не разбираем, ждём «Обновить».
        if not cfg.enabled or not cfg.auto_collect:
            return
        info = self.sources.get(payload.get("chat_id") or "")
        if info is None:
            return
        if self._enqueue(payload, info):
            hub.publish("jobs.status", self.status())

    def _enqueue(self, message: Dict[str, Any], info: Dict[str, Any], force: bool = False) -> bool:
        text = (message.get("text") or "").strip()
        if len(text) < config_store.config.jobs.min_text_length:
            return False  # «Закрыл», «+», «актуально» — не объявления

        job_id = f"{info['id']}:{message['id']}"
        if not force and self.store.has(job_id):
            return False

        self._queue.put_nowait((message, info, force))
        self._batch_total += 1
        return True

    # ---------- обработка ----------

    async def _worker_loop(self) -> None:
        while True:
            message, info, force = await self._queue.get()
            self._busy = True
            try:
                job = await self._process(message, info)
                if job:
                    self._batch_added += 1
                    hub.publish("job", job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                print(f"[jobs] ошибка разбора: {exc}", flush=True)
            finally:
                self._busy = False
                self._batch_done += 1
                self._queue.task_done()

                if self._queue.empty():
                    self.store.save()
                    hub.publish(
                        "jobs.done",
                        {"processed": self._batch_done, "added": self._batch_added},
                    )
                    self._batch_total = self._batch_done = self._batch_added = 0
                    self._llm_failures = 0
                    self._llm_off_for_batch = False
                    hub.publish("jobs.status", self.status())

                    # Пачка разобрана — добираем адреса, по которым Nominatim
                    # отказал из-за лимита.
                    if self._retry_task is None or self._retry_task.done():
                        self._retry_task = asyncio.create_task(self._retry_later())

                elif time.monotonic() - self._last_status > 0.4:
                    # Без этого счётчик очереди застывает на всё время разбора:
                    # раньше статус уходил в интерфейс только по опустошении очереди.
                    self._last_status = time.monotonic()
                    hub.publish("jobs.status", self.status())

    async def _retry_later(self, delay: float = 20.0) -> None:
        try:
            await asyncio.sleep(delay)
            missing = [
                job for job in self.store.all()
                if job.get("lat") is None and (job.get("address") or job.get("metro"))
            ]
            if missing:
                # Ограничение, чтобы фоновый проход не растянулся на десятки минут:
                # адреса, найденные ранее, берутся из кэша и запросов не тратят.
                result = await self.geocode_missing(limit=25)
                print(f"[jobs] догеокодировано {result['fixed']} из {result['checked']}", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[jobs] повторное геокодирование: {exc}", flush=True)


    async def _process(self, message: Dict[str, Any], info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cfg = config_store.config.jobs
        text = (message.get("text") or "").strip()

        parsed = parse_rules(text)
        if cfg.use_llm:
            parsed = await self._enrich(text, parsed)

        if not self._looks_like_job(parsed, text):
            return None

        geo: Dict[str, Any] = {"lat": None, "lon": None, "geo_status": "skipped", "geo_query": None}
        if cfg.geocode and (parsed.address or parsed.metro):
            geo = await geocoder.resolve(parsed.metro, parsed.address)

        job = self._build(message, info, parsed, geo)
        self.store.put(job)
        return job

    # Столько неудач подряд — и на оставшуюся пачку модель отключается:
    # 35 бесполезных запросов подряд не нужны ни локальной модели, ни платной.
    LLM_STRIKES = 3

    async def _enrich(self, text: str, rules: ParsedJob) -> ParsedJob:
        """Пробуем уточнить разбор моделью; если не вышло — остаются регулярки."""
        provider = config_store.config.provider()
        if provider is None or self._llm_off_for_batch:
            return rules
        try:
            raw = await llm_client.complete(
                provider,
                [
                    {"role": "system", "content": LLM_PROMPT},
                    {"role": "user", "content": text[:4000]},
                ],
                config_store.config.generation,
                temperature=0.1,
                # Reasoning-модели половину бюджета тратят на <think>, и при
                # 500 токенах ответа просто не остаётся (finish_reason=length).
                max_tokens=1200,
            )
        except LLMError as exc:
            self._llm_failures += 1
            # Это не поломка разбора: объявление всё равно разобрано регулярками,
            # поэтому в плашку идёт спокойный счётчик, а не тревожная ошибка.
            print(f"[jobs] LLM не помогла ({self._llm_failures}): {exc}", flush=True)
            if self._llm_failures >= self.LLM_STRIKES and not self._llm_off_for_batch:
                self._llm_off_for_batch = True
                print("[jobs] отключаю модель до конца пачки, разбираю регулярками", flush=True)
                hub.publish("jobs.llm_off", {"failures": self._llm_failures, "reason": str(exc)})
            return rules
        return merge(rules, parse_llm_response(raw))

    @staticmethod
    def _looks_like_job(parsed: ParsedJob, text: str) -> bool:
        """Отсекаем болтовню: у объявления есть хотя бы деньги, место или время."""
        signals = sum(
            1
            for value in (parsed.pay_amount, parsed.place, parsed.when, parsed.contacts or None)
            if value
        )
        return signals >= 2 or (signals == 1 and len(text) > 120)

    def _build(
        self,
        message: Dict[str, Any],
        info: Dict[str, Any],
        parsed: ParsedJob,
        geo: Dict[str, Any],
    ) -> Dict[str, Any]:
        contacts = list(parsed.contacts)

        # «Писать в лс» без ника: контакт — сам автор сообщения.
        author_contact = None
        if message.get("sender_username"):
            author_contact = "@" + message["sender_username"]
        elif message.get("sender_id"):
            author_contact = f"tg://user?id={message['sender_id']}"
        if author_contact and author_contact not in contacts:
            contacts.append(author_contact)

        link = None
        if info.get("username"):
            link = f"https://t.me/{info['username']}/{message['id']}"

        job = {
            "id": f"{info['id']}:{message['id']}",
            "chat_id": info["id"],
            "chat_title": info["title"],
            "message_id": message["id"],
            "date": message.get("date") or datetime.now(timezone.utc).isoformat(),
            "author": message.get("sender_name"),
            "author_contact": author_contact,
            "link": link,
            "text": message.get("text") or "",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "contacts": contacts,
            "phones": parsed.phones,
            "dm_only": parsed.dm_only,
        }
        job.update(
            {
                key: value
                for key, value in parsed.to_dict().items()
                if key not in ("contacts", "phones", "dm_only")
            }
        )
        job.update(geo)
        return job

    async def geocode_missing(self, limit: int = 60) -> Dict[str, Any]:
        """
        Повторная попытка для объявлений без координат.

        Nominatim при пакетном разборе отвечает 429, и объявление остаётся без
        метки, хотя адрес нормальный. Здесь такие адреса спрашиваются заново —
        отрицательный кэш к этому моменту либо протух, либо был ошибкой связи.
        """
        pending = [
            job for job in self.store.all()
            if job.get("lat") is None and (job.get("address") or job.get("metro"))
        ][:limit]

        fixed = 0
        for job in pending:
            if job.get("geo_status") == "error":
                geocoder.forget_all(job.get("metro"), job.get("address"))
            geo = await geocoder.resolve(job.get("metro"), job.get("address"))
            if geo["geo_status"] == "ok":
                job.update(geo)
                fixed += 1
                hub.publish("job", job)
            elif job.get("geo_status") != geo["geo_status"]:
                job["geo_status"] = geo["geo_status"]

        if fixed:
            self.store.save()
        hub.publish("jobs.status", self.status())
        return {"checked": len(pending), "fixed": fixed}


    # ---------- ручные операции ----------

    async def reparse(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.store.get(job_id)
        if job is None:
            return None
        info = self.sources.get(job["chat_id"]) or {
            "id": job["chat_id"],
            "title": job.get("chat_title"),
            "username": None,
        }
        message = {
            "id": job["message_id"],
            "text": job["text"],
            "date": job["date"],
            "sender_name": job.get("author"),
            "sender_username": (job.get("author_contact") or "@").lstrip("@") or None,
        }
        # Чистим все варианты запроса, а не только удачный: у объявления
        # без метки geo_query пустой, и «перечитать» упиралось в тот же
        # отрицательный ответ в кэше.
        geocoder.forget_all(job.get("metro"), job.get("address"))
        updated = await self._process(message, info)
        if updated:
            self.store.save()
            hub.publish("job", updated)
        return updated


jobs = JobService()
