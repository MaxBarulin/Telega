# -*- coding: utf-8 -*-
"""Настройки подключения к LLM и поведения бота."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, HTTPException

from ..config import DEFAULT_SYSTEM_PROMPT, Provider, store
from ..hub import hub
from ..llm import llm_client
from ..schemas import BehaviourUpdate, GenerationUpdate, ProviderCreate, ProviderUpdate

router = APIRouter(prefix="/api/settings", tags=["settings"])


def provider_public(provider: Provider) -> Dict[str, Any]:
    """Провайдер без ключа: наружу отдаём только факт наличия и хвост."""
    key = provider.api_key or ""
    return {
        "id": provider.id,
        "label": provider.label,
        "base_url": provider.base_url,
        "model": provider.model,
        "needs_key": provider.needs_key,
        "builtin": provider.builtin,
        "has_key": bool(key),
        "key_preview": f"…{key[-4:]}" if len(key) > 4 else ("****" if key else ""),
    }


def snapshot() -> Dict[str, Any]:
    config = store.config
    return {
        "active_provider": config.active_provider,
        "providers": [provider_public(p) for p in config.providers.values()],
        "generation": config.generation.model_dump(),
        "default_system_prompt": DEFAULT_SYSTEM_PROMPT,
        "behaviour": {
            "debounce_seconds": config.debounce_seconds,
            "reply_jitter_seconds": config.reply_jitter_seconds,
            "typing_simulation": config.typing_simulation,
            "mimic_style": config.mimic_style,
            "humanize": config.humanize,
            "split_long_replies": config.split_long_replies,
            "mark_as_read": config.mark_as_read,
            "reply_to_message": config.reply_to_message,
            "memory_autoupdate": config.memory_autoupdate,
        },
    }


@router.get("")
async def get_settings():
    return snapshot()


@router.patch("/behaviour")
async def update_behaviour(request: BehaviourUpdate):
    config = store.config
    changes = request.model_dump(exclude_none=True)
    if "active_provider" in changes and changes["active_provider"] not in config.providers:
        raise HTTPException(status_code=404, detail="Такого провайдера нет.")
    store.update(**changes)
    hub.publish("settings", snapshot())
    return snapshot()


@router.patch("/generation")
async def update_generation(request: GenerationUpdate):
    generation = store.config.generation
    for field, value in request.model_dump(exclude_none=True).items():
        setattr(generation, field, value)
    store.save()
    hub.publish("settings", snapshot())
    return snapshot()


@router.post("/providers")
async def create_provider(request: ProviderCreate):
    config = store.config
    if request.id in config.providers:
        raise HTTPException(status_code=409, detail="Провайдер с таким id уже есть.")
    config.providers[request.id] = Provider(**request.model_dump(), builtin=False)
    store.save()
    hub.publish("settings", snapshot())
    return provider_public(config.providers[request.id])


@router.patch("/providers/{provider_id}")
async def update_provider(provider_id: str, request: ProviderUpdate):
    provider = store.config.providers.get(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Провайдер не найден.")
    for field, value in request.model_dump(exclude_unset=True).items():
        if value is None:
            continue  # None означает «не менять», в том числе для api_key
        setattr(provider, field, value)
    store.save()
    hub.publish("settings", snapshot())
    return provider_public(provider)


@router.delete("/providers/{provider_id}")
async def delete_provider(provider_id: str):
    config = store.config
    provider = config.providers.get(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Провайдер не найден.")
    if provider.builtin:
        raise HTTPException(status_code=400, detail="Встроенного провайдера удалить нельзя.")
    if config.active_provider == provider_id:
        raise HTTPException(status_code=400, detail="Нельзя удалить активного провайдера.")
    config.providers.pop(provider_id)
    store.save()
    hub.publish("settings", snapshot())
    return {"ok": True}


@router.post("/providers/{provider_id}/test")
async def test_provider(provider_id: str):
    provider = store.config.providers.get(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Провайдер не найден.")
    return await llm_client.probe(provider)
