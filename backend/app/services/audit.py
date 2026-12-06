"""操作审计领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

审计日志在「提交确认」时若携带回执更正决定引用（结构化字段或 remark 中的
异议号/决定号），会调用回执异议流程，用更正决定结清异议或转入补证，
并把处置结果与下一次可继续办理人写回审计日志。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class AuditService(BaseModuleService):
    MODULE = "audit"
    ENTITY = "审计日志"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["操作时间", "操作端", "操作类型", "操作对象", "操作详情", "操作人", "结果"]
    REQUIRED_FIELDS = ["操作时间", "操作端", "操作类型"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交审计日志": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str, payload: Any = None) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None or payload is None:
            return entry, message

        # 延迟导入避免服务注册表初始化时的循环依赖。
        from app.receipt_objection import apply_audit_from_payload

        applied = apply_audit_from_payload(payload, entry)
        if not applied:
            return entry, message

        bundle_message = applied.get("message", "回执更正决定已应用")
        next_handler = applied.get("next_handler") or (
            applied.get("decision") or {}
        ).get("next_handler")
        disposition = applied.get("disposition") or (applied.get("decision") or {}).get("disposition")
        decision_no = (applied.get("decision") or {}).get("decision_no", "")
        objection_no = (applied.get("objection") or {}).get("objection_no", "")

        # 把“使用回执更正决定”的结果与下一办理人写回这条审计日志。
        try:
            with store.edit(self.MODULE):
                row = store.find(self.MODULE, entry_id)
                if row is not None:
                    result_text = f"{disposition or '回执更正'}（决定 {decision_no}）"
                    if next_handler:
                        result_text += f"；下一次可由 {next_handler} 继续办理"
                    row["结果"] = result_text
                    detail = str(row.get("操作详情") or "")
                    suffix = f"｜回执更正：异议 {objection_no}，{disposition}"
                    if "回执更正：" not in detail:
                        row["操作详情"] = (detail + suffix).strip("｜")
                    row["objection_no"] = objection_no
                    row["decision_no"] = decision_no
                    row["next_handler"] = next_handler
                    entry = row
        except Exception:  # pragma: no cover - 回写失败不阻断主流程
            pass

        return entry, f"{message}；{bundle_message}"
