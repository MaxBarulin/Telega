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

# В объявлениях часто markdown: «*Адрес:* ул. Народная д.2»
MARKDOWN_RE = re.compile(r"[*_`]+")

METRO_RE = re.compile(
    # ️ — вариационный селектор: «Ⓜ️Девяткино» это Ⓜ + невидимый символ,
    # без него станция после эмодзи не находилась.
    r"(?:^|[\s(\[])(?:м\.|М\.|метро|Метро|МЕТРО|Ⓜ|🚇|🚉)️?\s*[:\-–]?\s*[«\"']?"
    r"([А-ЯЁ][А-Яа-яЁё\- ]{2,28})",
    re.MULTILINE,
)
# Хвосты, которые прилипают к названию станции: «Адмиралтейская СЕГОДНЯ»
METRO_TAIL = {
    "сегодня", "завтра", "срочно", "утром", "днем", "днём", "вечером", "ночью",
    "нужен", "нужны", "нужно", "требуется", "нужeн", "и", "или", "рядом", "мин",
}

PLACE_LABEL_RE = re.compile(
    # Метка бывает не в начале строки: «⭐ Адрес: Казанская 48», «*Адрес:* ...»
    r"(?:^|[\s\W])(?:адрес|место|локация|точка)\s*[:\-–]\s*(.+)$", re.IGNORECASE
)
INLINE_LABEL_RE = re.compile(r"по\s+адресу\s*[:\-–]?\s*(.+)$", re.IGNORECASE)

STREET_RE = re.compile(
    r"(?:^|\W)(ул\.|ул\b|улиц\w*|просп\w*|пр-?кт|пр\.|проспект\w*|наб\.|набережн\w*|"
    r"шоссе|ш\.|проезд\w*|переул\w*|пер\.|бульвар\w*|б-р|линия|аллея|тупик|"
    r"площад\w*|пл\.)(?:\W|$)",
    re.IGNORECASE,
)
POI_RE = re.compile(
    r"(?:^|\W)(ЖК|ТЦ|ТРК|ТРЦ|БЦ|МФК|вокзал\w*|станц\w+|посёлок|поселок|пос\.|дер\.|деревн\w+|"
    # «склад» и «порт» в описании работы встречаются чаще, чем в адресе.
    r"мкр|микрорайон|промзона)(?:\W|$)",
    re.IGNORECASE,
)
# «Пражская 37к3», «Пискарёвский 165к3», «Казанская 48».
# (?![:.]\d) — чтобы «Завтра 10:30» не сошло за номер дома.
HOUSE_RE = re.compile(
    r"[А-ЯЁ][А-Яа-яЁё\-]{2,}(?:\s+[А-Яа-яЁё\-\.]+){0,3}\s+(?:д\.?\s*)?\d+(?![:.]\d)\s*[а-яА-Я]?(?:\s*к\.?\s*\d+)?"
)
# Строки, которые адресом быть не могут
# Строки, которые адресом быть не могут: требования, оплата, описание задачи
NOT_ADDRESS_RE = re.compile(
    r"(срочно|кто\s+рядом|чел\b|человек|людей|нужн\w+|требу\w+|оплат\w+|руб|₽|смена|смены|"
    r"ставка|график|пишите|писать|в\s+лс|звони|опозда\w+|трезв\w+|паспорт|возьм\w+|"
    r"электричк\w*|автобус\w*|добира\w+|ехать|выплат\w+|температур\w+|количество|"
    r"разгрузк\w*|погрузк\w*|уборк\w*|демонтаж\w*|сборк\w*|работы|часов|в\s+дороге|"
    # «Еще 4» формально похоже на «улица + дом», но это про количество людей
    r"ещё|еще|"
    # Месяц засчитываем только рядом с числом: «2 сентября» — дата,
    # а «Октябрьская набережная» — обычная улица.
    r"\d+\s+(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)\w*)",
    re.IGNORECASE,
)

# Хвост после адреса: «дом 59(артикул мебель)», «Кудрово, затем Шушары», «16 г нужно 4»
TAIL_CUT_RE = re.compile(
    # Разделитель забирает [\s,]+, а не \s*: ведущий \s* съедал пробел,
    # и хвост «16 г нужно 4» не обрезался.
    r"(?:\s*\(|[\s,]+(?:затем|потом|оттуда|далее|нужно|нужен|нужны|требуется|"
    r"сколько|это|время|на\s+такси|на\s+месте)\b).*$",
    re.IGNORECASE,
)


