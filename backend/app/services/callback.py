"""回执确认领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

回执记录的「撤回记录」动作除更新本模块状态外，还会把撤回事件登记到
回执异议流程的同一确认轮次，使撤回、补证、结清可按同一轮次查回。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class CallbackService(BaseModuleService):
    MODULE = "callback"
    ENTITY = "回执记录"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["任务编号", "回执端", "回执时间", "回执结果", "详情摘要", "接收时间", "确认状态"]
    REQUIRED_FIELDS = ["任务编号", "回执端", "回执时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交回执记录": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str, payload: Any = None) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action, payload)
        if entry is not None and action.strip() == "撤回记录":
            try:
                from app.receipt_objection import note_callback_action

                note_callback_action(entry, action.strip())
            except Exception:  # pragma: no cover - 轮次事件登记为旁路能力
                import logging

                logging.getLogger("receipt_objection").exception("登记回执撤回轮次事件失败")
        return entry, message
