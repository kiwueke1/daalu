"""Celery tasks for the security module: periodic posture scans."""

from __future__ import annotations

import asyncio

from sqlalchemy import select

from daalu_automation.database import AsyncSessionLocal, engine
from daalu_automation.models import Tenant
from daalu_automation.workers.celery_app import celery_app


async def _scan_all() -> int:
    from daalu_automation.modules.security.scanner import scan_tenant

    async with AsyncSessionLocal() as db:
        tids = [r[0] for r in (await db.execute(
            select(Tenant.id).where(Tenant.is_deleted.is_(False))
        )).all()]
    n = 0
    for tid in tids:
        n += len(await scan_tenant(tid))
    return n


@celery_app.task(name="security.scan_all")
def scan_all_task() -> int:
    # Same engine-leak guard as the infra tasks: asyncio.run() makes a fresh
    # loop per tick, so dispose the pool bound to it before returning.
    async def _wrapped() -> int:
        try:
            return await _scan_all()
        finally:
            await engine.dispose()
    return asyncio.run(_wrapped())
