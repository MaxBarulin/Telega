# -*- coding: utf-8 -*-
"""
Координаты по адресу из объявления — через Nominatim (OpenStreetMap).

Ключ не нужен, но у сервиса жёсткие правила: не чаще запроса в секунду
и обязательный User-Agent. Поэтому запросы идут строго по очереди, а всё
найденное складывается в data/geocache.json.

Два важных отличия от наивного кэша:

* «не найдено» живёт сутки, а не вечно. Иначе одна неудачная формулировка
  адреса запоминается навсегда, и объявление уже никогда не встанет на карту,
  даже когда разбор адресов улучшится.
* сетевая ошибка и отказ по лимиту — это НЕ «адреса не существует».
  Такие ответы не кэшируются, помечаются отдельным статусом и повторяются
  позже: при пакетном разборе Nominatim легко отвечает 429.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..config import DATA_DIR
from .parser import find_suburb

CACHE_PATH = DATA_DIR / "geocache.json"
# Только ASCII: HTTP-заголовки кириллицу не переживают (latin-1).
USER_AGENT = "telegram-llm-bridge/2.0 (personal tool)"
MIN_INTERVAL = 1.2          # правила Nominatim: не чаще 1 запроса в секунду
NEGATIVE_TTL = 24 * 3600    # сколько помнить «не найдено»
RETRY_DELAYS = (2.0, 6.0)   # паузы перед повторами при ошибке/лимите

# Санкт-Петербург и ближайшие пригороды — чтобы «Пражская» не уехала в Прагу.
SPB_VIEWBOX = "29.42,60.25,30.85,59.60"

OK, EMPTY, ERROR = "ok", "empty", "error"


class Geocoder:
    def __init__(self) -> None:
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._last_call = 0.0
        self._client: Optional[httpx.AsyncClient] = None
        self.enabled = True
        self.endpoint = "https://nominatim.openstreetmap.org/search"
        self.city = "Санкт-Петербург"
        self.last_error: Optional[str] = None
        self._load()

    # ---------- кэш ----------

    def _load(self) -> None:
        if not CACHE_PATH.exists():
            return
        try:
            raw = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return

        for key, value in raw.items():
            if isinstance(value, dict) and "result" in value:
                self._cache[key] = value                       # текущий формат
            elif isinstance(value, dict) and "lat" in value:
                self._cache[key] = {"result": value, "ts": time.time()}
            elif value is None:
                # Старые «не найдено» без отметки времени: считаем протухшими,
                # чтобы адреса переспросились после улучшения разбора.
                self._cache[key] = {"result": None, "ts": 0.0}

    def _save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._cache, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, CACHE_PATH)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _cached(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._cache.get(key)
        if entry is None:
            return None
        if entry["result"] is None and time.time() - entry.get("ts", 0) > NEGATIVE_TTL:
            self._cache.pop(key, None)   # «не найдено» протухло — спросим заново
            return None
        return entry

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def negative_count(self) -> int:
        return sum(1 for entry in self._cache.values() if entry["result"] is None)

    def forget(self, query: str) -> None:
        self._cache.pop(query.strip().lower(), None)
        self._save()

    def forget_all(self, metro: Optional[str], address: Optional[str]) -> int:
        """
        Забыть все варианты запроса для объявления.

        У неудачных объявлений geo_query пустой, поэтому чистить кэш только
        по нему бессмысленно — «перечитать» упиралось в тот же отрицательный
        ответ и метка не появлялась.
        """
        removed = 0
        for query, _ in self.queries_for(metro, address):
            if self._cache.pop(query.strip().lower(), None) is not None:
                removed += 1
        if removed:
            self._save()
        return removed

    # ---------- запросы ----------

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(headers={"User-Agent": USER_AGENT})
        return self._client

    # Nominatim по «Пр. Стачек 47» не находит ничего, а по «проспект Стачек 47» — находит.
    # \s* после точки обязателен, иначе «Индустриальный пр.64» склеится в «проспект64».
    ABBREVIATIONS = [
        (r"\bпр-?кт\.?\s*|\bпр\.\s*", "проспект "),
        (r"\bул\.\s*", "улица "),
        (r"\bнаб\.\s*", "набережная "),
        (r"\bш\.\s*", "шоссе "),
        (r"\bпер\.\s*", "переулок "),
        (r"\bб-р\b\s*", "бульвар "),
        (r"\bпос\.\s*", "посёлок "),
        (r"\bд\.\s*(?=\d)", ""),
    ]

    @classmethod
    def normalize(cls, address: str) -> str:
        """«3й Рыбацкий проезд 3» -> «3-й ...», «Пр. Стачек 47» -> «проспект Стачек 47»."""
        value = re.sub(r"\((?:[^()]*)\)", " ", address)               # убрать скобки
        value = re.sub(r"(?<=\d)(й|я|е|го)\b", r"-\1", value)          # 3й -> 3-й
        for pattern, replacement in cls.ABBREVIATIONS:
            value = re.sub(pattern, replacement, value, flags=re.IGNORECASE)
        value = re.sub(r"\bздание\s*(?=\d)", "", value, flags=re.IGNORECASE)
        # «Янино 1» -> «Янино-1»: посёлки с номером пишутся через дефис
        value = re.sub(r"\b(Янино|Мурино|Колпино)\s+(\d)\b", r"\1-\2", value, flags=re.IGNORECASE)
        value = re.sub(r"\s{2,}", " ", value)
        return value.strip(" ,.;")

    @staticmethod
    def simplify(address: str) -> str:
        """Убирает литеру и корпус: «16 г» -> «16», «151 к.4» -> «151»."""
        # Разделитель обязателен, иначе «к» съедается прямо внутри «поселок».
        value = re.sub(
            r"[\s,]+(?:корп\.?|лит(?:ера?)?\.?)\s*\d*[А-Яа-я]?(?![А-Яа-я])",
            "",
            address,
            flags=re.IGNORECASE,
        )
        value = re.sub(r"(\d+)\s*к\.?\s*\d+(?!\d)", r"\1", value, flags=re.IGNORECASE)
        value = re.sub(r"(\d+)\s*[А-Яа-я](?![А-Яа-я\d])", r"\1", value)
        return re.sub(r"\s{2,}", " ", value).strip(" ,.;")

    def queries_for(self, metro: Optional[str], address: Optional[str]) -> List[Tuple[str, str]]:
        """
        Запросы от точного к общему.

        Дом с корпусом и литерой Nominatim часто не знает, зато знает улицу;
        пригороды (Янино, Мурино, Кудрово) не находятся с «Санкт-Петербург»
        в запросе, потому что административно это Ленобласть.
        """
        queries: List[Tuple[str, str]] = []

        if address:
            normalized = self.normalize(address)
            parts = [part.strip() for part in normalized.split(",") if part.strip()]

            queries.append((f"{normalized}, {self.city}", "address"))
            simple = self.simplify(normalized)
            if simple and simple != normalized:
                queries.append((f"{simple}, {self.city}", "address"))
            if len(parts) > 1:
                queries.append((f"{parts[-1]}, {parts[0]}", "address"))
                queries.append((f"{parts[0]}, {self.city}", "address"))
            queries.append((normalized, "address"))  # без города — для области

            # Последний шанс: населённый пункт. Точка встанет в центр посёлка,
            # но это лучше, чем объявление без метки.
            suburb = find_suburb(normalized)
            if suburb:
                queries.append((suburb, "suburb"))

        if metro:
            queries.append((f"метро {metro}, {self.city}", "metro"))
            queries.append((f"метро {metro}", "metro"))
            queries.append((f"{metro}, {self.city}", "metro"))

        seen, unique = set(), []
        for query, source in queries:
            key = query.lower()
            if key not in seen and len(query) > 4:
                seen.add(key)
                unique.append((query, source))
        return unique[:9]

    async def _request(self, query: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Один запрос к Nominatim: ok / empty / error."""
        http = await self._http()
        try:
            response = await http.get(
                self.endpoint,
                params={
                    "q": query,
                    "format": "jsonv2",
                    "limit": 1,
                    "countrycodes": "ru",
                    "viewbox": SPB_VIEWBOX,
                    "bounded": 1,
                    "accept-language": "ru",
                },
                timeout=20.0,
            )
        except httpx.HTTPError as exc:
            return ERROR, {"message": f"сеть: {exc}"}
        finally:
            self._last_call = time.monotonic()

        if response.status_code in (403, 429) or response.status_code >= 500:
            return ERROR, {"message": f"HTTP {response.status_code} (лимит Nominatim)"}
        if response.status_code != 200:
            return ERROR, {"message": f"HTTP {response.status_code}"}

        try:
            data = response.json()
        except json.JSONDecodeError as exc:
            return ERROR, {"message": f"ответ не JSON: {exc}"}

        if not data:
            return EMPTY, None
        item = data[0]
        return OK, {
            "lat": float(item["lat"]),
            "lon": float(item["lon"]),
            "display_name": item.get("display_name"),
        }

    async def lookup(self, query: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        key = query.strip().lower()
        if not key:
            return EMPTY, None
        cached = self._cached(key)
        if cached is not None:
            return (OK, cached["result"]) if cached["result"] else (EMPTY, None)
        if not self.enabled:
            return EMPTY, None

        async with self._lock:
            # Пока ждали очередь, адрес мог появиться в кэше.
            cached = self._cached(key)
            if cached is not None:
                return (OK, cached["result"]) if cached["result"] else (EMPTY, None)

            status, payload = ERROR, None
            for attempt in range(len(RETRY_DELAYS) + 1):
                delay = MIN_INTERVAL - (time.monotonic() - self._last_call)
                if delay > 0:
                    await asyncio.sleep(delay)

                status, payload = await self._request(query)
                if status != ERROR:
                    break
                if attempt < len(RETRY_DELAYS):
                    # 429 от Nominatim лечится паузой, а не отказом от адреса.
                    await asyncio.sleep(RETRY_DELAYS[attempt])

            if status == ERROR:
                self.last_error = (payload or {}).get("message")
                print(f"[geocode] {query}: {self.last_error}", flush=True)
                return ERROR, None      # НЕ кэшируем: адрес может существовать

            self._cache[key] = {"result": payload if status == OK else None, "ts": time.time()}
            self._save()
            return status, payload

    async def resolve(self, metro: Optional[str], address: Optional[str]) -> Dict[str, Any]:
        """Координаты и то, по какому запросу они найдены."""
        had_error = False
        for query, source in self.queries_for(metro, address):
            status, found = await self.lookup(query)
            if status == OK and found:
                return {
                    "lat": found["lat"],
                    "lon": found["lon"],
                    "geo_query": query,
                    "geo_source": source,
                    "geo_status": "ok",
                }
            if status == ERROR:
                had_error = True

        return {
            "lat": None,
            "lon": None,
            "geo_query": None,
            "geo_source": None,
            # error — «сервис не ответил, надо повторить», failed — «такого адреса нет»
            "geo_status": "error" if had_error else "failed",
        }


geocoder = Geocoder()
