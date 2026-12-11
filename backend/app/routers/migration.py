"""迁移切换接口：逐条迁移执行、迁移切换核对联、待办与实放账核对、按原号取回。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app import migration
from app.store import MIGRATING_MODULES, store

router = APIRouter(prefix="/api/migration", tags=["迁移切换"])


class MigrationRunPayload(BaseModel):
    module: str | None = None
    phase: str = "all"


def require_migrating_module(module: str) -> None:
    if module not in MIGRATING_MODULES:
        raise HTTPException(
            status_code=404,
            detail=f"模块 {module} 不在本次迁移范围（{', '.join(MIGRATING_MODULES)}）",
        )


@router.get("/checklist")
def migration_checklist() -> dict:
    """迁移切换核对联：两本台账各处于哪一步、何时可以继续用。"""
    return migration.checklist()


@router.post("/run")
def run_migration(payload: MigrationRunPayload) -> dict:
    """执行（或续迁）迁移；phase 可取 copy/reconcile/verify/switch/all。"""
    try:
        return migration.run_migration(payload.module, payload.phase)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{module}/drain")
def drain_todos(module: str) -> dict:
    """切换完成后补办等待中的待办（核对联开放继续办理）。"""
    require_migrating_module(module)
    if not store.is_switched(module):
        raise HTTPException(status_code=409, detail=f"{module} 尚未完成切换，待办暂不能补办")
    return migration.drain_todos(module)


@router.get("/todos")
def list_todos(module: str | None = Query(default=None)) -> dict:
    """切换窗口内转入的待办清单（含已补办/失败记录）。"""
    return {"items": store.todos(module)}


@router.get("/release-ledger")
def release_ledger(
    module: str | None = Query(default=None),
    no: str | None = Query(default=None),
) -> dict:
    """灌溉实放账：核对实际确认，一次确认只入账一次。"""
    return {"items": store.release_ledger(module, no)}


@router.get("/lookup/{module}/{no}")
def lookup_by_legacy_no(module: str, no: str) -> dict:
    """按原号取回：entry id、灌溉单号或原田块号精确查找当前存量。"""
    try:
        return migration.lookup(module, no)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
