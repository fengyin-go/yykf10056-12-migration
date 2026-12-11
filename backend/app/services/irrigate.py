"""灌溉安排领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.store import store


class IrrigateService(BaseModuleService):
    MODULE = "irrigate"
    ENTITY = "灌溉安排"
    OPERATION_TERM = "确认灌溉"
    ACTION_HOLD = None
    LIST_FIELDS = ["灌溉日期", "灌溉方式", "水量方", "水源类型", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["灌溉日期", "灌溉方式", "水量方"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认灌溉": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _run_action(self, entry_id, action):
        entry, message = super()._run_action(entry_id, action)
        if entry is not None and self.ACTION_RULES.get(action) == "已确认":
            # 实放账：同一张灌溉单的确认只入账一次，切换期间重复签收不重复计
            if store.record_release(self.MODULE, entry, source="action"):
                message = f"{message}，实放账已入账"
            else:
                message = f"{message}，实放账已有该单记录，不重复入账"
        return entry, message
