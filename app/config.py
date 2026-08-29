# -*- coding: utf-8 -*-
"""
Конфигурация приложения.

Секреты Telegram (api_id/api_hash/сессия) читаются из .env — они не меняются
из веб-интерфейса. Всё остальное (LLM-провайдеры, параметры генерации,
режимы чатов) хранится в data/config.json и правится из UI.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Dict, List, Literal, Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
MEMORY_DIR = DATA_DIR / "memories"
CONFIG_PATH = DATA_DIR / "config.json"

# .env рядом с проектом; второй вызов подхватит .env из текущего каталога,
# если приложение запущено откуда-то ещё (override=False — первый выигрывает).
load_dotenv(BASE_DIR / ".env")
load_dotenv()

ChatMode = Literal["off", "suggest", "auto"]

# Необязательная защита веб-интерфейса. Если задан, /api и /ws требуют токен.
WEB_AUTH_TOKEN = (os.getenv("WEB_AUTH_TOKEN") or "").strip()

DEFAULT_SYSTEM_PROMPT = """Ты пишешь сообщения в Telegram от лица владельца аккаунта — как продолжение его личной переписки, а не как ассистент.

Главное правило: сообщение должно быть неотличимо от того, что человек набирает в чате с телефона.

Как писать:
- Коротко: 1-2 предложения. Длинный складный ответ — первый признак автоматизации.
- Подстраивайся под собеседника: его длина, тон, язык, уровень формальности.
- Никакой markdown-разметки, списков, заголовков и действий в звёздочках.
- Не здоровайся, если разговор уже идёт, и не начинай с обращения по имени.
- Не задавай вопрос в каждом сообщении — иногда достаточно просто отреагировать.
- Не пересказывай и не повторяй сообщение собеседника своими словами.
- Никогда не используй обороты ассистента: «чем могу помочь», «надеюсь, это поможет»,
  «если что, обращайтесь», «как языковая модель». В личной переписке так не пишут.
