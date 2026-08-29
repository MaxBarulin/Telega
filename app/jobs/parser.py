# -*- coding: utf-8 -*-
"""
Разбор объявлений о подработке.

Два слоя. Сначала регулярки: телефоны, @ники, суммы, время, метро и адрес
имеют предсказуемый вид, и модель на них только портит цифры. Затем — LLM,
которая вытаскивает то, что формализовать трудно: суть задачи, сроки, адрес
в свободной форме. Контакты и суммы из регулярок всегда в приоритете.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# ---------- контакты ----------

PHONE_RE = re.compile(r"(?:\+7|\b8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}\b")
USERNAME_RE = re.compile(r"(?<![\w/])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
TME_RE = re.compile(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})\b", re.IGNORECASE)
DM_HINT_RE = re.compile(r"(?:в\s+лс|в\s+личку|в\s+личные|пишите\s+в\s+лс|писать\s+в\s+лс)", re.IGNORECASE)

# ---------- деньги ----------

# 4.400/8 · 3600/8ч · 1800/4/450 · 4950 руб · 450 р/час
MONEY_RE = re.compile(
    r"(?<![\d.,])(\d{1,3}[.\s]\d{3}|\d{3,6})"
    r"\s*(?:руб(?:лей|ля)?|р\.?|₽)?"
    r"(?:\s*/\s*(\d{1,2})\s*(?:ч(?:ас(?:а|ов)?)?)?)?"
    r"(?:\s*/\s*(\d{2,5}))?",
    re.IGNORECASE,
)
PAY_LINE_RE = re.compile(r"опла|плат|зарплат|деньг|₽|руб|/\s*\d{1,2}\s*ч", re.IGNORECASE)

# ---------- время и сроки ----------

RANGE_RE = re.compile(r"(?:с\s*)?(\d{1,2}[:.]\d{2})\s*(?:до|-|—|–)\s*(\d{1,2}[:.]\d{2})")
ARRIVE_RE = re.compile(r"(?:^|\s)к\s*(\d{1,2}[:.]\d{2})", re.IGNORECASE)
SHIFT_RE = re.compile(r"(?<!\d)([2-7]\s*/\s*[1-3])(?!\d)")
DAY_RE = re.compile(
    r"(сегодня|на\s+завтра|завтра|послезавтра|в\s+выходные|в\s+субботу|в\s+воскресенье)",
    re.IGNORECASE,
)
DATE_RE = re.compile(r"(?<![\d.:])(\d{1,2}[./](?:0[1-9]|1[0-2])(?:[./]\d{2,4})?)(?![\d.:])")
WEEKDAY_RE = re.compile(
    r"(?:с\s+)?(понедельник\w*|вторник\w*|сред[ыу]|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*)",
    re.IGNORECASE,
)
DURATION_RE = re.compile(
    r"(?:на\s+)?(\d+\s*(?:день|дня|дней|недел\w+|месяц\w*)|долгий\s+срок|постоянн\w+|разов\w+)",
    re.IGNORECASE,
)

# ---------- место ----------

METRO_RE = re.compile(
    r"(?:^|[\s(])(?:м\.|метро|Ⓜ|Ⓜ|\U0001F687|\U0001F689)️?\s*[:\-]?\s*([А-ЯЁ][А-Яа-яЁё\- ]{2,28})",
    re.IGNORECASE | re.MULTILINE,
)
ADDRESS_HINT_RE = re.compile(
    r"(наб\.|набережн\w+|ул\.|улиц\w+|пр\.|проспект\w*|проезд\w*|шоссе|переул\w*|бульвар\w*|"
    r"линия|д\.\s*\d|корп\w*|ЖК\s+[А-ЯЁ])",
    re.IGNORECASE,
)
ADDRESS_LABEL_RE = re.compile(r"^\s*адрес\s*[:\-]\s*(.+)$", re.IGNORECASE | re.MULTILINE)
# «Пражская 37к3», «Октябрьская наб. 50»
HOUSE_RE = re.compile(r"[А-ЯЁ][А-Яа-яЁё\-]+(?:\s+[А-Яа-яЁё\-\.]+){0,3}\s+\d+[а-яА-Я]?(?:\s*к\s*\d+)?")

# ---------- прочее ----------

PEOPLE_RE = re.compile(
    r"(?:(?:ещё|еще|есть|нужно|требуется)\s+)?(\d{1,2})\s*(?:чел(?:овек|овека)?\.?|мест[оа]?|мест)(?!\w)",
    re.IGNORECASE,
)
NOISE_LINE_RE = re.compile(r"^[\s\W_]+$")

JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class ParsedJob:
    """Разобранное объявление."""

    contacts: List[str] = field(default_factory=list)
    phones: List[str] = field(default_factory=list)
    pay: Optional[str] = None
    pay_amount: Optional[int] = None
    pay_hours: Optional[int] = None
    pay_hourly: Optional[int] = None
    when: Optional[str] = None
    schedule: Optional[str] = None
    duration: Optional[str] = None
    metro: Optional[str] = None
    address: Optional[str] = None
    place: Optional[str] = None
    people: Optional[int] = None
    summary: Optional[str] = None
    dm_only: bool = False
    parsed_by: str = "rules"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _clean_number(raw: str) -> int:
    return int(re.sub(r"[.\s]", "", raw))


def _lines(text: str) -> List[str]:
    return [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not NOISE_LINE_RE.match(line)
    ]


def extract_contacts(text: str) -> Tuple[List[str], List[str]]:
    phones: List[str] = []
    for match in PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) == 11:
            phones.append("+7" + digits[1:])

    usernames = ["@" + name for name in USERNAME_RE.findall(text)]
    usernames += ["@" + name for name in TME_RE.findall(text)]

    seen: set = set()
    contacts: List[str] = []
    for item in usernames + phones:
        low = item.lower()
        if low not in seen:
            seen.add(low)
            contacts.append(item)
    return contacts, list(dict.fromkeys(phones))


def extract_pay(text: str) -> Dict[str, Any]:
    """Оплата. Строки со словом «оплата» важнее случайных чисел в тексте."""
    best: Optional[Dict[str, Any]] = None
    pay_lines: List[str] = []

    for line in _lines(text):
        matches = list(MONEY_RE.finditer(line))
        if not matches:
            continue
        is_pay_line = bool(PAY_LINE_RE.search(line))
        has_rate = any(m.group(2) for m in matches)
        if not is_pay_line and not has_rate:
            continue  # просто число — не сумма

        line_used = False
        for match in matches:
            amount = _clean_number(match.group(1))
            if amount < 300 or amount > 200000:
                continue
            line_used = True
            candidate = {
                "amount": amount,
                "hours": int(match.group(2)) if match.group(2) else None,
                "hourly": int(match.group(3)) if match.group(3) else None,
                "priority": (1 if match.group(2) else 0, 1 if is_pay_line else 0, amount),
            }
            if best is None or candidate["priority"] > best["priority"]:
                best = candidate
        if line_used:
            pay_lines.append(line)

    if best is None:
        return {}
    return {
        "pay": " · ".join(pay_lines[:3]) or None,
        "pay_amount": best["amount"],
        "pay_hours": best["hours"],
        "pay_hourly": best["hourly"],
    }


def extract_time(text: str) -> Dict[str, Any]:
    parts: List[str] = []

    day = DAY_RE.search(text)
    if day:
        parts.append(re.sub(r"^на\s+", "", day.group(1), flags=re.IGNORECASE).capitalize())

    weekday = WEEKDAY_RE.search(text)
    if weekday:
        parts.append(f"с {weekday.group(1).lower()}")

    date = DATE_RE.search(text)
    if date:
        parts.append(date.group(1))

    span = RANGE_RE.search(text)
    if span:
        parts.append(f"{span.group(1).replace('.', ':')}–{span.group(2).replace('.', ':')}")
    else:
        arrive = ARRIVE_RE.search(text)
        if arrive:
            parts.append(f"к {arrive.group(1).replace('.', ':')}")

    result: Dict[str, Any] = {}
    if parts:
        result["when"] = ", ".join(dict.fromkeys(parts))

    shift = SHIFT_RE.search(text)
    if shift:
        result["schedule"] = re.sub(r"\s", "", shift.group(1))

    duration = DURATION_RE.search(text)
    if duration:
        result["duration"] = re.sub(r"\s+", " ", duration.group(1).strip())
    return result


def extract_place(text: str) -> Dict[str, Any]:
    result: Dict[str, Any] = {}

    metro = METRO_RE.search(text)
    if metro:
        station = metro.group(1).strip(" .,:;")
        station = re.split(r"\s{2,}|\s\|", station)[0].strip()
        # «Метро Московская» -> «Московская»; хвост вроде «наб» отсекаем
        if station:
            result["metro"] = station

    labeled = ADDRESS_LABEL_RE.search(text)
    if labeled:
        result["address"] = labeled.group(1).strip()
    else:
        for line in _lines(text):
            if not ADDRESS_HINT_RE.search(line):
                continue
            if PAY_LINE_RE.search(line):
                continue
            cleaned = re.sub(r"^\W+", "", line).strip()
            cleaned = METRO_RE.sub("", cleaned).strip(" ,.|")
            if cleaned:
                result["address"] = cleaned
                break
        else:
            # Ни улицы, ни «адрес:» — ищем «Название 12к3» в первых строках.
            for line in _lines(text)[:6]:
                if PAY_LINE_RE.search(line) or DAY_RE.search(line) or RANGE_RE.search(line):
                    continue
                if USERNAME_RE.search(line) or PHONE_RE.search(line):
                    continue
                house = HOUSE_RE.search(line)
                if house:
                    result["address"] = house.group(0).strip()
                    break

    result["address"] = _dedupe_address(result.get("address"), result.get("metro"))
    if not result["address"]:
        result.pop("address")

    place = ", ".join(part for part in (result.get("metro"), result.get("address")) if part)
    if place:
        result["place"] = place
    return result


def _dedupe_address(address: Optional[str], metro: Optional[str]) -> Optional[str]:
    """«Ⓜ️ Девяткино | ЖК Левитан» -> «ЖК Левитан»: станция уже вынесена отдельно."""
    if not address:
        return None
    cleaned = address
    if metro:
        cleaned = re.sub(re.escape(metro), "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[\s|,;·\-–—]+|[\s|,;·\-–—]+$", "", cleaned)
    return cleaned or None


def extract_people(text: str) -> Optional[int]:
    for match in PEOPLE_RE.finditer(text):
        count = int(match.group(1))
        if 1 <= count <= 50:
            return count
    return None


def build_summary(text: str) -> Optional[str]:
    """Самая содержательная строка: задача, а не время, оплата или адрес."""
    best, best_score = None, 0
    for line in _lines(text):
        if len(line) < 12:
            continue
        if PAY_LINE_RE.search(line) or METRO_RE.search(line) or ADDRESS_LABEL_RE.match(line):
            continue
        if USERNAME_RE.search(line) or PHONE_RE.search(line):
            continue
        score = len(line)
        if re.search(r"работ|задач|нужн|требу|мойк|уборк|груз|подсоб|мусор|помощ", line, re.IGNORECASE):
            score += 40
        if score > best_score:
            best, best_score = line, score
    if not best:
        return None
    best = re.sub(r"^(?:задач[аи]?|работа)\s*[:\-]\s*", "", best, flags=re.IGNORECASE)
    if len(best) <= 200:
        return best
    # Режем по концу предложения, а не посреди слова.
    head = best[:200]
    cut = max(head.rfind("."), head.rfind("!"), head.rfind("?"))
    if cut > 80:
        return head[: cut + 1]
    return head.rsplit(" ", 1)[0] + "…"


def parse_rules(text: str) -> ParsedJob:
    """Разбор без обращения к модели."""
    text = text or ""
    contacts, phones = extract_contacts(text)
    job = ParsedJob(contacts=contacts, phones=phones, parsed_by="rules")

    for key, value in extract_pay(text).items():
        setattr(job, key, value)
    for key, value in extract_time(text).items():
        setattr(job, key, value)
    for key, value in extract_place(text).items():
        setattr(job, key, value)

    job.people = extract_people(text)
    job.summary = build_summary(text)
    job.dm_only = bool(DM_HINT_RE.search(text)) and not contacts
    return job


# ---------- слой LLM ----------

LLM_PROMPT = """Ты разбираешь объявления о подработке из Telegram-чата Санкт-Петербурга.
Верни ТОЛЬКО JSON, без пояснений и markdown:
{
 "summary": "суть работы одной фразой, до 120 символов",
 "when": "когда выходить: день и время, как в объявлении",
 "duration": "срок: одна смена, 2 недели, долгий срок — или null",
 "pay": "оплата строкой, как в объявлении",
 "pay_amount": число рублей за смену или null,
 "metro": "станция метро без слова «метро» или null",
 "address": "улица и дом, ЖК или ориентир — без города и без метро, или null",
 "people": сколько человек нужно, число или null,
 "requirements": "требования одной строкой или null"
}
Не выдумывай ничего, чего нет в тексте: пиши null. Телефоны и ники не извлекай."""


def parse_llm_response(raw: str) -> Dict[str, Any]:
    match = JSON_BLOCK_RE.search(raw or "")
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def merge(rules: ParsedJob, llm: Dict[str, Any]) -> ParsedJob:
    """
    Склейка. Контакты и суммы — только из регулярок: модель регулярно
    путает цифры. Остальное берём у модели там, где регулярки промолчали.
    """
    if not llm:
        return rules

    merged = ParsedJob(**rules.to_dict())
    merged.parsed_by = "rules+llm"

    def pick(name: str, *, prefer_llm: bool = False) -> None:
        value = llm.get(name)
        if value is None:
            return
        if isinstance(value, str):
            value = value.strip()
            if not value or value.lower() in ("null", "none", "-"):
                return
        if getattr(merged, name, None) is None or prefer_llm:
            setattr(merged, name, value)

    pick("summary", prefer_llm=True)
    pick("when")
    pick("duration")
    pick("metro")
    pick("address")

    if merged.people is None and isinstance(llm.get("people"), int):
        merged.people = llm["people"]
    if merged.pay is None and isinstance(llm.get("pay"), str) and llm["pay"].strip():
        merged.pay = llm["pay"].strip()
    if merged.pay_amount is None and isinstance(llm.get("pay_amount"), (int, float)):
        merged.pay_amount = int(llm["pay_amount"])

    requirements = llm.get("requirements")
    if isinstance(requirements, str) and requirements.strip() and merged.summary:
        merged.summary = f"{merged.summary} · {requirements.strip()}"

    merged.place = ", ".join(part for part in (merged.metro, merged.address) if part) or None
    return merged
