"""田块/灌溉两本台账的逐条迁移与迁移切换核对联。

迁移分四步，每步单独落库，中断后可按原状态续迁：

1. ``copy``      把 modules 表里的整段 JSON 逐条抄入 module_records；
2. ``reconcile`` 切换窗口内原台账仍在办理，复读原台账单调合并
                 （已实放的记录不会被最先抄到的草稿回退），并回补实放账；
3. ``verify``    新旧台账逐条核对：数量、原号、已确认状态一致才放行；
4. ``switch``    核对通过后切换读写，窗口内排队的待办按序补办，
                 台账自此按新版逐条结构开放继续办理。
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime

from app.store import (
    MIGRATING_MODULES,
    SWITCHOVER_STATES,
    legacy_no_of,
    store,
)

LEDGER_LABELS = {
    "field": "田块登记台账",
    "irrigate": "灌溉安排台账",
}

PHASES = ("copy", "reconcile", "verify", "switch")
STATE_RANK = {"pending": 0, "copied": 1, "reconciled": 2, "verified": 3, "switched": 4}
PHASE_REQUIRES = {"copy": 0, "reconcile": 1, "verify": 2, "switch": 3}
PHASE_RESULT_STATE = {"copy": "copied", "reconcile": "reconciled", "verify": "verified", "switch": "switched"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---- 迁移四步（每步在独立事务里执行，落库即断点） ----

def _advance_state(db, module: str, target: str, **fields) -> None:
    """状态只前进不后退：续迁/重跑幂等，不会把已核对的台账退回未核对。"""
    if STATE_RANK[store.state_of(db, module)] < STATE_RANK[target]:
        store.set_migration_state_tx(db, module, target, **fields)
    else:
        store.set_migration_state_tx(db, module, None, **fields)


def _phase_copy(db, module: str) -> dict:
    rows = store.read_blob(db, module)
    store.write_records(db, module, rows, monotonic=True, prune=False)
    _advance_state(
        db, module, "copied",
        source_count=len(rows), copied_count=len(rows),
        note="存量已逐条抄写到新版结构",
    )
    return {"copied": len(rows)}


def _phase_reconcile(db, module: str) -> dict:
    rows = store.read_blob(db, module)
    # 复读原台账单调合并：窗口内已落地的确认不会被先抄到的草稿覆盖
    store.write_records(db, module, rows, monotonic=True, prune=False)
    released = 0
    if module == "irrigate":
        # 实放账回补：迁移前已确认的灌溉同样只入账一次
        for record in store.read_records(db, module):
            if record.get("status") == "已确认":
                if store.record_release_tx(db, module, record, source="migration"):
                    released += 1
    _advance_state(
        db, module, "reconciled",
        copied_count=len(store.read_records(db, module)),
        note="已复读原台账单调合并，已实放记录保持不回退",
    )
    return {"reconciled": len(rows), "release_backfill": released}


def _phase_verify(db, module: str) -> dict:
    blob = store.read_blob(db, module)
    records = store.read_records(db, module)
    by_id = {int(row["id"]): row for row in records}
    problems: list[str] = []
    blob_ids = {int(row["id"]) for row in blob}
    record_ids = set(by_id)
    for missing in sorted(blob_ids - record_ids):
        problems.append(f"新版存量缺少记录 {missing}")
    for extra in sorted(record_ids - blob_ids):
        problems.append(f"新版存量多出记录 {extra}")
    for row in blob:
        stored = by_id.get(int(row["id"]))
        if stored is None:
            continue
        if legacy_no_of(stored) != legacy_no_of(row):
            problems.append(
                f"记录 {row['id']} 原号不一致：{legacy_no_of(row)} → {legacy_no_of(stored)}"
            )
        if row.get("status") == "已确认" and stored.get("status") in ("草稿", "待确认"):
            problems.append(
                f"记录 {row['id']} 已实放却被回退为 {stored.get('status')}"
            )
    if problems:
        note = "；".join(problems)
        # 核对未通过：退回待调和状态，修好原台账后重新 reconcile/verify
        store.set_migration_state_tx(
            db, module, "reconciled", verified=0, note=f"核对未通过：{note}"
        )
        return {"verified": 0, "problems": problems}
    _advance_state(
        db, module, "verified", verified=1, note="新旧台账逐条核对一致，可以切换"
    )
    return {"verified": len(records), "problems": []}


def _phase_switch(db, module: str) -> dict:
    _advance_state(
        db, module, "switched", note="核对通过，已切换到新版逐条存量，开放继续办理"
    )
    return {"switched": True}


_PHASE_FUNCS = {
    "copy": _phase_copy,
    "reconcile": _phase_reconcile,
    "verify": _phase_verify,
    "switch": _phase_switch,
}


# ---- 待办补办 ----

def drain_todos(module: str) -> dict:
    """切换完成后，把窗口内排队的待办按序补办进新版存量。"""
    from app.services import SERVICES  # 延迟导入，避免循环依赖

    service = SERVICES.get(module)
    applied: list[dict] = []
    failed: list[dict] = []
    if service is not None:
        for todo in store.todos(module, status="等待中"):
            result = service.create_entry(todo["payload"])
            if result.get("ok") and result.get("entry"):
                store.mark_todo(
                    todo["id"], "已办理",
                    note="切换完成后按序补办",
                    applied_entry_id=result["entry"]["id"],
                )
                applied.append({"todo_id": todo["id"], "entry_id": result["entry"]["id"]})
            else:
                store.mark_todo(todo["id"], "办理失败", note=result.get("message", "补办失败"))
                failed.append({"todo_id": todo["id"], "message": result.get("message", "")})
    drained = len(store.todos(module, status="已办理"))
    store.set_migration_state(module, None, drained_count=drained)
    return {"applied": applied, "failed": failed, "drained_count": drained}


# ---- 迁移驱动 ----

def run_migration(module: str | None = None, phase: str = "all") -> dict:
    """执行（或续迁）迁移。重复执行幂等，中断后按断点继续。"""
    if phase != "all" and phase not in PHASES:
        raise ValueError(f"未知迁移步骤：{phase}，可选 {', '.join(PHASES)} 或 all")
    modules = list(MIGRATING_MODULES) if module is None else [module]
    for name in modules:
        if name not in MIGRATING_MODULES:
            raise ValueError(
                f"模块 {name} 不在本次迁移范围（{', '.join(MIGRATING_MODULES)}）"
            )
    report = {name: _run_module(name, phase) for name in modules}
    return {
        "ok": all(item.get("ok", True) for item in report.values()),
        "report": report,
        "checklist": checklist(),
    }


def _run_module(module: str, phase: str) -> dict:
    state = store.migration_state(module)["state"]
    if state == "switched":
        return {"ok": True, "state": state, "steps": [], "note": "已完成切换，重复执行不会改变存量"}
    rank = STATE_RANK[state]
    phases = list(PHASES) if phase == "all" else [phase]
    steps: list[dict] = []
    for name in phases:
        need = PHASE_REQUIRES[name]
        if rank > need and phase == "all":
            steps.append({"phase": name, "skipped": "此前已完成"})
            continue
        if rank < need:
            return {
                "ok": False,
                "state": state,
                "steps": steps,
                "error": f"当前状态为 {state}，请先按顺序完成 {name} 之前的步骤",
            }
        # 显式点名重跑已完成步骤时是幂等重放（单调合并，状态不倒退）
        with closing(store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            outcome = _PHASE_FUNCS[name](db, module)
        steps.append({"phase": name, **outcome})
        if name == "verify" and outcome.get("problems"):
            return {
                "ok": False,
                "state": store.migration_state(module)["state"],
                "steps": steps,
                "problems": outcome["problems"],
            }
        if name == "switch":
            steps.append({"phase": "drain", **drain_todos(module)})
        rank = max(rank, STATE_RANK[PHASE_RESULT_STATE[name]])
    return {"ok": True, "state": store.migration_state(module)["state"], "steps": steps}


# ---- 迁移切换核对联 ----

def _usage_note(module: str, state: str, waiting: int) -> str:
    label = LEDGER_LABELS[module]
    if state == "pending":
        return (
            f"{label}尚未开始迁移：仍按原整段结构保存，可正常继续办理；"
            "迁移切换期间新登记会先转入待办。"
        )
    if state in SWITCHOVER_STATES:
        return (
            f"{label}迁移切换中：存量已逐条抄写，已有记录可继续办理"
            "（确认双写留痕、已实放不回退）；"
            f"新登记暂转入待办（当前等待中 {waiting} 份），切换完成后按序补办。"
        )
    return (
        f"{label}迁移完成：新旧台账逐条核对一致，自切换完成起按新版逐条结构"
        "开放继续办理；原田块号、灌溉单号和备注均可按原页面回查，"
        "实放账以入账记录为准，一次确认只计一次。"
    )


def checklist() -> dict:
    """迁移切换核对联：说明两本台账各处于哪一步、何时可以继续用。"""
    ledgers = []
    for module in MIGRATING_MODULES:
        state = store.migration_state(module)
        waiting = store.todos(module, status="等待中")
        failed = store.todos(module, status="办理失败")
        ledgers.append(
            {
                "module": module,
                "ledger": LEDGER_LABELS[module],
                "state": state["state"],
                "storage": "records" if state["state"] == "switched" else "blob",
                "open_for_business": True,
                "accepts_new_immediately": state["state"] not in SWITCHOVER_STATES,
                "source_count": state["source_count"],
                "migrated_count": store.migrated_count(module),
                "verified": state["verified"],
                "waiting_todos": [
                    {"id": t["id"], "kind": t["kind"], "created_at": t["created_at"]}
                    for t in waiting
                ],
                "failed_todos": [
                    {"id": t["id"], "kind": t["kind"], "note": t["note"]} for t in failed
                ],
                "drained_count": state["drained_count"],
                "release_count": (
                    len(store.release_ledger(module)) if module == "irrigate" else None
                ),
                "usage_note": _usage_note(module, state["state"], len(waiting)),
                "note": state["note"],
                "updated_at": state["updated_at"],
            }
        )
    states = {item["module"]: item["state"] for item in ledgers}
    if all(state == "switched" for state in states.values()):
        message = "两本台账均已完成逐条迁移并核对一致，均可继续办理。"
    elif any(state in SWITCHOVER_STATES for state in states.values()):
        message = "迁移切换进行中：已有记录可继续办理，新登记先转入待办，切换完成后按序补办。"
    else:
        message = "两本台账尚未开始迁移，仍按原结构正常办理。"
    return {
        "title": "迁移切换核对联",
        "generated_at": _now(),
        "ledgers": ledgers,
        "message": message,
    }


def lookup(module: str, no: str) -> dict:
    """按原号取回：entry id、登记编号（灌溉单号）或田块编号（原田块号）精确查找。"""
    from app.services import SERVICES  # 延迟导入，避免循环依赖

    if module not in SERVICES:
        raise ValueError(f"未知业务模块：{module}")
    no = str(no).strip()
    matches: list[dict] = []
    seen: set[int] = set()
    if no.isdigit():
        entry = store.find(module, int(no))
        if entry is not None:
            matches.append(entry)
            seen.add(int(entry["id"]))
    folded = no.casefold()
    for row in store.rows(module):
        legacy = (
            str(row.get("登记编号", "")).casefold(),
            str(row.get("田块编号", "")).casefold(),
        )
        if folded and folded in legacy and int(row["id"]) not in seen:
            matches.append(row)
            seen.add(int(row["id"]))
    return {
        "ok": bool(matches),
        "module": module,
        "no": no,
        "storage": "records" if store.is_switched(module) else "blob",
        "matches": matches,
    }
