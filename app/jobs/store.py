# -*- coding: utf-8 -*-
"""Хранилище объявлений: data/jobs.json, новые сверху."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..config import DATA_DIR

JOBS_PATH = DATA_DIR / "jobs.json"


class JobStore:
    def __init__(self, keep: int = 500) -> None:
        self.keep = keep
        self._items: Dict[str, Dict[str, Any]] = {}
        self._load()

    # ---------- диск ----------

    def _load(self) -> None:
        if not JOBS_PATH.exists():
            return
        try:
            raw = json.loads(JOBS_PATH.read_text(encoding="utf-8"))
            for item in raw.get("jobs", []):
                if item.get("id"):
                    self._items[item["id"]] = item
        except Exception as exc:
            print(f"[jobs] не удалось прочитать {JOBS_PATH}: {exc}", flush=True)

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {"jobs": self.all()[: self.keep]}
        fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, JOBS_PATH)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ---------- доступ ----------

    @staticmethod
    def sort_key(job: Dict[str, Any]) -> tuple:
        """
        Ключ сортировки — разобранное время, а не строка.

        Со вторым источником даты приходят вперемешку, и сравнение строк
        сломалось бы на любой дате без часового пояса: «...T18:02:00»
        и «...T16:43:18+00:00» — это одно и то же время в разных записях.
        """
        raw = job.get("date")
        stamp = 0.0
        if raw:
            try:
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    # Дату без пояса браузер (Date.parse) считает местной —
                    # трактуем так же, иначе сервер и интерфейс разойдутся
                    # в порядке на величину часового пояса.
                    parsed = parsed.astimezone()
                stamp = parsed.timestamp()
            except ValueError:
                stamp = 0.0
        return (stamp, job.get("message_id") or 0)

    def all(self) -> List[Dict[str, Any]]:
        return sorted(self._items.values(), key=self.sort_key, reverse=True)

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        return self._items.get(job_id)

    def has(self, job_id: str) -> bool:
        return job_id in self._items

    def put(self, job: Dict[str, Any]) -> Dict[str, Any]:
        self._items[job["id"]] = job
        if len(self._items) > self.keep:
            for stale in self.all()[self.keep:]:
                self._items.pop(stale["id"], None)
        return job

    def remove(self, job_id: str) -> bool:
        removed = self._items.pop(job_id, None) is not None
        if removed:
            self.save()
        return removed

    def clear(self) -> None:
        self._items.clear()
        self.save()

    # ---------- выборка ----------

    @staticmethod
    def today_start() -> float:
        """Полночь по местному времени: «сегодня» пользователь считает по себе."""
        now = datetime.now().astimezone()
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def query(
        self,
        text: Optional[str] = None,
        min_pay: Optional[int] = None,
        today_only: bool = False,
        only_geo: bool = False,
        no_geo: bool = False,
        with_contact: bool = False,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        needle = (text or "").strip().lower()
        since = self.today_start() if today_only else None
        result: List[Dict[str, Any]] = []

        for job in self.all():
            if since is not None and self.sort_key(job)[0] < since:
                continue
            if min_pay and (job.get("pay_amount") or 0) < min_pay:
                continue
            if only_geo and job.get("lat") is None:
                continue
            if no_geo and job.get("lat") is not None:
                continue
            if with_contact and not (job.get("contacts") or job.get("author_contact")):
                continue
            if needle:
                haystack = " ".join(
                    str(job.get(field) or "")
                    for field in ("text", "summary", "place", "metro", "address", "author", "pay")
                ).lower()
                if not all(word in haystack for word in needle.split()):
                    continue
            result.append(job)
            if len(result) >= limit:
                break
        return result
