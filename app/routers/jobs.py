# -*- coding: utf-8 -*-
"""Вкладка «Подработки»: список объявлений, разбор, карта."""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..config import store
from ..hub import hub
from ..jobs.geocode import geocoder
from ..jobs.service import jobs

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


class JobsSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    sources: Optional[List[str]] = None
    limit: Optional[int] = Field(default=None, ge=1, le=200)
    use_llm: Optional[bool] = None
    geocode: Optional[bool] = None
    auto_collect: Optional[bool] = None
    keep: Optional[int] = Field(default=None, ge=50, le=5000)


class RefreshRequest(BaseModel):
    # Сколько последних сообщений разобрать; None — как в настройках.
    limit: Optional[int] = Field(default=None, ge=1, le=200)
    force: bool = False


@router.get("")
async def list_jobs(
    query: Optional[str] = Query(default=None),
    min_pay: Optional[int] = Query(default=None, ge=0),
    today: bool = Query(default=False, description="Только сегодняшние объявления"),
    only_geo: bool = Query(default=False, description="Только те, что легли на карту"),
    no_geo: bool = Query(default=False, description="Только те, что на карту не легли"),
    with_contact: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=1000),
):
    items = jobs.store.query(
        text=query,
        min_pay=min_pay,
        today_only=today,
        only_geo=only_geo,
        no_geo=no_geo,
        with_contact=with_contact,
        limit=limit,
    )
    return {"jobs": items, "count": len(items), "status": jobs.status()}


@router.get("/status")
async def jobs_status():
    return jobs.status()


@router.post("/refresh")
async def refresh(request: RefreshRequest):
    """Разобрать последние N сообщений из чатов-источников."""
    if request.limit:
        store.config.jobs.limit = request.limit
        store.save()
    return await jobs.refresh(limit=request.limit, force=request.force)


@router.delete("")
async def clear_jobs():
    """Очистить ленту. Сами сообщения в Telegram не трогаются —
    при следующем «Обновить» объявления разберутся заново."""
    removed = len(jobs.store.all())
    jobs.store.clear()
    hub.publish("jobs.cleared", {"removed": removed})
    hub.publish("jobs.status", jobs.status())
    return {"ok": True, "removed": removed}


@router.post("/geocode-missing")
async def geocode_missing(limit: int = Query(default=60, ge=1, le=500)):
    """Повторить геокодирование объявлений, оставшихся без метки."""
    return await jobs.geocode_missing(limit=limit)


@router.post("/sources/resolve")
async def resolve_sources():
    return {"sources": await jobs.resolve_sources(), "error": jobs.last_error}


@router.patch("/settings")
async def update_settings(request: JobsSettingsUpdate):
    cfg = store.config.jobs
    changes = request.model_dump(exclude_none=True)
    for field, value in changes.items():
        setattr(cfg, field, value)
    store.save()

    jobs.store.keep = cfg.keep
    geocoder.enabled = cfg.geocode
    if "sources" in changes:
        await jobs.resolve_sources()
    if changes.get("enabled"):
        await jobs.start()
    if changes.get("auto_collect"):
        # Включили слежение — сразу подбираем то, что вышло, пока оно было выключено.
        try:
            await jobs.refresh()
        except Exception as exc:
            jobs.last_error = str(exc)

    hub.publish("jobs.status", jobs.status())
    return jobs.status()


@router.post("/{job_id}/reparse")
async def reparse(job_id: str):
    """Перечитать объявление заново (например, после смены модели)."""
    updated = await jobs.reparse(job_id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Объявление не найдено.")
    return updated


@router.delete("/{job_id}")
async def hide_job(job_id: str):
    if not jobs.store.remove(job_id):
        raise HTTPException(status_code=404, detail="Объявление не найдено.")
    hub.publish("job.removed", {"id": job_id})
    return {"ok": True}