# Пригороды и города-спутники Петербурга. В объявлениях они идут без родового
# слова и в любом падеже, поэтому ищем по основе, а возвращаем каноническое имя.
SUBURBS = {
    "кудров": "Кудрово", "мурин": "Мурино", "шушар": "Шушары", "янин": "Янино",
    "петергоф": "Петергоф", "пушкин": "Пушкин", "павловск": "Павловск",
    "колпин": "Колпино", "сестрорецк": "Сестрорецк", "зеленогорск": "Зеленогорск",
    "всеволожск": "Всеволожск", "гатчин": "Гатчина", "кронштадт": "Кронштадт",
    "стрельн": "Стрельна", "токсов": "Токсово", "парголов": "Парголово",
    "металлострой": "Металлострой", "сертолов": "Сертолово", "кузьмолов": "Кузьмолово",
    "красное сел": "Красное Село", "новоселье": "Новоселье", "бугры": "Бугры",
    "янино-1": "Янино-1", "отрадное": "Отрадное", "разметелево": "Разметелево",
}
SUBURB_RE = re.compile(
    r"(?<![А-Яа-яЁё])(" + "|".join(sorted(SUBURBS, key=len, reverse=True)) + r")[а-яё]{0,3}(?![А-Яа-яЁё])",
    re.IGNORECASE,
)


def find_suburb(text: str) -> Optional[str]:
    """«в Зеленогорске», «Срочно Кудрово» -> каноническое название."""
    match = SUBURB_RE.search(text)
    if not match:
        return None
    return SUBURBS[match.group(1).lower()]


def clean_markup(line: str) -> str:
    return MARKDOWN_RE.sub("", line).strip()


def extract_metro(text: str) -> Optional[str]:
    match = METRO_RE.search(clean_markup(text))
    if not match:
        return None
    station = match.group(1)
    # Обрезаем по кавычке, скобке, вертикальной черте
    station = re.split(r"[»\"'|(),.;]", station)[0].strip()

    words = station.split()
    while words and words[-1].lower().strip(".,") in METRO_TAIL:
        words.pop()
    station = " ".join(words).strip(" -–")
    return station if len(station) >= 3 else None


def tidy_address(candidate: str, metro: Optional[str]) -> Optional[str]:
    value = clean_markup(candidate)
    value = TAIL_CUT_RE.sub("", value)
    value = re.sub(r"^\W+", "", value)
    # Убираем упоминание метро — станция хранится отдельно
    value = METRO_RE.sub(" ", " " + value)
    if metro:
        value = re.sub(re.escape(metro), " ", value, flags=re.IGNORECASE)
    value = re.sub(r"\b(?:м\.|метро)\b", " ", value, flags=re.IGNORECASE)
    value = re.sub(r"[^\w\s.,/№-]+$", "", value)  # хвостовые эмодзи и значки
    value = re.sub(r"\s{2,}", " ", value).strip(" ,.;:|-–—/")

    if len(value) < 5 or not re.search(r"[А-Яа-яЁё]{3}", value):
        return None
    return value


def score_candidate(line: str, labelled: bool) -> int:
    score = 0
    if labelled:
        score += 100
    if STREET_RE.search(line):
        score += 60
    if POI_RE.search(line):
        score += 45
    if SUBURB_RE.search(line):
        score += 45
    if HOUSE_RE.search(line):
        score += 30
    if re.search(r"\d", line):
        score += 5
    if NOT_ADDRESS_RE.search(line) and not labelled:
        score -= 90
    if not labelled and (RANGE_RE.search(line) or ARRIVE_RE.search(line) or DAY_RE.search(line)):
        score -= 40  # «Завтра 10:30 один с ремнем» — это про время, а не про адрес
    if len(line) > 90:
        score -= 25
    return score


# Ниже порога кандидат — случайное совпадение, а не адрес.
MIN_PLACE_SCORE = 30


def extract_place(text: str) -> Dict[str, Any]:
    """
    Ищем адрес среди строк объявления.

    Не «первая подходящая строка», а лучшая по сумме признаков: явная метка
    «Адрес:» весит больше родового слова улицы, а строки вроде «Срочно кто
    рядом к 11:00» отбрасываются, хотя формально похожи на «улица + номер».
    """
    result: Dict[str, Any] = {}
    metro = extract_metro(text)
    if metro:
        result["metro"] = metro

    best_score, best_value = 0, None
    for raw in _lines(text):
        line = clean_markup(raw)
        if not line:
            continue

        label = PLACE_LABEL_RE.search(line) or INLINE_LABEL_RE.search(line)
        candidate = label.group(1).strip() if label else line

        score = score_candidate(candidate, bool(label))
        if score < MIN_PLACE_SCORE:
            continue

        value = tidy_address(candidate, metro)
        if not value:
            continue
        if score > best_score:
            best_score, best_value = score, value

    if best_value:
        result["address"] = best_value
    elif not metro:
        # Улицы нет, но упомянут пригород — этого хватит, чтобы поставить метку.
        suburb = find_suburb(text)
        if suburb:
            result["address"] = suburb

    place = ", ".join(part for part in (result.get("metro"), result.get("address")) if part)
    if place:
        result["place"] = place
    return result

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
        if PAY_LINE_RE.search(line) or METRO_RE.search(line) or PLACE_LABEL_RE.match(line):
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
