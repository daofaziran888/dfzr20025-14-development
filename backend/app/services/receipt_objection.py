"""回执异议领域服务：把回执异议更正流转接入通用资源接口分派。

核心流程在 :mod:`app.receipt_objection`（独立 SQLite 持久化 + 领域函数 + 专用路由），
本类只做 ``/api/{module}`` 通用资源契约的适配，使异议也能通过统一的
列表/详情/登记/动作接口与 ``/api/intake/receipt_objection`` 字段契约访问。
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.services.base import BaseModuleService
import app.receipt_objection as flow


class ReceiptObjectionService(BaseModuleService):
    MODULE = "receipt_objection"
    ENTITY = "回执异议"
    OPERATION_TERM = "提出异议"
    LIST_FIELDS = [
        "异议号", "任务编号", "接收端", "轮次号", "状态",
        "经办人", "下一办理人", "异议理由",
    ]
    REQUIRED_FIELDS = ["任务编号", "接收端", "异议理由"]
    STATUS_ORDER = [
        flow.OBJ_PENDING_SIGN, flow.OBJ_SIGNED, flow.OBJ_REVIEWING,
        flow.OBJ_HANDOFF, flow.OBJ_EVIDENCE, flow.OBJ_SETTLED, flow.OBJ_WITHDRAWN,
    ]
    ACTION_RULES: dict[str, str] = {}

    def __getattr__(self, name: str) -> Any:
        # 服务式调用兼容：svc.create_objection(...) 等直接委托给领域模块函数。
        return getattr(flow, name)

    # -- 通用查询 -----------------------------------------------------------

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        items, total = flow.list_objections(status=status, keyword=keyword, page=page, size=size)
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                needle = expected.casefold()
                items = [
                    row for row in items
                    if needle in str(row.get(field, "")).casefold()
                    or needle in str(row.get(self._en_field(field), "")).casefold()
                ]
                total = len(items)
        start = (page - 1) * size
        return items[start:start + size], total

    @staticmethod
    def _en_field(cn_field: str) -> str:
        return flow.CN_KEYS.get(cn_field, cn_field)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return flow.get_objection_by_id(entry_id)

    # -- 通用登记：POST /api/receipt_objection ------------------------------

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or values.get(self._en_field(field)) or "").strip()
        ]
        if missing:
            return None, missing
        # 业务冲突（如重复未结异议）由领域层抛出 HTTPException，交由全局错误处理。
        return flow.create_objection(values), []

    # -- 通用动作：POST /api/receipt_objection/{id}/actions -----------------

    def run_action(self, entry_id: int, action: str, payload: Any = None) -> tuple[dict[str, Any] | None, str]:
        detail = payload.model_dump(exclude_none=True) if hasattr(payload, "model_dump") else (payload or {})
        remark = detail.get("remark") if isinstance(detail, dict) else None
        auditor = detail.get("operator") or detail.get("auditor")
        handler = detail.get("next_handler")

        objection = flow.get_objection_by_id(int(entry_id))
        if objection is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        objection_no = objection["objection_no"]
        action = action.strip()

        if action in ("签收异议", "签收", "审计员签收"):
            entry = flow.sign_objection(objection_no, auditor=auditor)
            return entry, f"{self.ENTITY}已签收"
        if action in ("提交复核决定", "复核决定", "复核"):
            from app.receipt_objection import ReviewRequest

            body = ReviewRequest(
                auditor=auditor,
                conclusion=detail.get("conclusion") or flow.REVIEW_OLD_ROUND_TEXT,
                note=remark or detail.get("note"),
            )
            decision = flow.record_review_decision(objection_no, body)
            return flow.get_objection_detail(objection_no), f"复核决定 {decision['decision_no']} 已提交"
        if action in ("复核流转", "提交复核流转", "流转"):
            from app.receipt_objection import HandoffRequest

            body = HandoffRequest(
                prior_decision_no=detail.get("decision_no") or detail.get("prior_decision_no"),
                auditor=auditor,
                successor=handler,
                note=remark,
            )
            handoff = flow.submit_handoff(objection_no, body)
            return flow.get_objection_detail(objection_no), f"复核流转 {handoff['decision_no']} 已提交，等待接手人办理"
        if action in ("提交更正决定", "提交回执更正决定", "更正决定"):
            from app.receipt_objection import CorrectionRequest

            disposition = detail.get("disposition") or remark or flow.DISPOSITION_SETTLE
            result = flow.submit_correction_decision(
                objection_no,
                CorrectionRequest(
                    disposition=disposition,
                    decider=auditor,
                    next_handler=handler,
                    reason=detail.get("reason") or remark,
                    winner_receipt_no=detail.get("winner_receipt_no"),
                    decision_no=detail.get("decision_no"),
                ),
            )
            return result["objection"], result["message"]
        if action in ("结清异议", "结清"):
            result = flow.settle_objection(objection_no, next_handler=handler, decider=auditor, reason=remark)
            return result["objection"], result["message"]
        if action in ("转入补证", "补证"):
            result = flow.transfer_to_evidence(objection_no, next_handler=handler, decider=auditor, reason=remark)
            return result["objection"], result["message"]
        if action in ("撤回异议", "撤回记录", "撤回"):
            entry = flow.withdraw_objection(objection_no, actor=auditor, reason=remark)
            return entry, f"{self.ENTITY}已撤回"
        raise HTTPException(status_code=400, detail=f"动作「{action}」不属于{self.MODULE}可执行范围")
