# -*- coding: utf-8 -*-
"""
Менеджер памяти о собеседниках.
Хранит информацию в MEMORY.md файлах для каждого user_id.
"""

import re
from pathlib import Path
from datetime import datetime

MEMORY_DIR = Path(__file__).parent.parent / "memories"


def get_memory_path(user_id: int) -> Path:
    """Путь к файлу памяти для конкретного пользователя."""
    MEMORY_DIR.mkdir(exist_ok=True)
    return MEMORY_DIR / f"{user_id}_MEMORY.md"


def load_memory(user_id: int) -> str:
    """Загрузить память как строку для добавления в system prompt."""
    path = get_memory_path(user_id)
    if path.exists():
        return path.read_text(encoding="utf-8")
    return ""


def add_fact(user_id: int, fact: str):
    """Добавить новый факт о пользователе в секцию ## Факты."""
    path = get_memory_path(user_id)
    content = path.read_text(encoding="utf-8") if path.exists() else _create_template()
    
    timestamp = datetime.now().strftime("%Y-%m-%d")
    new_fact = f"- {fact} ({timestamp})\n"
    
    # Вставляем факт после заголовка ## Факты
    if "## Факты" in content:
        content = content.replace("## Факты\n", f"## Факты\n{new_fact}", 1)
    else:
        content += f"\n## Факты\n{new_fact}"
    
    path.write_text(content, encoding="utf-8")
    print(f"💾 Запомнил факт: {fact}")


def update_summary(user_id: int, summary: str):
    """Обновить секцию ## Саммари."""
    path = get_memory_path(user_id)
    content = path.read_text(encoding="utf-8") if path.exists() else _create_template()
    
    # Заменяем содержимое секции Саммари
    if "## Саммари" in content:
        # Ищем текст между ## Саммари и следующим ## или концом файла
        pattern = r"(## Саммари\n).*?(?=\n## |\Z)"
        content = re.sub(pattern, f"\\1{summary}\n", content, flags=re.DOTALL)
    else:
        content = f"## Саммари\n{summary}\n\n" + content
    
    path.write_text(content, encoding="utf-8")
    print(f"💾 Обновил саммари: {summary[:50]}...")


def _create_template() -> str:
    """Шаблон нового файла памяти."""
    return """## Саммари
Информация о собеседнике пока не собрана.

## Факты
"""
