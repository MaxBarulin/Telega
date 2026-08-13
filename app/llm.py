# -*- coding: utf-8 -*-
"""
Клиент к OpenAI-совместимым LLM (llama.cpp, gen-api.ru, polza.ai).

Все провайдеры говорят по одному протоколу — POST {base_url}/chat/completions,
поэтому отдельных классов на каждого не требуется.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from .config import GenerationConfig, Provider

# Reasoning-модели (Qwen3, DeepSeek-R1 и т.п.) вставляют размышления в текст.
_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.DOTALL | re.IGNORECASE)
_THINK_OPEN = re.compile(r"^.*?</think\s*>", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED = re.compile(r"<think\b[^>]*>.*$", re.DOTALL | re.IGNORECASE)


class LLMError(RuntimeError):
    """Ошибка обращения к LLM, пригодная для показа пользователю."""


def strip_reasoning(text: str) -> str:
    """Убирает <think>…</think> и хвосты незакрытых блоков."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK.sub("", text)
    if "</think" in cleaned.lower():
        cleaned = _THINK_OPEN.sub("", cleaned)
    cleaned = _THINK_UNCLOSED.sub("", cleaned)
    return cleaned.strip()


class LLMClient:
    """Обёртка над httpx с одним переиспользуемым соединением."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(follow_redirects=True)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    @staticmethod
    def _headers(provider: Provider) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        return headers

    @staticmethod
    def _describe_http_error(exc: httpx.HTTPStatusError) -> str:
        body = exc.response.text or ""
        try:
            data = exc.response.json()
            detail = data.get("error")
            if isinstance(detail, dict):
                body = detail.get("message") or json.dumps(detail, ensure_ascii=False)
            elif isinstance(detail, str):
                body = detail
        except Exception:
            pass
        return f"HTTP {exc.response.status_code}: {body[:400]}"

    async def complete(
        self,
        provider: Provider,
        messages: List[Dict[str, str]],
        generation: GenerationConfig,
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        if provider.needs_key and not provider.api_key:
            raise LLMError(f"Для провайдера «{provider.label}» не задан API-ключ.")

        payload: Dict[str, Any] = {
            "model": provider.model,
            "messages": messages,
            "temperature": generation.temperature if temperature is None else temperature,
            "top_p": generation.top_p,
            "max_tokens": generation.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
        }
        if response_format:
            payload["response_format"] = response_format

        url = f"{provider.normalized_base_url()}/chat/completions"
        http = await self._http()
        try:
            response = await http.post(
                url,
                json=payload,
                headers=self._headers(provider),
                timeout=generation.timeout_seconds,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise LLMError(self._describe_http_error(exc)) from exc
        except httpx.TimeoutException as exc:
            raise LLMError(f"Таймаут запроса к {url} ({generation.timeout_seconds:.0f}с).") from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"Нет связи с {url}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"Провайдер вернул не JSON: {exc}") from exc

        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"Пустой ответ провайдера: {json.dumps(data, ensure_ascii=False)[:300]}")

        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            # Некоторые шлюзы возвращают content частями.
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        content = (content or "").strip()

        if not content and message.get("reasoning_content"):
            # Модель ушла в рассуждения и не выдала ответ — сообщаем честно.
            raise LLMError("Модель вернула только рассуждения без ответа. Увеличьте max_tokens.")

        if generation.strip_reasoning:
            content = strip_reasoning(content)

        if not content:
            finish = choices[0].get("finish_reason")
            raise LLMError(f"Модель вернула пустой ответ (finish_reason={finish}).")
        return content

    async def probe(self, provider: Provider, timeout: float = 20.0) -> Dict[str, Any]:
        """Проверка подключения: список моделей + задержка."""
        url = f"{provider.normalized_base_url()}/models"
        http = await self._http()
        started = time.perf_counter()
        try:
            response = await http.get(url, headers=self._headers(provider), timeout=timeout)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise LLMError(self._describe_http_error(exc)) from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"Нет связи с {url}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"Провайдер вернул не JSON: {exc}") from exc

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        items = data.get("data") if isinstance(data, dict) else None
        models = [item.get("id") for item in items or [] if isinstance(item, dict) and item.get("id")]
        return {
            "ok": True,
            "latency_ms": elapsed_ms,
            "models": models,
            "model_available": (not models) or (provider.model in models),
        }


llm_client = LLMClient()
