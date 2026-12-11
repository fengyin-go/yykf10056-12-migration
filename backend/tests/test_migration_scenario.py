"""迁移切换场景验收：田块/灌溉两本台账从整段 JSON 迁到逐条保存的新版存量。

覆盖任务要求的完整剧本：
- 同一轮迁移碰到两次办理：抄到 Q-2 的灌溉单 31 草稿后，现场确认了 31；
  切换时又来办另一笔灌溉（转入待办）。
- 切换中断并恢复：已落地的确认按原号可取回；续迁后 31 不因先抄到草稿而回退。
- 恢复后在田块登记查 31（关联灌溉入口），在灌溉安排用原号再办一遍（幂等），
  再确认另外新开的灌溉；一次确认只计一次实放账。
- Q-2 与 Q-20 都有存量记录，迁移后从原田块号只查出它自己的灌溉。

运行：backend/.venv/bin/python backend/tests/test_migration_scenario.py
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
import sys
import tempfile

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_DIR)

_TMPDIR = tempfile.mkdtemp(prefix="workbench-migration-")
os.environ["WORKBENCH_DB"] = os.path.join(_TMPDIR, "workbench.sqlite3")

from app.migration import checklist, lookup, run_migration  # noqa: E402
from app.services import SERVICES  # noqa: E402
from app.store import store  # noqa: E402

field_svc = SERVICES["field"]
irrigate_svc = SERVICES["irrigate"]

CHECKS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"FAIL: {name} {detail}")
    CHECKS.append(name)
    print(f"  ok - {name}")


def migrated_row(module: str, entry_id: int):
    with closing(store.connect()) as db:
        for row in store.read_records(db, module):
            if int(row["id"]) == entry_id:
                return row
    return None


def main() -> None:
    print("== 1. 存量准备：Q-2 / Q-20 两块田，灌溉单 31 属于 Q-2 ==")
    q2 = field_svc.create_entry(
        {"田块编号": "Q-2", "面积亩": "12", "土壤类型": "壤土", "登记编号": "Q-2", "备注说明": "西坡田"}
    )
    check("田块 Q-2 登记成功", q2["ok"] and q2["entry"] is not None)
    q2_id = q2["entry"]["id"]
    q20 = field_svc.create_entry(
        {"田块编号": "Q-20", "面积亩": "20", "土壤类型": "沙土", "登记编号": "Q-20", "备注说明": "东坡田"}
    )
    q20_id = q20["entry"]["id"]

    # 种子数据已有 3 条灌溉，补到 30 条后，Q-2 的灌溉单恰好是 31
    for i in range(4, 31):
        result = irrigate_svc.create_entry(
            {"灌溉日期": "2026-09-10", "灌溉方式": "滴灌", "水量方": "10", "登记编号": f"IRRI-D{i:02d}"}
        )
        assert result["ok"], result
    r31 = irrigate_svc.create_entry(
        {"灌溉日期": "2026-09-11", "灌溉方式": "漫灌", "水量方": "20",
         "登记编号": "Q-2", "备注说明": "Q-2 春灌第一水"}
    )
    check("Q-2 的灌溉单恰好是 31", r31["entry"]["id"] == 31, str(r31["entry"]))
    r32 = irrigate_svc.create_entry(
        {"灌溉日期": "2026-09-11", "灌溉方式": "漫灌", "水量方": "25",
         "登记编号": "Q-20", "备注说明": "Q-20 春灌第一水"}
    )
    check("Q-20 的灌溉单是 32", r32["entry"]["id"] == 32)

    print("== 2. 迁移第一步 copy：抄到灌溉单 31 的草稿 ==")
    report = run_migration(phase="copy")
    check("copy 完成", report["ok"])
    check("灌溉台账进入 copied 状态", store.migration_state("irrigate")["state"] == "copied")
    check("逐条存量已抄 32 条", store.migrated_count("irrigate") == 32)
    check("最先抄到的 31 是草稿", migrated_row("irrigate", 31)["status"] == "草稿")

    print("== 3. 切换窗口内：现场确认了 31（双写留痕，只计一次实放账） ==")
    entry, message = irrigate_svc.run_action(31, "确认灌溉")
    check("31 确认成功", entry is not None and entry["status"] == "已确认", message)
    check("新版存量同步为已确认", migrated_row("irrigate", 31)["status"] == "已确认")
    ledger = store.release_ledger("irrigate")
    check("实放账只有 31 一笔", [row["entry_id"] for row in ledger] == [31], str(ledger))

    print("== 4. 切换时又来办另一笔灌溉：转入待办并告知去向 ==")
    queued = irrigate_svc.create_entry(
        {"灌溉日期": "2026-09-12", "灌溉方式": "喷灌", "水量方": "15",
         "登记编号": "Q-2", "备注说明": "Q-2 春灌第二水"}
    )
    check("新灌溉转入待办", queued["ok"] and queued["queued"] and queued["waiting"])
    todo_id = queued["todo_id"]
    check("告知经办待办去向", f"待办 #{todo_id}" in queued["message"], queued["message"])
    check("待办处于等待中", any(t["id"] == todo_id for t in store.todos("irrigate", status="等待中")))
    check("待办未进入灌溉列表", all(row["id"] != 33 for row in irrigate_svc.list_entries()[0]))

    print("== 5. 切换中断：已落地的确认按原号可取回 ==")
    raw = sqlite3.connect(os.environ["WORKBENCH_DB"])
    body = raw.execute(
        "SELECT body FROM module_records WHERE module='irrigate' AND entry_id=31"
    ).fetchone()[0]
    raw.close()
    check("中断后 31 的确认已落库", json.loads(body)["status"] == "已确认")
    found = lookup("irrigate", "31")
    check("按原号 31 取回确认", found["ok"] and found["matches"][0]["status"] == "已确认")

    print("== 6. 恢复续迁：reconcile → 核对联拦截脏数据 → verify → switch ==")
    bad = run_migration("irrigate", "switch")
    check("未核对前不能直接切换", not bad["ok"])
    run_migration(phase="reconcile")
    check("调和后 31 仍是已确认", migrated_row("irrigate", 31)["status"] == "已确认")

    # 人为制造“最先抄到的是草稿”式的脏数据，核对联必须拦住
    with closing(store.connect()) as db, db:
        dirty = migrated_row("irrigate", 31)
        dirty["status"] = "草稿"
        db.execute(
            "UPDATE module_records SET status='草稿', body=?"
            " WHERE module='irrigate' AND entry_id=31",
            (json.dumps(dirty, ensure_ascii=False),),
        )
    blocked = run_migration("irrigate", "verify")
    check("核对联拦住实放回退", not blocked["ok"] and blocked["report"]["irrigate"]["problems"])
    run_migration("irrigate", "reconcile")
    check("重新调和后 31 恢复已确认", migrated_row("irrigate", 31)["status"] == "已确认")
    passed_verify = run_migration("irrigate", "verify")
    check("核对通过", passed_verify["ok"])

    resumed = run_migration()
    check("续迁完成", resumed["ok"])
    cl = checklist()
    states = {ledger["module"]: ledger["state"] for ledger in cl["ledgers"]}
    check("两本台账都已切换", states == {"field": "switched", "irrigate": "switched"}, str(states))
    check("核对联说明可继续办理", "继续办理" in cl["message"])
    check("切换后读写走逐条存量", store.is_switched("irrigate") and store.is_switched("field"))

    print("== 7. 切换完成：待办按序补办，原号可回查 ==")
    todo = next(t for t in store.todos("irrigate") if t["id"] == todo_id)
    check("切换时那笔灌溉已补办", todo["status"] == "已办理" and todo["applied_entry_id"] == 33, str(todo))
    r33 = irrigate_svc.get_entry(33)
    check("补办的灌溉是草稿待开闸", r33 is not None and r33["status"] == "草稿")
    check("补办记录保留原单号和备注", r33["登记编号"] == "Q-2" and r33["备注说明"] == "Q-2 春灌第二水")

    print("== 8. 田块登记查 31：关联灌溉入口只出 Q-2 自己的灌溉 ==")
    water = field_svc.match_water_sources(q2_id)
    q2_irr_ids = sorted(row["id"] for row in water["irrigations"])
    check("Q-2 关联出 31 和 33", q2_irr_ids == [31, 33], str(q2_irr_ids))
    check("Q-2 的 31 是已确认", water["irrigations"][0]["status"] == "已确认")
    water20 = field_svc.match_water_sources(q20_id)
    check("Q-20 只查出自己的 32", [row["id"] for row in water20["irrigations"]] == [32])

    print("== 9. 在灌溉安排用原号再办一遍：幂等，实放账不重复 ==")
    entry, message = irrigate_svc.run_action(31, "确认灌溉")
    check("重复签收仍返回成功", entry is not None and entry["status"] == "已确认")
    check("提示不重复入账", "不重复入账" in message, message)
    ledger = store.release_ledger("irrigate")
    check("实放账没有重复计 31", sum(1 for row in ledger if row["entry_id"] == 31) == 1)

    print("== 10. 再确认另外新开的灌溉 ==")
    entry, message = irrigate_svc.run_action(33, "确认灌溉")
    check("新开的 33 确认成功", entry is not None and entry["status"] == "已确认")
    ledger_ids = sorted(row["entry_id"] for row in store.release_ledger("irrigate"))
    check("实放账含种子确认、31、33", ledger_ids == [3, 31, 33], str(ledger_ids))

    print("== 11. 原页面按原田块号/灌溉单号/备注回查 ==")
    items, _ = irrigate_svc.list_entries(filters={"登记编号": "Q-2"})
    ids = {row["id"] for row in items}
    check("按灌溉单号 Q-2 检索能查到 31 和 33", {31, 33}.issubset(ids), str(ids))
    items, _ = irrigate_svc.list_entries(filters={"备注说明": "Q-2 春灌第一水"})
    check("按备注过滤", [row["id"] for row in items] == [31])
    items, _ = field_svc.list_entries(filters={"田块编号": "Q-2"})
    check("按原田块号检索能查到 Q-2", any(row["田块编号"] == "Q-2" for row in items))
    check("按 id 取回 31", irrigate_svc.get_entry(31)["status"] == "已确认")
    check("lookup 按原田块号取田块", lookup("field", "Q-2")["matches"][0]["id"] == q2_id)

    print("== 12. 迁移幂等：重复执行不改变存量 ==")
    again = run_migration()
    check("重复迁移无副作用", again["ok"])
    check("31 仍是已确认", irrigate_svc.get_entry(31)["status"] == "已确认")
    check("实放账仍是 3 笔", len(store.release_ledger("irrigate")) == 3)
    direct = irrigate_svc.create_entry(
        {"灌溉日期": "2026-09-13", "灌溉方式": "滴灌", "水量方": "8", "登记编号": "Q-20"}
    )
    check("切换后新登记直接受理", direct["ok"] and not direct.get("queued"))

    print(f"\n全部 {len(CHECKS)} 项检查通过。数据库：{os.environ['WORKBENCH_DB']}")


if __name__ == "__main__":
    main()
