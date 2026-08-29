# -*- coding: utf-8 -*-
"""
Координаты по адресу из объявления — через Nominatim (OpenStreetMap).

Ключ не нужен, но у сервиса жёсткие правила: не чаще запроса в секунду
и обязательный User-Agent. Поэтому запросы идут строго по очереди, а всё
найденное складывается в data/geocache.json — повторно один и тот же адрес
не спрашиваем никогда.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..config import DATA_DIR
from .parser import find_suburb

CACHE_PATH = DATA_DIR / "geocache.json"
# Только ASCII: HTTP-заголовки кириллицу не переживают (latin-1).
USER_AGENT = "telegram-llm-bridge/2.0 (personal tool)"
MIN_INTERVAL = 1.1  # правила Nominatim: не чаще 1 запроса в секунду

# Санкт-Петербург и ближайшие пригороды — чтобы «Пражская» не уехала в Прагу.
SPB_VIEWBOX = "29.42,60.25,30.85,59.60"


class Geocoder:
    def __init__(self) -> None:
        self._cache: Dict[str, Any] = self._load()
        self._lock = asyncio.Lock()
        self._last_call = 0.0
        self._client: Optional[httpx.AsyncClient] = None
        self.enabled = True
        self.endpoint = "https://nominatim.openstreetmap.org/search"
        self.city = "Санкт-Петербург"

    # ---------- кэш ----------

    def _load(self) -> Dict[str, Any]:
        if CACHE_PATH.exists():
            try:
                return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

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

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def forget(self, query: str) -> None:
        self._cache.pop(query.strip().lower(), None)
        self._save()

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
    # \s* после точки обязателен: «Индустриальный пр.64» иначе склеивается
    # в «проспект64», и адрес перестаёт находиться.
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
        value = re.sub(r"\((?:[^()]*)\)", " ", address)              # убрать скобки
        value = re.sub(r"(?<=\d)(й|я|е|го)\b", r"-\1", value)         # 3й -> 3-й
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
        # «9к1», «151 к.4» -> «9», «151»
        value = re.sub(r"(\d+)\s*к\.?\s*\d+(?!\d)", r"\1", value, flags=re.IGNORECASE)
        # «16 г» -> «16»; за буквой не должно идти цифры, иначе это корпус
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
                # «поселок Янино 1, цветной бульвар 9к1» — улица информативнее посёлка
                queries.append((f"{parts[-1]}, {parts[0]}", "address"))
                queries.append((f"{parts[0]}, {self.city}", "address"))
            queries.append((normalized, "address"))  # без города — для области

            # Последний шанс: населённый пункт из адреса. Точка встанет
            # в центр посёлка, но это лучше, чем объявление без метки.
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

    async def lookup(self, query: str) -> Optional[Dict[str, Any]]:
        key = query.strip().lower()
        if not key:
            return None
        if key in self._cache:
            return self._cache[key]
        if not self.enabled:
            return None

        async with self._lock:
            # Пока ждали очередь, адрес мог появиться в кэше.
            if key in self._cache:
                return self._cache[key]

            delay = MIN_INTERVAL - (time.monotonic() - self._last_call)
            if delay > 0:
                await asyncio.sleep(delay)

            result: Optional[Dict[str, Any]] = None
            try:
                http = await self._http()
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
                self._last_call = time.monotonic()
                response.raise_for_status()
                data = response.json()
                if data:
                    item = data[0]
                    result = {
                        "lat": float(item["lat"]),
                        "lon": float(item["lon"]),
                        "display_name": item.get("display_name"),
                    }
            except Exception as exc:
                # Отрицательный ответ не кэшируем: сеть могла просто отвалиться.
                print(f"[geocode] {query}: {exc}", flush=True)
                self._last_call = time.monotonic()
                return None

            self._cache[key] = result  # в т.ч. None — «такого адреса нет»
            self._save()
            return result

    async def resolve(self, metro: Optional[str], address: Optional[str]) -> Dict[str, Any]:
        """Возвращает координаты и то, по какому запросу они найдены."""
        for query, source in self.queries_for(metro, address):
            found = await self.lookup(query)
            if found:
                return {
                    "lat": found["lat"],
                    "lon": found["lon"],
                    "geo_query": query,
                    "geo_source": source,
                    "geo_status": "ok",
                }
        return {"lat": None, "lon": None, "geo_query": None, "geo_source": None, "geo_status": "failed"}


geocoder = Geocoder()
