# -*- coding: utf-8 -*-
"""
Конфигурация для Telegram LLM Client.
"""

# === Таймауты ===
DEBOUNCE_SECONDS = 15.0  # Ждём 15 секунд после последнего сообщения

# === Контекст ===
MAX_HISTORY = 30
MAX_OUTPUT_TOKENS = 2048

# === API ===
KOBOLD_API_URL = "http://localhost:5001/api/v1/generate"
GEMINI_MODEL = "gemma4:latest"
GEMINI_BASE_URL = "https://u5277dno-gemma-5923.dslab.tech/proxy/11434/v1"

# === System Prompt ===
SYSTEM_PROMPT = """Ты собеседник в Telegram чате. Правила:
- Отвечай КРАТКО (1-3 предложения максимум)
- Соответствуй длине и стилю сообщений собеседника
- Если он пишет коротко — отвечай коротко
- Не задавай много вопросов подряд
- Веди себя естественно, как обычный человек
- Пиши на том языке, на котором пишет собеседник"""

# === Gemini Function Calling Tools ===
MEMORY_TOOLS = [{
    "function_declarations": [
        {
            "name": "remember_fact",
            "description": "Запомнить важный факт о собеседнике (имя, возраст, интересы, работа, город и т.д.). Вызывай когда узнаёшь что-то новое и важное о человеке.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "Факт о собеседнике. Примеры: 'Зовут Маша', 'Живёт в Москве', 'Любит аниме', 'Работает программистом'"
                    }
                },
                "required": ["fact"]
            }
        },
        {
            "name": "update_summary",
            "description": "Обновить общее краткое описание собеседника. Вызывай периодически чтобы актуализировать информацию после нескольких сообщений.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Краткое саммари о собеседнике (2-3 предложения максимум)"
                    }
                },
                "required": ["summary"]
            }
        }
    ]
}]
