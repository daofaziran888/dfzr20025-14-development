"""回执异议路由的兼容导入路径。

主实现与路由在 :mod:`app.receipt_objection`，此处转出 ``router`` /
``alias_router`` 与领域函数，便于测试或外部按 ``app.routers.receipt_objection`` 引用。
"""
from __future__ import annotations

from app.receipt_objection import (  # noqa: F401
    alias_router,
    router,
    create_objection,
    sign_objection,
    record_review_decision,
    auditor_review,
    submit_handoff,
    handoff_brief,
    submit_correction_decision,
    apply_audit_confirmation,
    resend_receipt,
    submit_evidence,
    round_timeline,
    list_objections,
    get_objection_detail,
    summary,
)
from app.services.receipt_objection import ReceiptObjectionService  # noqa: F401

__all__ = [
    "router",
    "alias_router",
    "ReceiptObjectionService",
    "create_objection",
    "sign_objection",
    "record_review_decision",
    "auditor_review",
    "submit_handoff",
    "handoff_brief",
    "submit_correction_decision",
    "apply_audit_confirmation",
    "resend_receipt",
    "submit_evidence",
    "round_timeline",
    "list_objections",
    "get_objection_detail",
    "summary",
]