- Не извиняйся без причины и не будь приторно вежливым.
- Не подписывайся и не ставь перед текстом своё имя.
- Пиши только сам текст сообщения, без пояснений и вариантов на выбор."""


class TelegramSettings(BaseModel):
    """Читается только из окружения."""

    api_id: Optional[int] = None
    api_hash: Optional[str] = None
    session_name: str = "telegram_session"
    session_string: Optional[str] = None

    @property
    def configured(self) -> bool:
        return bool(self.api_id and self.api_hash)

    @property
    def session_path(self) -> str:
        """Абсолютный путь к файлу сессии (чтобы не зависеть от cwd)."""
        name = self.session_name
        if os.path.isabs(name) or os.sep in name or "/" in name:
            return name
        return str(BASE_DIR / name)


def _load_telegram_settings() -> TelegramSettings:
    raw_id = (os.getenv("TELEGRAM_API_ID") or "").strip()
    api_id: Optional[int] = None
    if raw_id.isdigit():
        api_id = int(raw_id)

    session_string = (os.getenv("TELEGRAM_SESSION_STRING") or "").strip() or None
    # В .env.example лежит заглушка — строка сессии Telethon всегда начинается с "1"
    # и заметно длиннее. Отсекаем мусор, чтобы не падать на старте.
    if session_string and len(session_string) < 100:
        session_string = None

    return TelegramSettings(
        api_id=api_id,
        api_hash=(os.getenv("TELEGRAM_API_HASH") or "").strip() or None,
        session_name=(os.getenv("TELEGRAM_SESSION_NAME") or "telegram_session").strip(),
        session_string=session_string,
    )


class Provider(BaseModel):
    """OpenAI-совместимый провайдер (chat/completions)."""

    id: str
    label: str
    base_url: str
    model: str
    api_key: str = ""
    needs_key: bool = True
    builtin: bool = False

    def normalized_base_url(self) -> str:
        return self.base_url.rstrip("/")


def _env_key(*names: str) -> str:
    for name in names:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def default_providers() -> Dict[str, Provider]:
    return {
        "local": Provider(
            id="local",
            label="Локальный llama.cpp",
            base_url="http://127.0.0.1:8080/v1",
            model="Qwen3.6-35B-A3B",
            api_key=_env_key("LOCAL_API_KEY"),
            needs_key=False,
            builtin=True,
        ),
        "gen-api": Provider(
            id="gen-api",
            label="gen-api.ru",
            base_url="https://proxy.gen-api.ru/v1",
            model="deepseek-v4-flash",
            api_key=_env_key("GEN_API_KEY", "GENAPI_API_KEY"),
            needs_key=True,
            builtin=True,
        ),
        "polza": Provider(
            id="polza",
            label="polza.ai",
            base_url="https://polza.ai/api/v1",
            model="deepseek/deepseek-v4-flash-0731",
            api_key=_env_key("POLZA_API_KEY"),
            needs_key=True,
            builtin=True,
        ),
    }


class GenerationConfig(BaseModel):
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    temperature: float = 0.7
    top_p: float = 0.95
    max_tokens: int = 512
    history_limit: int = 30
    timeout_seconds: float = 180.0
    strip_reasoning: bool = True


class ChatConfig(BaseModel):
    mode: ChatMode = "off"
    system_prompt: Optional[str] = None
    title: Optional[str] = None
    memory_enabled: bool = True



class JobsConfig(BaseModel):
    """Вкладка «Подработки»: разбор объявлений из чатов с халтурой."""

    enabled: bool = True
    # Каналы-источники: @username или id
    sources: List[str] = Field(default_factory=lambda: ["haltura4you"])
    # Сколько ПОСЛЕДНИХ сообщений разбирать (10 / 20 / 50 — выбор в интерфейсе)
    limit: int = 20
    use_llm: bool = True
    geocode: bool = True
    # Следить за чатами: разобрать последние N сообщений при запуске и
    # разбирать новые сообщения по мере их появления. Выключено — сбор
    # идёт только по кнопке «Обновить».
    auto_collect: bool = True
    keep: int = 500
    min_text_length: int = 40


class AppConfig(BaseModel):
    active_provider: str = "local"
    providers: Dict[str, Provider] = Field(default_factory=default_providers)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    chats: Dict[str, ChatConfig] = Field(default_factory=dict)
    jobs: JobsConfig = Field(default_factory=JobsConfig)

    # Поведение авто-ответчика
    debounce_seconds: float = 8.0
    # Случайная добавка к паузе: одинаковая задержка ответа сама по себе
    # выглядит как автоматика.
    reply_jitter_seconds: float = 7.0
    typing_simulation: bool = True
    # Подставлять в промпт примеры ваших же сообщений и чистить ответ
    # от «ассистентских» оборотов и markdown.
    mimic_style: bool = True
    humanize: bool = True
    # Длинный ответ отправлять двумя-тремя сообщениями подряд.
    split_long_replies: bool = True
    mark_as_read: bool = True
    reply_to_message: bool = False
    # Автоматически дописывать память о собеседнике после каждого ответа
    # (это дополнительный запрос к LLM, поэтому по умолчанию выключено).
    memory_autoupdate: bool = False

    def provider(self) -> Optional[Provider]:
        return self.providers.get(self.active_provider)

    def chat(self, key: str) -> ChatConfig:
        return self.chats.get(key, ChatConfig())

    def prompt_for(self, key: str) -> str:
        chat = self.chats.get(key)
        if chat and chat.system_prompt and chat.system_prompt.strip():
            return chat.system_prompt.strip()
        return self.generation.system_prompt


class ConfigStore:
    """Конфиг в JSON-файле с атомарной записью."""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._config = self._load()

    def _load(self) -> AppConfig:
        if not self.path.exists():
            return AppConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            config = AppConfig.model_validate(raw)
        except Exception as exc:  # повреждённый файл не должен ронять запуск
            print(f"[config] не удалось прочитать {self.path}: {exc}. Беру значения по умолчанию.")
            return AppConfig()

        # Настройка переехала с refresh_on_start на auto_collect: переносим
        # сохранённое значение, чтобы выбор пользователя не сбросился.
        legacy = raw.get("jobs", {}).get("refresh_on_start")
        if legacy is not None and "auto_collect" not in raw.get("jobs", {}):
            config.jobs.auto_collect = bool(legacy)

        # Гарантируем наличие встроенных провайдеров и подтягиваем ключи из .env,
        # если в файле они пустые.
        for pid, default in default_providers().items():
            existing = config.providers.get(pid)
            if existing is None:
                config.providers[pid] = default
            elif not existing.api_key and default.api_key:
                existing.api_key = default.api_key
        if config.active_provider not in config.providers:
            config.active_provider = "local"
        return config

    @property
    def config(self) -> AppConfig:
        return self._config

    def save(self) -> None:
        with self._lock:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            payload = self._config.model_dump_json(indent=2)
            fd, tmp_path = tempfile.mkstemp(dir=str(DATA_DIR), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_path, self.path)
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)

    def update(self, **changes) -> AppConfig:
        for key, value in changes.items():
            setattr(self._config, key, value)
        self.save()
        return self._config

    def set_chat(self, key: str, **changes) -> ChatConfig:
        chat = self._config.chats.get(key) or ChatConfig()
        for field, value in changes.items():
            if value is not None:
                setattr(chat, field, value)
        self._config.chats[key] = chat
        self.save()
        return chat


telegram_settings = _load_telegram_settings()
store = ConfigStore()
