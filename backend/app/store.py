"""Durable module records; a write transaction holds its snapshot through validation.

田块登记（field）与灌溉安排（irrigate）两本台账支持从「整段 JSON」迁移到
「逐条保存」的新版存量结构：

- ``modules`` 表保留原整段 JSON（切换前的历史快照，迁移期间仍是办理依据）；
- ``module_records`` 表按 (module, entry_id) 逐条保存迁移后的记录；
- ``migration_state`` 记录每本台账的切换进度，断点可续迁；
- ``migration_todos`` 存放切换窗口内不能立即受理的新登记（待办）；
- ``release_ledger`` 是灌溉实放账，同一张灌溉单只入账一次。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS

#: 本次需要逐条迁移的两本业务台账
MIGRATING_MODULES = ("field", "irrigate")

#: 切换窗口状态：迁移已开始、尚未切换完成
SWITCHOVER_STATES = ("copied", "reconciled", "verified")

#: 已确认（已实放）记录不允许被旧抄写回退成的状态
_GUARDED_STATUS = "已确认"
_NON_FINAL_STATUSES = ("草稿", "待确认")


def _utcnow() -> str:
    return datetime.now().isoformat(timespec="seconds")


def legacy_no_of(record: dict) -> str:
    """台账原号：优先登记编号（灌溉单号），其次田块编号（原田块号）。"""
    for key in ("登记编号", "田块编号"):
        value = str(record.get(key) or "").strip()
        if value:
            return value
    return ""


def status_allows_replace(stored: str, incoming: str) -> bool:
    """单调合并规则：已实放（已确认）的记录不能被草稿/待确认的旧抄写回退。"""
    if stored == incoming:
        return True
    if stored == _GUARDED_STATUS and incoming in _NON_FINAL_STATUSES:
        return False
    return True


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
            # 新版逐条存量：每行一条业务记录
            db.execute(
                "CREATE TABLE IF NOT EXISTS module_records ("
                " module TEXT NOT NULL,"
                " entry_id INTEGER NOT NULL,"
                " legacy_no TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT '',"
                " body TEXT NOT NULL,"
                " updated_at TEXT NOT NULL,"
                " PRIMARY KEY (module, entry_id))"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_module_records_legacy"
                " ON module_records (module, legacy_no)"
            )
            # 迁移切换进度（每本台账一行）
            db.execute(
                "CREATE TABLE IF NOT EXISTS migration_state ("
                " module TEXT PRIMARY KEY,"
                " state TEXT NOT NULL DEFAULT 'pending',"
                " source_count INTEGER NOT NULL DEFAULT 0,"
                " copied_count INTEGER NOT NULL DEFAULT 0,"
                " verified INTEGER NOT NULL DEFAULT 0,"
                " drained_count INTEGER NOT NULL DEFAULT 0,"
                " note TEXT NOT NULL DEFAULT '',"
                " updated_at TEXT NOT NULL)"
            )
            # 切换窗口内转入的新登记待办
            db.execute(
                "CREATE TABLE IF NOT EXISTS migration_todos ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " module TEXT NOT NULL,"
                " kind TEXT NOT NULL,"
                " payload TEXT NOT NULL,"
                " status TEXT NOT NULL DEFAULT '等待中',"
                " note TEXT NOT NULL DEFAULT '',"
                " created_at TEXT NOT NULL,"
                " applied_entry_id INTEGER)"
            )
            # 灌溉实放账：一次确认只入账一次
            db.execute(
                "CREATE TABLE IF NOT EXISTS release_ledger ("
                " module TEXT NOT NULL,"
                " entry_id INTEGER NOT NULL,"
                " legacy_no TEXT NOT NULL DEFAULT '',"
                " body TEXT NOT NULL,"
                " source TEXT NOT NULL,"
                " created_at TEXT NOT NULL,"
                " PRIMARY KEY (module, entry_id))"
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    # ---- 迁移状态 ----

    @staticmethod
    def state_of(db, module) -> str:
        row = db.execute(
            "SELECT state FROM migration_state WHERE module=?", (module,)
        ).fetchone()
        return row[0] if row else "pending"

    def is_switched_tx(self, db, module) -> bool:
        return self.state_of(db, module) == "switched"

    def in_switchover_tx(self, db, module) -> bool:
        return self.state_of(db, module) in SWITCHOVER_STATES

    def is_switched(self, module) -> bool:
        with closing(self.connect()) as db:
            return self.is_switched_tx(db, module)

    def in_switchover(self, module) -> bool:
        with closing(self.connect()) as db:
            return self.in_switchover_tx(db, module)

    def migration_state(self, module) -> dict:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT state, source_count, copied_count, verified, drained_count,"
                " note, updated_at FROM migration_state WHERE module=?",
                (module,),
            ).fetchone()
        if row is None:
            return {
                "module": module, "state": "pending", "source_count": 0,
                "copied_count": 0, "verified": False, "drained_count": 0,
                "note": "", "updated_at": "",
            }
        return {
            "module": module, "state": row[0], "source_count": row[1],
            "copied_count": row[2], "verified": bool(row[3]),
            "drained_count": row[4], "note": row[5], "updated_at": row[6],
        }

    def set_migration_state_tx(self, db, module, state=None, **fields):
        row = db.execute(
            "SELECT state, source_count, copied_count, verified, drained_count, note"
            " FROM migration_state WHERE module=?",
            (module,),
        ).fetchone()
        current = (
            {
                "state": row[0], "source_count": row[1], "copied_count": row[2],
                "verified": row[3], "drained_count": row[4], "note": row[5],
            }
            if row
            else {
                "state": "pending", "source_count": 0, "copied_count": 0,
                "verified": 0, "drained_count": 0, "note": "",
            }
        )
        if state is not None:
            current["state"] = state
        for key, value in fields.items():
            if value is not None and key in current:
                current[key] = value
        db.execute(
            "INSERT OR REPLACE INTO migration_state"
            " (module, state, source_count, copied_count, verified, drained_count, note, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                module, current["state"], current["source_count"],
                current["copied_count"], current["verified"],
                current["drained_count"], current["note"], _utcnow(),
            ),
        )

    def set_migration_state(self, module, state=None, **fields):
        with closing(self.connect()) as db, db:
            self.set_migration_state_tx(db, module, state, **fields)

    # ---- 记录读取 ----

    @staticmethod
    def read_blob(db, module):
        """原整段 JSON 存量（迁移前的办理依据与历史快照）。"""
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    @staticmethod
    def read_records(db, module):
        """新版逐条存量。"""
        return [
            json.loads(body)
            for (body,) in db.execute(
                "SELECT body FROM module_records WHERE module=? ORDER BY entry_id",
                (module,),
            )
        ]

    def read_any(self, db, module):
        if self.is_switched_tx(db, module):
            return self.read_records(db, module)
        return self.read_blob(db, module)

    def write_records(self, db, module, records, *, monotonic, prune):
        """逐条写入新版存量。

        monotonic=True 时按单调规则合并：已实放的记录不被旧抄写回退；
        prune=True 时清理本次清单之外的存量行（仅切换后的整单写回使用）。
        """
        now = _utcnow()
        seen = []
        for record in records:
            entry_id = int(record["id"])
            seen.append(entry_id)
            status = str(record.get("status", ""))
            existing = db.execute(
                "SELECT status FROM module_records WHERE module=? AND entry_id=?",
                (module, entry_id),
            ).fetchone()
            if existing and monotonic and not status_allows_replace(existing[0], status):
                continue
            db.execute(
                "INSERT INTO module_records"
                " (module, entry_id, legacy_no, status, body, updated_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(module, entry_id) DO UPDATE SET"
                " legacy_no=excluded.legacy_no, status=excluded.status,"
                " body=excluded.body, updated_at=excluded.updated_at",
                (
                    module, entry_id, legacy_no_of(record), status,
                    json.dumps(record, ensure_ascii=False), now,
                ),
            )
        if prune:
            placeholders = ",".join("?" for _ in seen) or "''"
            db.execute(
                f"DELETE FROM module_records WHERE module=?"
                f" AND entry_id NOT IN ({placeholders})",
                (module, *seen),
            )

    # ---- 事务 ----

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            switched = self.is_switched_tx(db, module)
            dual_write = self.in_switchover_tx(db, module)
            records = (
                self.read_records(db, module) if switched else self.read_blob(db, module)
            )
            token = self.active.set((db, module, records))
            try:
                yield
                if switched:
                    # 切换完成：只写新版逐条存量
                    self.write_records(db, module, records, monotonic=False, prune=True)
                else:
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(records, ensure_ascii=False), module),
                    )
                    if dual_write:
                        # 切换窗口：原台账照常落账，同时逐条双写留痕，单调不回退
                        self.write_records(db, module, records, monotonic=True, prune=False)
            finally:
                self.active.reset(token)

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read_any(db, module)
        with closing(self.connect()) as db:
            return self.read_any(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def migrated_count(self, module) -> int:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM module_records WHERE module=?", (module,)
            ).fetchone()
        return int(row[0])

    # ---- 灌溉实放账 ----

    def record_release(self, module, entry, *, source) -> bool:
        """实放账入账：同一 (module, entry_id) 只入账一次，返回是否本次新入账。"""
        active = self.active.get()
        if active:
            return self.record_release_tx(active[0], module, entry, source=source)
        with closing(self.connect()) as db, db:
            return self.record_release_tx(db, module, entry, source=source)

    @staticmethod
    def record_release_tx(db, module, entry, *, source) -> bool:
        cursor = db.execute(
            "INSERT OR IGNORE INTO release_ledger"
            " (module, entry_id, legacy_no, body, source, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (
                module, int(entry["id"]), legacy_no_of(entry),
                json.dumps(entry, ensure_ascii=False), source, _utcnow(),
            ),
        )
        return cursor.rowcount > 0

    def release_ledger(self, module=None, legacy_no=None):
        sql = (
            "SELECT module, entry_id, legacy_no, body, source, created_at"
            " FROM release_ledger"
        )
        clauses, params = [], []
        if module:
            clauses.append("module=?")
            params.append(module)
        if legacy_no:
            clauses.append("legacy_no=?")
            params.append(legacy_no)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY module, entry_id"
        with closing(self.connect()) as db:
            return [
                {
                    "module": m, "entry_id": e, "legacy_no": no,
                    "body": json.loads(body), "source": src, "created_at": at,
                }
                for m, e, no, body, src, at in db.execute(sql, params)
            ]

    # ---- 切换窗口待办 ----

    def queue_todo(self, module, kind, payload) -> int:
        with closing(self.connect()) as db, db:
            cursor = db.execute(
                "INSERT INTO migration_todos (module, kind, payload, status, created_at)"
                " VALUES (?,?,?,?,?)",
                (module, kind, json.dumps(payload, ensure_ascii=False), "等待中", _utcnow()),
            )
            return int(cursor.lastrowid)

    def todos(self, module=None, status=None):
        sql = (
            "SELECT id, module, kind, payload, status, note, created_at, applied_entry_id"
            " FROM migration_todos"
        )
        clauses, params = [], []
        if module:
            clauses.append("module=?")
            params.append(module)
        if status:
            clauses.append("status=?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        with closing(self.connect()) as db:
            return [
                {
                    "id": i, "module": m, "kind": k, "payload": json.loads(p),
                    "status": s, "note": n, "created_at": c, "applied_entry_id": a,
                }
                for i, m, k, p, s, n, c, a in db.execute(sql, params)
            ]

    def mark_todo(self, todo_id, status, *, note="", applied_entry_id=None):
        with closing(self.connect()) as db, db:
            db.execute(
                "UPDATE migration_todos SET status=?, note=?, applied_entry_id=? WHERE id=?",
                (status, note, applied_entry_id, todo_id),
            )

    # ---- 概览 ----

    def overview(self):
        modules = []
        for key in self.module_names():
            rows = self.rows(key)
            modules.append(
                dict(
                    name=key,
                    created=len(rows),
                    pending=sum(bool(r.get("pending")) for r in rows),
                    abnormal=sum(bool(r.get("abnormal")) for r in rows),
                )
            )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
