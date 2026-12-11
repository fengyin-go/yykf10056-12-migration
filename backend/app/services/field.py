"""田块登记领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class FieldService(BaseModuleService):
    MODULE = "field"
    ENTITY = "田块"
    OPERATION_TERM = "登记田块"
    ACTION_HOLD = None
    LIST_FIELDS = ["田块编号", "面积亩", "土壤类型", "承包农户", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["田块编号", "面积亩", "土壤类型"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记田块": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def match_soil_data(self, field_id: int) -> dict:
        """地块登记 → 土壤检测匹配：根据土壤类型查找对应测土数据。"""
        from app.store import store
        field = store.find(self.MODULE, field_id)
        if not field:
            return {"ok": False, "error": f"田块 {field_id} 不存在"}
        soil_type = field.get("土壤类型", "")
        soils = store.rows("soil")
        matched = [s for s in soils if soil_type.casefold() in (s.get("登记编号", "").casefold())]
        return {
            "ok": True,
            "field_code": field.get("田块编号"),
            "soil_type": soil_type,
            "area": field.get("面积亩"),
            "matched_soil_count": len(matched),
            "soil_records": matched[:5],
        }

    def match_water_sources(self, field_id: int) -> dict:
        """地块 → 灌溉水源匹配：按原田块号精确匹配同一次交接迁移过来的灌溉结果。

        Q-2 与 Q-20 这类相邻田块号必须各查各的，不能用包含匹配互相串单。
        """
        from app.store import store
        field = store.find(self.MODULE, field_id)
        if not field:
            return {"ok": False, "error": f"田块 {field_id} 不存在"}
        field_code = str(field.get("田块编号", "") or "").strip()
        irrigates = store.rows("irrigate")
        related = [
            i for i in irrigates
            if field_code
            and field_code.casefold() in (
                str(i.get("登记编号", "")).casefold(),
                str(i.get("田块编号", "")).casefold(),
            )
        ]
        return {
            "ok": True,
            "field_code": field_code,
            "irrigation_count": len(related),
            "irrigations": related[:5],
        }
