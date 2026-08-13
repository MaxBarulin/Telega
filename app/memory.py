# -*- coding: utf-8 -*-
"""
Долговременная память о собеседнике: по markdown-файлу на чат
(data/memories/<chat>.md). Файл можно править руками и из веб-интерфейса.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from .config import MEMORY_DIR

TEMPLATE = """## Саммари
Информация о собеседнике пока не собрана.

## Факты
"""

_UNSAFE = re.compile(r"[^\w\-]")
_SUMMARY_SECTION = re.compile(r"(## Саммари\n).*?(?=\n## |\Z)", re.DOTALL)


def memory_path(chat_key: str) -> Path:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    safe = _UNSAFE.sub("_", str(chat_key))
    return MEMORY_DIR / f"{safe}.md"


def load_memory(chat_key: str) -> str:
    path = memory_path(chat_key)
    if path.exists():
        return path.read_text(encoding="utf-8")
    return ""


def save_memory(chat_key: str, content: str) -> None:
    memory_path(chat_key).write_text(content.strip() + "\n", encoding="utf-8")


def clear_memory(chat_key: str) -> None:
    path = memory_path(chat_key)
    if path.exists():
        path.unlink()


def add_facts(chat_key: str, facts: list[str]) -> list[str]:
    """Добавляет факты в раздел «## Факты», пропуская дубликаты."""
    path = memory_path(chat_key)
    content = path.read_text(encoding="utf-8") if path.exists() else TEMPLATE
    existing = content.lower()

    added: list[str] = []
    stamp = datetime.now().strftime("%Y-%m-%d")
    block = ""
    for fact in facts:
        fact = fact.strip()
        if not fact or fact.lower() in existing:
            continue
        block += f"- {fact} ({stamp})\n"
        existing += "\n" + fact.lower()
        added.append(fact)

    if not added:
        return []

    if "## Факты" in content:
        content = content.replace("## Факты\n", f"## Факты\n{block}", 1)
    else:
        content = content.rstrip() + f"\n\n## Факты\n{block}"

    path.write_text(content, encoding="utf-8")
    return added


def update_summary(chat_key: str, summary: str) -> None:
    path = memory_path(chat_key)
    content = path.read_text(encoding="utf-8") if path.exists() else TEMPLATE
    if "## Саммари" in content:
        # re.sub интерпретирует \g и подобное в replacement — экранируем текст модели.
        content = _SUMMARY_SECTION.sub(lambda m: m.group(1) + summary.strip() + "\n", content, count=1)
    else:
        content = f"## Саммари\n{summary.strip()}\n\n" + content
    path.write_text(content, encoding="utf-8")
