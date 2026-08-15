# -*- coding: utf-8 -*-
"""
Что выдаёт автоматизацию и как это убрать.

1. Стиль. Модель пишет «правильно»: с заглавной буквы, точками в конце,
   markdown-разметкой, вежливыми оборотами. Живая переписка выглядит иначе,
   причём у каждого по-своему — поэтому стиль снимается с ваших же
   отправленных сообщений и передаётся модели примерами.
2. Следы ассистента. «Чем могу помочь», «Надеюсь, это поможет», *действия
   в звёздочках*, префикс «Я:» — вырезаем постобработкой, на промпт полагаться
   недостаточно.
3. Ритм. Человек не отвечает мгновенно и иногда пишет двумя сообщениями подряд —
   этим занимается движок (пауза, случайный разброс, разбиение).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Sequence

EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF\U0001F1E6-\U0001F1FF️❤✅❌]+"
)

# Обороты, которые в личной переписке звучат как служба поддержки.
ASSISTANT_PHRASES = [
    r"чем (?:я )?(?:могу|может) (?:вам |тебе )?помочь",
    r"если (?:что|нужно|будут вопросы)[,\s]+(?:обращай(?:ся|тесь)|пиши(?:те)?|спрашивай)",
    r"наде(?:юсь|емся),? (?:это |что это )?помож[ет]",
    r"рад(?:а)? (?:был[аи]? )?помочь",
    r"как (?:языковая модель|искусственный интеллект|ии|нейросеть)",
    r"я (?:—|-)? ?(?:языковая модель|искусственный интеллект|нейросеть|ии[- ]ассистент)",
    r"дай(?:те)? знать, если (?:что-то )?(?:по|нужн)",
    r"обращай(?:ся|тесь), если",
    r"с уважением",
    r"хорошего дня",
    r"(?:let me know if|hope (?:this|that) helps|as an ai|i'?m an ai)",
]
_ASSISTANT_RE = re.compile("|".join(f"(?:{p})" for p in ASSISTANT_PHRASES), re.IGNORECASE)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")
_LABEL_PREFIX = re.compile(r"^\s*(?:я|ответ|assistant|ассистент|бот|model|me)\s*[:：]\s*", re.IGNORECASE)
_CODE_FENCE = re.compile(r"```[a-zA-Z]*\n?(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_ASTERISK_SEGMENT = re.compile(r"\*[^*\n]{1,80}\*")
_HEADING = re.compile(r"^#{1,6}\s*", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.MULTILINE)
_MULTI_NEWLINE = re.compile(r"\n{2,}")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")


@dataclass
class StyleProfile:
    """Как обычно пишет владелец аккаунта."""

    samples: List[str] = field(default_factory=list)
    avg_length: int = 0
    lowercase_start: float = 0.0     # доля сообщений с маленькой буквы
    trailing_period: float = 0.0     # доля сообщений с точкой в конце
    emoji_rate: float = 0.0          # доля сообщений с эмодзи
    question_rate: float = 0.0       # доля сообщений с вопросом
    multiline_rate: float = 0.0

    @property
    def known(self) -> bool:
        return len(self.samples) >= 3


def analyze(own_texts: Sequence[str], max_samples: int = 12) -> StyleProfile:
    texts = [t.strip() for t in own_texts if t and t.strip()]
    texts = [t for t in texts if len(t) <= 400]
    if not texts:
        return StyleProfile()

    total = len(texts)
    letters = [t for t in texts if t[:1].isalpha()]
    return StyleProfile(
        samples=texts[-max_samples:],
        avg_length=round(sum(len(t) for t in texts) / total),
        lowercase_start=(sum(1 for t in letters if t[0].islower()) / len(letters)) if letters else 0.0,
        trailing_period=sum(1 for t in texts if t.endswith(".")) / total,
        emoji_rate=sum(1 for t in texts if EMOJI_RE.search(t)) / total,
        question_rate=sum(1 for t in texts if "?" in t) / total,
        multiline_rate=sum(1 for t in texts if "\n" in t) / total,
    )


def style_block(profile: StyleProfile) -> str:
    """Описание стиля + примеры — идёт в системный промпт."""
    if not profile.known:
        return ""

    rules = [f"обычная длина твоего сообщения — около {profile.avg_length} символов"]
    if profile.lowercase_start > 0.6:
        rules.append("ты почти всегда начинаешь с маленькой буквы")
    if profile.trailing_period < 0.3:
        rules.append("точку в конце ты обычно не ставишь")
    if profile.emoji_rate < 0.15:
        rules.append("эмодзи ты практически не используешь")
    elif profile.emoji_rate > 0.5:
        rules.append("ты часто ставишь эмодзи")
    if profile.question_rate < 0.3:
        rules.append("вопросы задаёшь редко, чаще просто реагируешь")
    if profile.multiline_rate < 0.15:
        rules.append("пишешь одним абзацем, без переносов строк")

    examples = "\n".join(f"> {text}" for text in profile.samples)
    return (
        "\n\n--- Как пишешь именно ты (копируй эту манеру) ---\n"
        + "\n".join(f"- {rule}" for rule in rules)
        + "\n\nТвои реальные сообщения:\n"
        + examples
    )


def humanize(text: str, profile: StyleProfile | None = None) -> str:
    """Убирает следы ассистента и подгоняет оформление под стиль владельца."""
    if not text:
        return ""

    cleaned = text.strip()

    # Модель любит обернуть реплику в кавычки целиком.
    for opening, closing in (('"', '"'), ("«", "»"), ("'", "'"), ("“", "”")):
        if len(cleaned) > 2 and cleaned.startswith(opening) and cleaned.endswith(closing):
            cleaned = cleaned[1:-1].strip()

    cleaned = _LABEL_PREFIX.sub("", cleaned)

    # Markdown и ролевые «*действия*» в чате не пишут.
    cleaned = _CODE_FENCE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE.sub(r"\1", cleaned)
    cleaned = _BOLD.sub(lambda m: m.group(1) or m.group(2), cleaned)
    cleaned = _ASTERISK_SEGMENT.sub("", cleaned)
    cleaned = _HEADING.sub("", cleaned)
    cleaned = _BULLET.sub("", cleaned)

    # Предложения-обороты службы поддержки выкидываем целиком.
    # Разбираем построчно: без этого фраза после переноса строки утаскивала
    # за собой весь остаток текста (перед переносом нет точки — предложение не делилось).
    lines: List[str] = []
    for line in cleaned.split("\n"):
        sentences = [s.strip() for s in _SENTENCE_SPLIT.split(line) if s.strip()]
        kept = [s for s in sentences if not _ASSISTANT_RE.search(s)]
        if kept:
            lines.append(" ".join(kept))
    if lines:
        cleaned = "\n".join(lines)
    else:
        # Единственное предложение, внутри которого есть служебный оборот:
        # вырезаем оборот, а не всю реплику.
        cleaned = _ASSISTANT_RE.sub("", cleaned).strip(" ,.!?—-–")

    cleaned = _MULTI_NEWLINE.sub("\n", cleaned)
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip()

    if profile and profile.known:
        if profile.emoji_rate < 0.15:
            cleaned = EMOJI_RE.sub("", cleaned)
            cleaned = _MULTI_SPACE.sub(" ", cleaned).strip()
        if profile.lowercase_start > 0.6 and cleaned[:1].isupper():
            # Не трогаем имена и «Я»: снижаем регистр только у первого слова,
            # если оно не выглядит именем собственным.
            first, _, rest = cleaned.partition(" ")
            if len(first) > 1 and not first.isupper():
                cleaned = first[:1].lower() + first[1:] + (" " + rest if rest else "")
        if profile.trailing_period < 0.3 and cleaned.endswith(".") and not cleaned.endswith(".."):
            cleaned = cleaned[:-1]

    cleaned = cleaned.strip()
    # От реплики остались одни знаки препинания — это не ответ.
    if len(re.sub(r"\W", "", cleaned, flags=re.UNICODE)) < 2:
        return ""
    return cleaned


def split_reply(text: str, soft_limit: int = 160, max_parts: int = 3) -> List[str]:
    """Длинный ответ разбивает на пару сообщений — как пишет человек."""
    text = text.strip()
    if len(text) <= soft_limit:
        return [text] if text else []

    lines = [line.strip() for line in text.split("\n") if line.strip()]
    parts: List[str] = lines if len(lines) > 1 else _SENTENCE_SPLIT.split(text)
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) < 2:
        return [text]

    # Склеиваем короткие куски, чтобы не сыпать однословными сообщениями.
    merged: List[str] = []
    for part in parts:
        if merged and (len(merged[-1]) < 40 or len(merged) >= max_parts):
            merged[-1] = f"{merged[-1]} {part}".strip()
        else:
            merged.append(part)
    return merged[:max_parts] if merged else [text]
