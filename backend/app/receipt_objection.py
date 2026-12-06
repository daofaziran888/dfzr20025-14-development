"""回执异议与更正流转：对已确认回执的具体确认轮次提出异议，
由审计员签收、复核、流转，接手人提交回执更正决定，最终结清异议或转入补证。

设计要点（对应业务契约）：

* 回执按 ``(任务编号, 接收端, 轮次号)`` 归属于同一个确认轮次；
  提交、撤回、补证、补送、复核、结清等事件都挂在同一轮次上，可按轮次查回。
* 异议由经办人对“已确认（已结案）”的轮次提出；相同申请只允许存在一份未结异议。
* 审计员签收异议并作出“旧轮次需要复核”的复核决定后，可只提交旧异议号与先前
  复核决定完成复核流转，不指定是否新开案、哪份材料胜出；接手人凭流转摘要判断
  旧案是否仍需补证，并可提交新的更正决定，或凭补送回执上的另一受理编号办理补送。
* 补送必须携带原任务号与原接收端，命中既有轮次后才具备更正办理资格。
* 更正决定与异议/轮次/接收端一一绑定：不同接收端上报的回执不能共用一个更正决定。
* 更正决定的处置为“结清异议”或“转入补证”，并记录下一次可继续办理的人。
* 已经确认的原回执不被改写，始终留作原业务事实。

持久化使用独立 SQLite（``RECEIPT_OBJECTION_DB`` 可覆盖路径），
风格与 ``app.dispatch_feature`` 一致：领域函数可直接被测试调用，
``router`` 同时挂载为 HTTP 接口。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger("receipt_objection")

router = APIRouter(tags=["回执异议"])

# ---------------------------------------------------------------------------
# 业务常量
# ---------------------------------------------------------------------------

# 回执状态
RECEIPT_DRAFT = "待确认"
RECEIPT_CONFIRMED = "已确认"
RECEIPT_WITHDRAWN = "已撤回"
RECEIPT_STATUSES = [RECEIPT_DRAFT, RECEIPT_CONFIRMED, RECEIPT_WITHDRAWN]

# 异议状态机
OBJ_PENDING_SIGN = "待签收"        # 经办人已提出，等待审计员签收
OBJ_SIGNED = "已签收"              # 审计员已签收，尚未作出复核决定
OBJ_REVIEWING = "复核中"           # 已作出复核决定（旧轮次需要复核）
OBJ_HANDOFF = "待接手"             # 审计员凭旧异议号+先前决定完成流转
OBJ_EVIDENCE = "补证中"            # 更正决定：转入补证
OBJ_SETTLED = "已结清"             # 更正决定：结清异议（终态）
OBJ_WITHDRAWN = "已撤回"           # 经办人撤回异议（终态）
OBJ_REJECTED = "已驳回"            # 审计员驳回（终态）

OBJECTION_OPEN_STATUSES = {
    OBJ_PENDING_SIGN, OBJ_SIGNED, OBJ_REVIEWING, OBJ_HANDOFF, OBJ_EVIDENCE,
}
OBJECTION_TERMINAL_STATUSES = {OBJ_SETTLED, OBJ_WITHDRAWN, OBJ_REJECTED}

# 复核结论码
REVIEW_OLD_ROUND = "NEED_REVIEW_OLD_ROUND"
REVIEW_OLD_ROUND_TEXT = "旧轮次需要复核"

# 更正决定处置
DISPOSITION_SETTLE = "结清异议"
DISPOSITION_EVIDENCE = "转入补证"
DISPOSITION_ALIASES = {
    "结清异议": DISPOSITION_SETTLE,
    "结清": DISPOSITION_SETTLE,
    "settle": DISPOSITION_SETTLE,
    "close": DISPOSITION_SETTLE,
    "closed": DISPOSITION_SETTLE,
    "转入补证": DISPOSITION_EVIDENCE,
    "补证": DISPOSITION_EVIDENCE,
    "补充证据": DISPOSITION_EVIDENCE,
    "evidence": DISPOSITION_EVIDENCE,
    "supplement": DISPOSITION_EVIDENCE,
}
DEFAULT_NEXT_HANDLER = {
    DISPOSITION_SETTLE: "审计员",
    DISPOSITION_EVIDENCE: "经办人",
}

# 轮次事件类型
EVENT_SUBMIT = "提交"
EVENT_CONFIRM = "确认"
EVENT_WITHDRAW = "撤回"
EVENT_EVIDENCE = "补证"
EVENT_RESEND = "补送"
EVENT_OBJECTION = "提出异议"
EVENT_SIGN = "签收异议"
EVENT_REVIEW = "复核决定"
EVENT_HANDOFF = "复核流转"
EVENT_SETTLE = "结清"
EVENT_TO_EVIDENCE = "转入补证"

# 中文字段 -> 英文规范字段（HTTP/字典调用方两种键名都接受）
CN_KEYS = {
    "任务编号": "task_no",
    "任务号": "task_no",
    "原任务号": "original_task_no",
    "接收端": "endpoint",
    "回执端": "endpoint",
    "上报端": "endpoint",
    "原接收端": "original_endpoint",
    "原回执端": "original_endpoint",
    "轮次号": "round_no",
    "确认轮次": "round_no",
    "轮次": "round_no",
    "原轮次号": "original_round_no",
    "原确认轮次": "original_round_no",
    "回执编号": "receipt_no",
    "回执结果": "result",
    "回执状态": "result",
    "结果": "result",
    "详情摘要": "summary",
    "摘要": "summary",
    "受理编号": "acceptance_no",
    "异议号": "objection_no",
    "异议编号": "objection_no",
    "异议理由": "reason",
    "异议内容": "reason",
    "理由": "reason",
    "经办人": "handler",
    "提出人": "handler",
    "申请人": "handler",
    "原确认人": "confirmer",
    "确认人": "confirmer",
    "申请编号": "application_no",
    "申请号": "application_no",
    "审计员": "auditor",
    "审计人": "auditor",
    "签收人": "auditor",
    "操作人": "operator",
    "办理人": "decider",
    "决定人": "decider",
    "决定号": "decision_no",
    "更正决定号": "decision_no",
    "复核决定号": "prior_decision_no",
    "先前复核决定号": "prior_decision_no",
    "旧决定号": "prior_decision_no",
    "旧异议号": "objection_no",
    "处置": "disposition",
    "处理结果": "disposition",
    "更正处置": "disposition",
    "下一办理人": "next_handler",
    "下一次可由谁办理": "next_handler",
    "下一处理人": "next_handler",
    "接手人": "successor",
    "接手人编号": "successor",
    "胜出材料": "winner_receipt_no",
    "胜出回执编号": "winner_receipt_no",
    "胜出回执": "winner_receipt_no",
    "材料编号": "winner_receipt_no",
    "是否新开案": "opens_new_case",
    "新开案": "opens_new_case",
    "备注": "note",
    "说明": "note",
    "材料": "materials",
    "补证材料": "materials",
    "材料清单": "materials",
    "操作时间": "operation_time",
    "操作端": "operation_endpoint",
    "操作类型": "operation_type",
    "操作对象": "target",
    "操作详情": "detail",
}


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS ro_receipts (
    id INTEGER PRIMARY KEY,
    receipt_no TEXT NOT NULL UNIQUE,
    callback_id INTEGER,
    task_no TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    round_no INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL DEFAULT '原始回执',
    result TEXT,
    success INTEGER NOT NULL DEFAULT 1,
    summary TEXT,
    actor TEXT,
    confirmer TEXT,
    acceptance_no TEXT,
    original_task_no TEXT,
    original_endpoint TEXT,
    original_round_no INTEGER,
    eligible INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '待确认',
    confirmed_at REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ro_receipt_round
    ON ro_receipts(task_no, endpoint, round_no);
CREATE INDEX IF NOT EXISTS idx_ro_receipt_callback ON ro_receipts(callback_id);

CREATE TABLE IF NOT EXISTS ro_events (
    id INTEGER PRIMARY KEY,
    task_no TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    ref_type TEXT,
    ref_no TEXT,
    actor TEXT,
    detail TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ro_event_round
    ON ro_events(task_no, endpoint, round_no, id);

CREATE TABLE IF NOT EXISTS ro_objections (
    id INTEGER PRIMARY KEY,
    objection_no TEXT NOT NULL UNIQUE,
    application_key TEXT NOT NULL,
    application_no TEXT,
    task_no TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    receipt_id INTEGER,
    receipt_no TEXT,
    callback_id INTEGER,
    reason TEXT,
    handler TEXT,
    confirmer TEXT,
    status TEXT NOT NULL,
    open_flag INTEGER NOT NULL DEFAULT 1,
    signed_by TEXT,
    signed_at REAL,
    review_decision_no TEXT,
    handoff_no TEXT,
    correction_decision_no TEXT,
    next_handler TEXT,
    acceptance_no TEXT,
    note TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_ro_obj_app ON ro_objections(application_key);
CREATE INDEX IF NOT EXISTS idx_ro_obj_round
    ON ro_objections(task_no, endpoint, round_no);
CREATE INDEX IF NOT EXISTS idx_ro_obj_status ON ro_objections(status);

CREATE TABLE IF NOT EXISTS ro_decisions (
    id INTEGER PRIMARY KEY,
    decision_no TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    objection_no TEXT NOT NULL,
    task_no TEXT,
    endpoint TEXT,
    round_no INTEGER,
    conclusion TEXT,
    conclusion_code TEXT,
    disposition TEXT,
    prior_decision_no TEXT,
    opens_new_case INTEGER,
    winner_receipt_no TEXT,
    next_handler TEXT,
    decider TEXT,
    reason TEXT,
    applied INTEGER NOT NULL DEFAULT 0,
    payload TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ro_dec_obj ON ro_decisions(objection_no);

CREATE TABLE IF NOT EXISTS ro_audit_logs (
    id INTEGER PRIMARY KEY,
    audit_no TEXT NOT NULL UNIQUE,
    objection_no TEXT,
    decision_no TEXT,
    operation_time TEXT,
    operation_endpoint TEXT,
    operation_type TEXT,
    target TEXT,
    detail TEXT,
    operator TEXT,
    result TEXT,
    next_handler TEXT,
    created_at REAL NOT NULL
);
"""


def db_path() -> Path:
    return Path(os.environ.get("RECEIPT_OBJECTION_DB", "runtime/receipt_objection.sqlite3"))


@contextmanager
def database():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def _next_id(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(id), 0) + 1 FROM {table}").fetchone()
    return int(row[0])


def _now() -> float:
    return time.time()


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _as_int(value: Any, default: int = 1) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        match = re.search(r"\d+", str(value))
        return int(match.group()) if match else default


def _as_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("是", "true", "1", "yes", "y", "新开案", "指定新开案"):
        return True
    if text in ("否", "false", "0", "no", "n", "不指定"):
        return False
    return None


def normalize_keys(data: Any) -> Any:
    """把中文字段键递归映射为英文规范键；非字典原样返回。"""
    if isinstance(data, dict):
        mapped: dict[str, Any] = {}
        for key, value in data.items():
            en = CN_KEYS.get(str(key), str(key))
            mapped[en] = normalize_keys(value)
        return mapped
    if isinstance(data, list):
        return [normalize_keys(item) for item in data]
    return data


class CNModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def _map_chinese_keys(cls, data: Any) -> Any:
        return normalize_keys(data) if isinstance(data, dict) else data


class ReceiptSubmit(CNModel):
    task_no: str = Field(min_length=1, max_length=100)
    endpoint: str = Field(min_length=1, max_length=100)
    round_no: int = Field(default=1, ge=1, le=999999)
    result: str | None = None
    success: bool = True
    summary: str | None = None
    actor: str | None = None
    confirmer: str | None = None
    acceptance_no: str | None = None
    confirm: bool = False
    callback_id: int | None = None


class ResendSubmit(CNModel):
    task_no: str | None = Field(default=None, max_length=100)
    endpoint: str | None = Field(default=None, max_length=100)
    round_no: int = Field(default=1, ge=1, le=999999)
    original_task_no: str | None = Field(default=None, max_length=100)
    original_endpoint: str | None = Field(default=None, max_length=100)
    original_round_no: int | None = Field(default=None, ge=1, le=999999)
    result: str = "成功"
    success: bool = True
    summary: str | None = None
    actor: str | None = None
    acceptance_no: str | None = None
    confirm: bool = True


class EvidenceSubmit(CNModel):
    objection_no: str | None = None
    task_no: str | None = None
    endpoint: str | None = None
    round_no: int = Field(default=1, ge=1, le=999999)
    materials: list[Any] = Field(default_factory=list)
    actor: str | None = None
    note: str | None = None


class ObjectionCreate(CNModel):
    receipt_id: int | None = None
    callback_id: int | None = None
    task_no: str | None = Field(default=None, max_length=100)
    endpoint: str | None = Field(default=None, max_length=100)
    round_no: int = Field(default=1, ge=1, le=999999)
    application_no: str | None = Field(default=None, max_length=100)
    reason: str = Field(min_length=1, max_length=2000)
    handler: str | None = Field(default=None, max_length=100)
    confirmer: str | None = Field(default=None, max_length=100)
    note: str | None = None


class SignRequest(CNModel):
    auditor: str | None = None
    note: str | None = None


class ReviewRequest(CNModel):
    auditor: str | None = None
    conclusion: str = REVIEW_OLD_ROUND_TEXT
    conclusion_code: str = REVIEW_OLD_ROUND
    note: str | None = None


class HandoffRequest(CNModel):
    prior_decision_no: str | None = None
    auditor: str | None = None
    successor: str | None = None
    note: str | None = None


class CorrectionRequest(CNModel):
    disposition: str = Field(min_length=1, max_length=50)
    decider: str | None = None
    operator: str | None = None
    next_handler: str | None = Field(default=None, max_length=100)
    reason: str | None = None
    decision_no: str | None = None
    winner_receipt_no: str | None = None
    opens_new_case: bool | None = None
    acceptance_no: str | None = None


class WithdrawRequest(CNModel):
    actor: str | None = None
    reason: str | None = None


class AuditConfirmRequest(CNModel):
    decision_no: str | None = None
    disposition: str | None = None
    next_handler: str | None = None
    operator: str | None = None
    decider: str | None = None
    reason: str | None = None


def _coerce(data: Any, model: type[BaseModel]) -> BaseModel:
    if isinstance(data, model):
        return data
    if isinstance(data, BaseModel):
        return model.model_validate(data.model_dump())
    if isinstance(data, dict):
        return model.model_validate(normalize_keys(data))
    raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")


def normalize_disposition(value: str) -> str:
    key = str(value).strip()
    if key in DISPOSITION_ALIASES:
        return DISPOSITION_ALIASES[key]
    lowered = key.lower()
    if lowered in DISPOSITION_ALIASES:
        return DISPOSITION_ALIASES[lowered]
    raise HTTPException(
        status_code=422,
        detail=f"更正决定处置「{value}」无效，只支持「{DISPOSITION_SETTLE}」或「{DISPOSITION_EVIDENCE}」",
    )


# ---------------------------------------------------------------------------
# 行 -> 字典（英文规范键 + 中文业务键，两种调用方都能取到）
# ---------------------------------------------------------------------------

def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "event_id": row["id"],
        "event_type": row["event_type"],
        "事件类型": row["event_type"],
        "task_no": row["task_no"],
        "任务编号": row["task_no"],
        "endpoint": row["endpoint"],
        "接收端": row["endpoint"],
        "轮次号": row["round_no"],
        "round_no": row["round_no"],
        "ref_type": row["ref_type"],
        "关联类型": row["ref_type"],
        "ref_no": row["ref_no"],
        "关联编号": row["ref_no"],
        "actor": row["actor"],
        "操作人": row["actor"],
        "detail": row["detail"] or "",
        "详情": row["detail"] or "",
        "created_at": row["created_at"],
        "time": datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M:%S")
        if row["created_at"] else "",
    }


def _receipt_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "receipt_no": row["receipt_no"],
        "回执编号": row["receipt_no"],
        "callback_id": row["callback_id"],
        "task_no": row["task_no"],
        "任务编号": row["task_no"],
        "endpoint": row["endpoint"],
        "接收端": row["endpoint"],
        "回执端": row["endpoint"],
        "round_no": row["round_no"],
        "轮次号": row["round_no"],
        "确认轮次": row["round_no"],
        "kind": row["kind"],
        "回执类型": row["kind"],
        "result": row["result"] or "",
        "回执结果": row["result"] or "",
        "success": bool(row["success"]),
        "详情摘要": row["summary"] or "",
        "summary": row["summary"] or "",
        "actor": row["actor"] or "",
        "上报人": row["actor"] or "",
        "confirmer": row["confirmer"] or "",
        "原确认人": row["confirmer"] or "",
        "acceptance_no": row["acceptance_no"] or "",
        "受理编号": row["acceptance_no"] or "",
        "original_task_no": row["original_task_no"] or "",
        "原任务号": row["original_task_no"] or "",
        "original_endpoint": row["original_endpoint"] or "",
        "原接收端": row["original_endpoint"] or "",
        "original_round_no": row["original_round_no"],
        "原轮次号": row["original_round_no"],
        "correction_eligible": bool(row["eligible"]),
        "具备更正办理资格": bool(row["eligible"]),
        "status": row["status"],
        "状态": row["status"],
        "confirmed_at": row["confirmed_at"],
        "created_at": row["created_at"],
    }


def _decision_dict(row: sqlite3.Row) -> dict[str, Any]:
    opens = row["opens_new_case"]
    return {
        "id": row["id"],
        "decision_no": row["decision_no"],
        "决定号": row["decision_no"],
        "kind": row["kind"],
        "决定类型": {
            "review": "复核决定",
            "handoff": "复核流转",
            "correction": "回执更正决定",
        }.get(row["kind"], row["kind"]),
        "objection_no": row["objection_no"],
        "异议号": row["objection_no"],
        "task_no": row["task_no"] or "",
        "任务编号": row["task_no"] or "",
        "endpoint": row["endpoint"] or "",
        "接收端": row["endpoint"] or "",
        "round_no": row["round_no"],
        "轮次号": row["round_no"],
        "conclusion": row["conclusion"] or "",
        "复核结论": row["conclusion"] or "",
        "conclusion_code": row["conclusion_code"] or "",
        "disposition": row["disposition"] or "",
        "处置": row["disposition"] or "",
        "prior_decision_no": row["prior_decision_no"] or "",
        "先前复核决定号": row["prior_decision_no"] or "",
        "opens_new_case": None if opens is None else bool(opens),
        "是否新开案": None if opens is None else bool(opens),
        "winner_receipt_no": row["winner_receipt_no"] or "",
        "胜出回执编号": row["winner_receipt_no"] or "",
        "next_handler": row["next_handler"] or "",
        "下一办理人": row["next_handler"] or "",
        "decider": row["decider"] or "",
        "决定人": row["decider"] or "",
        "reason": row["reason"] or "",
        "applied": bool(row["applied"]),
        "payload": json.loads(row["payload"]) if row["payload"] else {},
        "created_at": row["created_at"],
    }


def _objection_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "objection_no": row["objection_no"],
        "异议号": row["objection_no"],
        "application_key": row["application_key"],
        "application_no": row["application_no"] or "",
        "申请编号": row["application_no"] or "",
        "task_no": row["task_no"],
        "任务编号": row["task_no"],
        "endpoint": row["endpoint"],
        "接收端": row["endpoint"],
        "回执端": row["endpoint"],
        "round_no": row["round_no"],
        "轮次号": row["round_no"],
        "确认轮次": row["round_no"],
        "receipt_id": row["receipt_id"],
        "receipt_no": row["receipt_no"] or "",
        "回执编号": row["receipt_no"] or "",
        "callback_id": row["callback_id"],
        "reason": row["reason"] or "",
        "异议理由": row["reason"] or "",
        "handler": row["handler"] or "",
        "经办人": row["handler"] or "",
        "confirmer": row["confirmer"] or "",
        "原确认人": row["confirmer"] or "",
        "status": row["status"],
        "状态": row["status"],
        "open": bool(row["open_flag"]),
        "未结": bool(row["open_flag"]),
        "signed_by": row["signed_by"] or "",
        "签收人": row["signed_by"] or "",
        "signed_at": row["signed_at"],
        "review_decision_no": row["review_decision_no"] or "",
        "复核决定号": row["review_decision_no"] or "",
        "handoff_no": row["handoff_no"] or "",
        "流转号": row["handoff_no"] or "",
        "correction_decision_no": row["correction_decision_no"] or "",
        "更正决定号": row["correction_decision_no"] or "",
        "next_handler": row["next_handler"] or "",
        "下一办理人": row["next_handler"] or "",
        "acceptance_no": row["acceptance_no"] or "",
        "受理编号": row["acceptance_no"] or "",
        "note": row["note"] or "",
        "备注": row["note"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "closed_at": row["closed_at"],
    }


def _audit_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "audit_no": row["audit_no"],
        "审计日志号": row["audit_no"],
        "objection_no": row["objection_no"] or "",
        "异议号": row["objection_no"] or "",
        "decision_no": row["decision_no"] or "",
        "决定号": row["decision_no"] or "",
        "operation_time": row["operation_time"] or "",
        "操作时间": row["operation_time"] or "",
        "operation_endpoint": row["operation_endpoint"] or "",
        "操作端": row["operation_endpoint"] or "",
        "operation_type": row["operation_type"] or "",
        "操作类型": row["operation_type"] or "",
        "target": row["target"] or "",
        "操作对象": row["target"] or "",
        "detail": row["detail"] or "",
        "操作详情": row["detail"] or "",
        "operator": row["operator"] or "",
        "操作人": row["operator"] or "",
        "result": row["result"] or "",
        "结果": row["result"] or "",
        "next_handler": row["next_handler"] or "",
        "下一办理人": row["next_handler"] or "",
        "created_at": row["created_at"],
    }


def _get_objection_row(conn: sqlite3.Connection, objection_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM ro_objections WHERE objection_no=? OR CAST(id AS TEXT)=?",
        (str(objection_no), str(objection_no).removeprefix("YI-")),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"回执异议不存在：{objection_no}")
    return row


def _get_receipt_row(conn: sqlite3.Connection, receipt_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM ro_receipts WHERE id=?", (receipt_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"回执不存在：{receipt_id}")
    return row


def _add_event(
    conn: sqlite3.Connection,
    *,
    task_no: str,
    endpoint: str,
    round_no: int,
    event_type: str,
    ref_type: str | None = None,
    ref_no: str | None = None,
    actor: str | None = None,
    detail: str | None = None,
) -> int:
    eid = _next_id(conn, "ro_events")
    conn.execute(
        "INSERT INTO ro_events(id, task_no, endpoint, round_no, event_type, "
        "ref_type, ref_no, actor, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (eid, task_no, endpoint, round_no, event_type, ref_type, ref_no, actor, detail, _now()),
    )
    return eid


def _round_events(conn: sqlite3.Connection, task_no: str, endpoint: str, round_no: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ro_events WHERE task_no=? AND endpoint=? AND round_no=? ORDER BY id",
        (task_no, endpoint, round_no),
    ).fetchall()
    return [_event_dict(r) for r in rows]


def _round_receipts(conn: sqlite3.Connection, task_no: str, endpoint: str, round_no: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ro_receipts WHERE task_no=? AND endpoint=? AND round_no=? ORDER BY id",
        (task_no, endpoint, round_no),
    ).fetchall()
    return [_receipt_dict(r) for r in rows]


def _round_objections(conn: sqlite3.Connection, task_no: str, endpoint: str, round_no: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ro_objections WHERE task_no=? AND endpoint=? AND round_no=? ORDER BY id",
        (task_no, endpoint, round_no),
    ).fetchall()
    return [_objection_dict(r) for r in rows]


def _round_decisions(conn: sqlite3.Connection, task_no: str, endpoint: str, round_no: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ro_decisions WHERE task_no=? AND endpoint=? AND round_no=? ORDER BY id",
        (task_no, endpoint, round_no),
    ).fetchall()
    return [_decision_dict(r) for r in rows]


def _next_step(objection: dict[str, Any]) -> dict[str, Any]:
    status = objection["status"]
    mapping = {
        OBJ_PENDING_SIGN: {"next_action": "sign", "next_role": "审计员", "label": "审计员签收异议"},
        OBJ_SIGNED: {"next_action": "review", "next_role": "审计员", "label": "审计员作出复核决定"},
        OBJ_REVIEWING: {"next_action": "handoff", "next_role": "审计员", "label": "审计员提交复核流转"},
        OBJ_HANDOFF: {"next_action": "decision", "next_role": "接手人", "label": "接手人提交回执更正决定"},
        OBJ_EVIDENCE: {"next_action": "evidence", "next_role": "经办人", "label": "经办人提交补证材料"},
        OBJ_SETTLED: {"next_action": None, "next_role": None, "label": "异议已结清"},
        OBJ_WITHDRAWN: {"next_action": None, "next_role": None, "label": "异议已撤回"},
        OBJ_REJECTED: {"next_action": None, "next_role": None, "label": "异议已驳回"},
    }
    step = mapping.get(status, {"next_action": None, "next_role": None, "label": status})
    step["sign_off_allowed"] = status in OBJECTION_OPEN_STATUSES
    return step


# ---------------------------------------------------------------------------
# 与通用 workbench（callback / audit 模块）的桥接
# ---------------------------------------------------------------------------

def _load_callback_row(callback_id: int) -> dict[str, Any] | None:
    try:
        from app.store import store

        return store.find("callback", int(callback_id))
    except Exception:  # pragma: no cover - 桥接失败不影响独立流程
        logger.exception("读取 callback 记录失败: %s", callback_id)
        return None


def _mirror_audit_to_store(
    *,
    audit_no: str,
    objection_no: str,
    decision_no: str,
    operation_type: str,
    target: str,
    detail: str,
    operator: str,
    result: str,
    next_handler: str,
    when: str,
) -> None:
    """把更正确认审计日志镜像到通用 audit 模块，使 /api/audit 也能查回。"""
    try:
        from app.store import store

        with store.edit("audit"):
            rows = store.rows("audit")
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            rows.append(
                {
                    "id": entry_id,
                    "status": "已确认",
                    "pending": False,
                    "abnormal": False,
                    "操作时间": when,
                    "操作端": "回执异议流程",
                    "操作类型": operation_type,
                    "操作对象": target or objection_no,
                    "操作详情": f"[{audit_no}] {detail}",
                    "操作人": operator or "审计员",
                    "结果": f"{result}；下一次可由 {next_handler or '—'} 继续办理",
                }
            )
    except Exception:  # pragma: no cover - 镜像为旁路能力
        logger.exception("审计日志镜像到 audit 模块失败: %s", audit_no)


def note_callback_action(entry: dict[str, Any], action: str) -> None:
    """通用 callback 模块执行动作后，把撤回等事件登记到同一确认轮次。"""
    if action != "撤回记录":
        return
    task_no = str(entry.get("任务编号") or "").strip()
    endpoint = str(entry.get("回执端") or entry.get("接收端") or "").strip()
    if not task_no or not endpoint:
        return
    round_no = _as_int(entry.get("轮次号") or entry.get("确认轮次"), 1)
    try:
        with database() as conn:
            _add_event(
                conn,
                task_no=task_no,
                endpoint=endpoint,
                round_no=round_no,
                event_type=EVENT_WITHDRAW,
                ref_type="callback",
                ref_no=str(entry.get("id")),
                actor=entry.get("记录员") or entry.get("经办人"),
                detail=f"通用回执记录 #{entry.get('id')} 执行「撤回记录」",
            )
    except Exception:  # pragma: no cover
        logger.exception("登记 callback 撤回轮次事件失败")


# ---------------------------------------------------------------------------
# 回执 / 轮次操作
# ---------------------------------------------------------------------------

def submit_receipt(data: ReceiptSubmit | dict[str, Any]) -> dict[str, Any]:
    """提交一份回执（默认待确认；confirm=True 时直接确认结案）。"""
    p = _coerce(data, ReceiptSubmit)
    with database() as conn:
        now = _now()
        rid = _next_id(conn, "ro_receipts")
        receipt_no = f"RCV-{rid:06d}"
        status = RECEIPT_CONFIRMED if p.confirm else RECEIPT_DRAFT
        conn.execute(
            "INSERT INTO ro_receipts(id, receipt_no, callback_id, task_no, endpoint, round_no, "
            "kind, result, success, summary, actor, confirmer, acceptance_no, "
            "original_task_no, original_endpoint, original_round_no, eligible, status, "
            "confirmed_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rid, receipt_no, p.callback_id, p.task_no.strip(), p.endpoint.strip(), p.round_no,
                "原始回执", p.result, int(p.success), p.summary, p.actor, p.confirmer,
                p.acceptance_no, None, None, None, 0, status,
                now if p.confirm else None, now,
            ),
        )
        _add_event(
            conn, task_no=p.task_no.strip(), endpoint=p.endpoint.strip(), round_no=p.round_no,
            event_type=EVENT_SUBMIT, ref_type="receipt", ref_no=receipt_no, actor=p.actor,
            detail=f"提交回执，结果：{p.result or ('成功' if p.success else '失败')}",
        )
        if p.confirm:
            _add_event(
                conn, task_no=p.task_no.strip(), endpoint=p.endpoint.strip(), round_no=p.round_no,
                event_type=EVENT_CONFIRM, ref_type="receipt", ref_no=receipt_no, actor=p.actor,
                detail="回执已确认，轮次进入结案状态",
            )
        row = _get_receipt_row(conn, rid)
        return _receipt_dict(row)


def register_receipt(data: ReceiptSubmit | dict[str, Any]) -> dict[str, Any]:
    """submit_receipt 的语义别名（登记回执）。"""
    return submit_receipt(data)


def confirm_receipt(receipt_id: int) -> dict[str, Any]:
    """确认回执：待确认 -> 已确认（原业务事实落定）。"""
    with database() as conn:
        row = _get_receipt_row(conn, int(receipt_id))
        receipt = _receipt_dict(row)
        if receipt["status"] == RECEIPT_WITHDRAWN:
            raise HTTPException(status_code=409, detail=f"回执 {receipt['receipt_no']} 已撤回，不能确认")
        if receipt["status"] == RECEIPT_CONFIRMED:
            return receipt
        conn.execute(
            "UPDATE ro_receipts SET status=?, confirmed_at=? WHERE id=?",
            (RECEIPT_CONFIRMED, _now(), receipt_id),
        )
        _add_event(
            conn, task_no=receipt["task_no"], endpoint=receipt["endpoint"], round_no=receipt["round_no"],
            event_type=EVENT_CONFIRM, ref_type="receipt", ref_no=receipt["receipt_no"],
            detail="回执确认完成，轮次结案",
        )
        return _receipt_dict(_get_receipt_row(conn, receipt_id))


def acknowledge_receipt(receipt_id: int) -> dict[str, Any]:
    """confirm_receipt 别名。"""
    return confirm_receipt(receipt_id)


def withdraw_receipt(receipt_id: int, actor: str | None = None, reason: str | None = None) -> dict[str, Any]:
    """撤回回执，并在同一轮次留下「撤回」事件。"""
    with database() as conn:
        row = _get_receipt_row(conn, int(receipt_id))
        receipt = _receipt_dict(row)
        if receipt["status"] == RECEIPT_WITHDRAWN:
            return receipt
        conn.execute("UPDATE ro_receipts SET status=? WHERE id=?", (RECEIPT_WITHDRAWN, receipt_id))
        _add_event(
            conn, task_no=receipt["task_no"], endpoint=receipt["endpoint"], round_no=receipt["round_no"],
            event_type=EVENT_WITHDRAW, ref_type="receipt", ref_no=receipt["receipt_no"],
            actor=actor, detail=reason or "回执撤回",
        )
        return _receipt_dict(_get_receipt_row(conn, receipt_id))


def resend_receipt(data: ResendSubmit | dict[str, Any]) -> dict[str, Any]:
    """外端针对同一任务、同一确认轮次补发另一份回执（补送）。

    补送必须带原任务号与原接收端，且能查回该轮次已确认的原回执；
    命中后标记 ``correction_eligible=True``，具备进入更正办理的资格。
    """
    p = _coerce(data, ResendSubmit)
    original_task = (p.original_task_no or p.task_no or "").strip()
    original_endpoint = (p.original_endpoint or p.endpoint or "").strip()
    if not original_task or not original_endpoint:
        raise HTTPException(status_code=422, detail="补送必须携带原任务号和原接收端")
    original_round = p.original_round_no or p.round_no or 1

    with database() as conn:
        old = conn.execute(
            "SELECT * FROM ro_receipts WHERE task_no=? AND endpoint=? AND round_no=? "
            "AND status=? ORDER BY id LIMIT 1",
            (original_task, original_endpoint, original_round, RECEIPT_CONFIRMED),
        ).fetchone()
        if old is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"未查回原任务号 {original_task}、原接收端 {original_endpoint} "
                    f"第 {original_round} 轮的已确认回执，补送不具备更正办理资格"
                ),
            )
        now = _now()
        rid = _next_id(conn, "ro_receipts")
        receipt_no = f"RCV-{rid:06d}"
        acceptance_no = p.acceptance_no or f"SL-{rid:06d}"
        status = RECEIPT_CONFIRMED if p.confirm and p.success else RECEIPT_DRAFT
        conn.execute(
            "INSERT INTO ro_receipts(id, receipt_no, callback_id, task_no, endpoint, round_no, "
            "kind, result, success, summary, actor, confirmer, acceptance_no, "
            "original_task_no, original_endpoint, original_round_no, eligible, status, "
            "confirmed_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rid, receipt_no, None, original_task, original_endpoint, original_round,
                "补送回执", p.result, int(p.success), p.summary or "同一轮次补发回执", p.actor, None,
                acceptance_no, original_task, original_endpoint, original_round, 1, status,
                now if status == RECEIPT_CONFIRMED else None, now,
            ),
        )
        _add_event(
            conn, task_no=original_task, endpoint=original_endpoint, round_no=original_round,
            event_type=EVENT_RESEND, ref_type="receipt", ref_no=receipt_no, actor=p.actor,
            detail=(
                f"同一轮次补发成功，携带原任务号 {original_task}、原接收端 {original_endpoint}，"
                f"受理编号 {acceptance_no}，具备更正办理资格"
            ),
        )
        if status == RECEIPT_CONFIRMED:
            _add_event(
                conn, task_no=original_task, endpoint=original_endpoint, round_no=original_round,
                event_type=EVENT_CONFIRM, ref_type="receipt", ref_no=receipt_no, actor=p.actor,
                detail="补送回执确认成功",
            )
        row = _get_receipt_row(conn, rid)
        result = _receipt_dict(row)
        result["资格说明"] = "补送携带原任务号与原接收端并命中既有轮次，可进入更正办理"
        return result


def supplement_receipt(data: ResendSubmit | dict[str, Any]) -> dict[str, Any]:
    """resend_receipt 别名（补送）。"""
    return resend_receipt(data)


def submit_evidence(data: EvidenceSubmit | dict[str, Any]) -> dict[str, Any]:
    """经办人按轮次/异议提交补证材料，同一轮次留下「补证」事件。"""
    p = _coerce(data, EvidenceSubmit)
    with database() as conn:
        objection_row = None
        if p.objection_no:
            objection_row = _get_objection_row(conn, p.objection_no)
        task_no = (p.task_no or (objection_row["task_no"] if objection_row else "") or "").strip()
        endpoint = (p.endpoint or (objection_row["endpoint"] if objection_row else "") or "").strip()
        round_no = p.round_no or (objection_row["round_no"] if objection_row else 1)
        if not task_no or not endpoint:
            raise HTTPException(status_code=422, detail="补证必须关联异议号或提供任务编号与接收端")
        detail = json.dumps(
            {"materials": p.materials, "note": p.note}, ensure_ascii=False
        )
        eid = _add_event(
            conn, task_no=task_no, endpoint=endpoint, round_no=round_no,
            event_type=EVENT_EVIDENCE,
            ref_type="objection" if objection_row else "round",
            ref_no=objection_row["objection_no"] if objection_row else None,
            actor=p.actor, detail=detail,
        )
        updated_obj = None
        if objection_row is not None and objection_row["status"] == OBJ_EVIDENCE:
            conn.execute(
                "UPDATE ro_objections SET status=?, updated_at=? WHERE id=?",
                (OBJ_REVIEWING, _now(), objection_row["id"]),
            )
            updated_obj = _objection_dict(
                conn.execute("SELECT * FROM ro_objections WHERE id=?", (objection_row["id"],)).fetchone()
            )
        event_row = conn.execute("SELECT * FROM ro_events WHERE id=?", (eid,)).fetchone()
        return {"event": _event_dict(event_row), "objection": updated_obj}


# ---------------------------------------------------------------------------
# 异议
# ---------------------------------------------------------------------------

def create_objection(data: ObjectionCreate | dict[str, Any]) -> dict[str, Any]:
    """回执异议入口：经办人对已确认轮次提出异议。

    相同申请（application_no 或 任务+端+轮次+经办人 派生键）只能有一份未结异议，
    重复办理返回 409 并带回既有异议号。
    """
    p = _coerce(data, ObjectionCreate)
    with database() as conn:
        callback_row = None
        if p.receipt_id is not None:
            target = _get_receipt_row(conn, int(p.receipt_id))
            task_no, endpoint, round_no = target["task_no"], target["endpoint"], target["round_no"]
            receipt_id, receipt_no, callback_id = target["id"], target["receipt_no"], target["callback_id"]
        elif p.callback_id is not None:
            callback_row = _load_callback_row(int(p.callback_id))
            if callback_row is None:
                raise HTTPException(status_code=404, detail=f"回执记录 {p.callback_id} 不存在")
            task_no = str(callback_row.get("任务编号") or "").strip()
            endpoint = str(callback_row.get("回执端") or callback_row.get("接收端") or "").strip()
            round_no = _as_int(callback_row.get("轮次号") or callback_row.get("确认轮次"), 1)
            if not task_no or not endpoint:
                raise HTTPException(status_code=422, detail="该回执记录缺少任务编号或回执端，无法定位确认轮次")
            linked = conn.execute(
                "SELECT * FROM ro_receipts WHERE callback_id=? ORDER BY id LIMIT 1",
                (int(p.callback_id),),
            ).fetchone()
            if linked is not None:
                receipt_id, receipt_no, callback_id = linked["id"], linked["receipt_no"], int(p.callback_id)
            else:
                rid = _next_id(conn, "ro_receipts")
                receipt_no = f"RCV-{rid:06d}"
                cb_status = str(callback_row.get("status") or RECEIPT_CONFIRMED)
                status = cb_status if cb_status in RECEIPT_STATUSES else RECEIPT_CONFIRMED
                conn.execute(
                    "INSERT INTO ro_receipts(id, receipt_no, callback_id, task_no, endpoint, round_no, "
                    "kind, result, success, summary, actor, confirmer, acceptance_no, "
                    "original_task_no, original_endpoint, original_round_no, eligible, status, "
                    "confirmed_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rid, receipt_no, int(p.callback_id), task_no, endpoint, round_no,
                        "原始回执", callback_row.get("回执结果"),
                        0 if str(callback_row.get("回执结果") or "") in ("失败", "拒绝", "不通过", "超时") else 1,
                        callback_row.get("详情摘要"), callback_row.get("记录员"),
                        callback_row.get("经办人"), None, None, None, 0, status,
                        _now() if status == RECEIPT_CONFIRMED else None, _now(),
                    ),
                )
                receipt_id = rid
                callback_id = int(p.callback_id)
        else:
            if not p.task_no or not p.endpoint:
                raise HTTPException(status_code=422, detail="提出异议必须提供任务编号与接收端（或回执编号/回调记录编号）")
            task_no = p.task_no.strip()
            endpoint = p.endpoint.strip()
            round_no = p.round_no
            target = conn.execute(
                "SELECT * FROM ro_receipts WHERE task_no=? AND endpoint=? AND round_no=? "
                "ORDER BY id LIMIT 1",
                (task_no, endpoint, round_no),
            ).fetchone()
            if target is not None:
                receipt_id, receipt_no, callback_id = target["id"], target["receipt_no"], target["callback_id"]
            else:
                receipt_id = receipt_no = callback_id = None

        confirmed = conn.execute(
            "SELECT * FROM ro_receipts WHERE task_no=? AND endpoint=? AND round_no=? "
            "AND status=? ORDER BY id LIMIT 1",
            (task_no, endpoint, round_no, RECEIPT_CONFIRMED),
        ).fetchone()
        if confirmed is None:
            raise HTTPException(
                status_code=409,
                detail=f"{task_no}/{endpoint} 第{round_no}轮尚无已确认回执，原回执未结案，不能提出异议",
            )
        if receipt_id is None:
            receipt_id = confirmed["id"]
            receipt_no = confirmed["receipt_no"]
            callback_id = confirmed["callback_id"]

        application_key = p.application_no or f"{task_no}|{endpoint}|R{round_no}|{p.handler or ''}"
        duplicate = conn.execute(
            "SELECT * FROM ro_objections WHERE application_key=? AND open_flag=1 ORDER BY id LIMIT 1",
            (application_key,),
        ).fetchone()
        if duplicate is not None:
            raise HTTPException(
                status_code=409,
                detail=f"相同申请重复办理：已有一份未结异议 {duplicate['objection_no']}，不能重复提出",
            )

        now = _now()
        oid = _next_id(conn, "ro_objections")
        objection_no = f"YI-{oid:06d}"
        conn.execute(
            "INSERT INTO ro_objections(id, objection_no, application_key, application_no, task_no, "
            "endpoint, round_no, receipt_id, receipt_no, callback_id, reason, handler, confirmer, "
            "status, open_flag, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                oid, objection_no, application_key, p.application_no, task_no, endpoint, round_no,
                receipt_id, receipt_no, callback_id, p.reason.strip(), p.handler, p.confirmer,
                OBJ_PENDING_SIGN, 1, p.note, now, now,
            ),
        )
        _add_event(
            conn, task_no=task_no, endpoint=endpoint, round_no=round_no,
            event_type=EVENT_OBJECTION, ref_type="objection", ref_no=objection_no,
            actor=p.handler, detail=f"经办人对已确认轮次提出异议：{p.reason.strip()}",
        )
        row = conn.execute("SELECT * FROM ro_objections WHERE id=?", (oid,)).fetchone()
        return _objection_dict(row)


# 语义别名
raise_objection = create_objection
file_objection = create_objection


def get_objection_by_id(entry_id: int) -> dict[str, Any] | None:
    with database() as conn:
        row = conn.execute("SELECT * FROM ro_objections WHERE id=?", (int(entry_id),)).fetchone()
        return get_objection_detail(row["objection_no"], _conn=conn) if row else None


def list_objections(
    *,
    status: str | None = None,
    task_no: str | None = None,
    endpoint: str | None = None,
    objection_no: str | None = None,
    open_only: bool = False,
    keyword: str | None = None,
    page: int = 1,
    size: int = 20,
) -> tuple[list[dict[str, Any]], int]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status=?")
        params.append(status)
    if task_no:
        clauses.append("task_no=?")
        params.append(task_no)
    if endpoint:
        clauses.append("endpoint=?")
        params.append(endpoint)
    if objection_no:
        clauses.append("objection_no=?")
        params.append(objection_no)
    if open_only:
        clauses.append("open_flag=1")
    if keyword:
        clauses.append(
            "(objection_no LIKE ? OR reason LIKE ? OR handler LIKE ? OR application_no LIKE ? "
            "OR task_no LIKE ? OR endpoint LIKE ?)"
        )
        like = f"%{keyword}%"
        params.extend([like, like, like, like, like, like])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with database() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM ro_objections{where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM ro_objections{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, size, (page - 1) * size),
        ).fetchall()
        items = [_objection_dict(r) for r in rows]
    return items, total


def get_objection(objection_no: str) -> dict[str, Any]:
    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        return _objection_dict(row)


def get_objection_detail(objection_no: str, _conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """异议全貌：本体 + 同轮次回执/事件/决定 + 下一步签核提示。"""
    def build(conn: sqlite3.Connection) -> dict[str, Any]:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        events = _round_events(conn, obj["task_no"], obj["endpoint"], obj["round_no"])
        receipts = _round_receipts(conn, obj["task_no"], obj["endpoint"], obj["round_no"])
        decisions = _round_decisions(conn, obj["task_no"], obj["endpoint"], obj["round_no"])
        obj["events"] = events
        obj["timeline"] = events
        obj["receipts"] = receipts
        obj["decisions"] = decisions
        obj["next_step"] = _next_step(obj)
        brief = build_handoff_brief(conn, obj)
        obj["brief"] = brief
        return obj

    if _conn is not None:
        return build(_conn)
    with database() as conn:
        return build(conn)


def sign_objection(objection_no: str, auditor: str | None = None, note: str | None = None) -> dict[str, Any]:
    """审计员签收异议。"""
    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        if obj["status"] in OBJECTION_TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail=f"异议 {objection_no} 已{obj['status']}，不能签收")
        if obj["status"] == OBJ_PENDING_SIGN:
            conn.execute(
                "UPDATE ro_objections SET status=?, signed_by=?, signed_at=?, updated_at=? WHERE id=?",
                (OBJ_SIGNED, auditor, _now(), _now(), row["id"]),
            )
            _add_event(
                conn, task_no=obj["task_no"], endpoint=obj["endpoint"], round_no=obj["round_no"],
                event_type=EVENT_SIGN, ref_type="objection", ref_no=objection_no, actor=auditor,
                detail=note or "审计员签收异议，进入复核流转",
            )
        return _objection_dict(conn.execute("SELECT * FROM ro_objections WHERE id=?", (row["id"],)).fetchone())


accept_objection = sign_objection
sign_for_objection = sign_objection


def record_review_decision(objection_no: str, data: ReviewRequest | dict[str, Any] | None = None) -> dict[str, Any]:
    """审计员作出先前复核决定（典型结论：旧轮次需要复核）。"""
    p = _coerce(data or {}, ReviewRequest)
    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        if obj["status"] in OBJECTION_TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail=f"异议 {objection_no} 已{obj['status']}，不能作出复核决定")
        now = _now()
        did = _next_id(conn, "ro_decisions")
        decision_no = f"FH-{did:06d}"
        payload = json.dumps(
            {"conclusion": p.conclusion, "conclusion_code": p.conclusion_code, "note": p.note},
            ensure_ascii=False,
        )
        conn.execute(
            "INSERT INTO ro_decisions(id, decision_no, kind, objection_no, task_no, endpoint, round_no, "
            "conclusion, conclusion_code, disposition, prior_decision_no, opens_new_case, "
            "winner_receipt_no, next_handler, decider, reason, applied, payload, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                did, decision_no, "review", objection_no, obj["task_no"], obj["endpoint"], obj["round_no"],
                p.conclusion, p.conclusion_code, None, None, None, None, None, p.auditor, p.note, 1,
                payload, now,
            ),
        )
        conn.execute(
            "UPDATE ro_objections SET status=?, review_decision_no=?, signed_by=COALESCE(signed_by, ?), "
            "signed_at=COALESCE(signed_at, ?), updated_at=? WHERE id=?",
            (OBJ_REVIEWING, decision_no, p.auditor, now, now, row["id"]),
        )
        _add_event(
            conn, task_no=obj["task_no"], endpoint=obj["endpoint"], round_no=obj["round_no"],
            event_type=EVENT_REVIEW, ref_type="decision", ref_no=decision_no, actor=p.auditor,
            detail=f"复核决定 {decision_no}：{p.conclusion}",
        )
        drow = conn.execute("SELECT * FROM ro_decisions WHERE id=?", (did,)).fetchone()
        return _decision_dict(drow)


make_review_decision = record_review_decision


def auditor_review(
    objection_no: str,
    data: ReviewRequest | dict[str, Any] | None = None,
    *,
    auditor: str | None = None,
) -> dict[str, Any]:
    """签收并作出复核决定（审计员一次完成“签收异议并认定旧轮次需要复核”）。"""
    payload = dict(data) if isinstance(data, dict) else (data.model_dump() if isinstance(data, BaseModel) else {})
    if auditor and not payload.get("auditor"):
        payload["auditor"] = auditor
    sign_objection(objection_no, auditor=payload.get("auditor"), note="审计员签收异议")
    return record_review_decision(objection_no, payload)


review_objection = auditor_review


def submit_handoff(objection_no: str, data: HandoffRequest | dict[str, Any] | None = None) -> dict[str, Any]:
    """审计员复核流转提交：只提交旧异议号与先前已作的复核决定。

    不指定是否新开案（opens_new_case=None），也不指定哪份材料胜出
    （winner_receipt_no 为空）。接手人凭该决定与轮次材料判断下一步。
    """
    p = _coerce(data or {}, HandoffRequest)
    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        if obj["status"] in OBJECTION_TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail=f"异议 {objection_no} 已{obj['status']}，不能再提交流转")
        prior_no = (p.prior_decision_no or obj["review_decision_no"] or "").strip()
        if not prior_no:
            raise HTTPException(status_code=422, detail="复核流转必须引用先前已作的复核决定号")
        prior = conn.execute(
            "SELECT * FROM ro_decisions WHERE decision_no=? AND objection_no=? AND kind='review'",
            (prior_no, objection_no),
        ).fetchone()
        if prior is None:
            raise HTTPException(
                status_code=409,
                detail=f"旧异议号 {objection_no} 与先前复核决定 {prior_no} 不匹配，不能据此流转",
            )
        now = _now()
        hid = _next_id(conn, "ro_decisions")
        handoff_no = f"LZ-{hid:06d}"
        payload = json.dumps(
            {
                "objection_no": objection_no,
                "prior_decision_no": prior_no,
                "opens_new_case": None,
                "winner_receipt_no": None,
                "successor": p.successor,
                "note": p.note,
            },
            ensure_ascii=False,
        )
        conn.execute(
            "INSERT INTO ro_decisions(id, decision_no, kind, objection_no, task_no, endpoint, round_no, "
            "conclusion, conclusion_code, disposition, prior_decision_no, opens_new_case, "
            "winner_receipt_no, next_handler, decider, reason, applied, payload, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                hid, handoff_no, "handoff", objection_no, obj["task_no"], obj["endpoint"], obj["round_no"],
                f"流转：援引复核决定 {prior_no}", None, None, prior_no, None, None,
                p.successor or "接手人", p.auditor, p.note, 1, payload, now,
            ),
        )
        conn.execute(
            "UPDATE ro_objections SET status=?, handoff_no=?, next_handler=COALESCE(next_handler, ?), "
            "updated_at=? WHERE id=?",
            (OBJ_HANDOFF, handoff_no, p.successor or "接手人", now, row["id"]),
        )
        _add_event(
            conn, task_no=obj["task_no"], endpoint=obj["endpoint"], round_no=obj["round_no"],
            event_type=EVENT_HANDOFF, ref_type="decision", ref_no=handoff_no, actor=p.auditor,
            detail=(
                f"审计员提交复核流转：旧异议号 {objection_no}，先前复核决定 {prior_no}；"
                "未指定是否新开案，未指定胜出材料"
            ),
        )
        hrow = conn.execute("SELECT * FROM ro_decisions WHERE id=?", (hid,)).fetchone()
        return _decision_dict(hrow)


submit_review_handoff = submit_handoff


def build_handoff_brief(conn: sqlite3.Connection, obj: dict[str, Any]) -> dict[str, Any]:
    """接手人视角的流转摘要：凭这次决定判断旧案是否仍需补证，
    或是否要凭另一受理编号办理补送。"""
    receipts = _round_receipts(conn, obj["task_no"], obj["endpoint"], obj["round_no"])
    events = _round_events(conn, obj["task_no"], obj["endpoint"], obj["round_no"])
    decisions = _round_decisions(conn, obj["task_no"], obj["endpoint"], obj["round_no"])
    review_decisions = [d for d in decisions if d["kind"] == "review"]
    correction_decisions = [d for d in decisions if d["kind"] == "correction"]
    handoffs = [d for d in decisions if d["kind"] == "handoff"]
    qualifying = [
        r for r in receipts
        if r["kind"] == "补送回执" and r["correction_eligible"] and r["status"] == RECEIPT_CONFIRMED
    ]
    latest_resend = qualifying[-1] if qualifying else None
    evidence_events = [e for e in events if e["event_type"] == EVENT_EVIDENCE]
    latest_review = review_decisions[-1] if review_decisions else None
    latest_correction = correction_decisions[-1] if correction_decisions else None

    status = obj["status"]
    # 旧案是否仍需补证：
    #  - 已处于补证中：需要；
    #  - 已有“旧轮次需要复核”决定但尚无更正决定：需要接手人判断/补证；
    #  - 已提交转入补证的更正决定且之后没有新的补证事件：仍需补证。
    needs_evidence = False
    if status == OBJ_EVIDENCE:
        needs_evidence = True
    elif latest_correction is None and latest_review is not None:
        needs_evidence = latest_review["conclusion_code"] == REVIEW_OLD_ROUND
    elif latest_correction is not None and latest_correction["disposition"] == DISPOSITION_EVIDENCE:
        after = [e for e in evidence_events if not latest_correction.get("created_at") or e["created_at"] >= latest_correction["created_at"]]
        needs_evidence = not after

    acceptance_no = (latest_resend["acceptance_no"] if latest_resend else "") or obj.get("acceptance_no") or ""
    can_decide = status not in OBJECTION_TERMINAL_STATUSES
    routes = [
        {
            "key": "new_decision",
            "label": "提交新的回执更正决定（结清或转入补证）",
            "available": can_decide,
            "action": "submit_correction_decision",
        },
        {
            "key": "evidence",
            "label": "旧案继续补证",
            "available": status in (OBJ_REVIEWING, OBJ_HANDOFF, OBJ_EVIDENCE, OBJ_SIGNED),
            "action": "submit_evidence",
            "needs_evidence": needs_evidence,
        },
        {
            "key": "acceptance_resend",
            "label": "凭另一受理编号办理补送",
            "available": latest_resend is not None,
            "action": "resend_receipt",
            "acceptance_no": acceptance_no,
            "receipt_no": latest_resend["receipt_no"] if latest_resend else "",
            "原任务号": obj["task_no"],
            "原接收端": obj["endpoint"],
            "轮次号": obj["round_no"],
        },
    ]
    return {
        "objection_no": obj["objection_no"],
        "异议号": obj["objection_no"],
        "status": status,
        "当前状态": status,
        "prior_review_decision": latest_review,
        "先前复核决定": latest_review,
        "latest_handoff": handoffs[-1] if handoffs else None,
        "latest_correction_decision": latest_correction,
        "qualifying_resend": latest_resend,
        "合格补送": latest_resend,
        "another_acceptance_no": acceptance_no,
        "另一受理编号": acceptance_no,
        "old_case_needs_evidence": needs_evidence,
        "旧案仍需补证": needs_evidence,
        "can_submit_new_decision": can_decide,
        "可提交新决定": can_decide,
        "evidence_count": len(evidence_events),
        "routes": routes,
        "next_step": _next_step(obj),
    }


def handoff_brief(objection_no: str) -> dict[str, Any]:
    """接手人凭这次决定判断旧案走向。"""
    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        return build_handoff_brief(conn, obj)


get_handoff = handoff_brief


def withdraw_objection(objection_no: str, actor: str | None = None, reason: str | None = None) -> dict[str, Any]:
    """经办人撤回异议（同一轮次留下撤回事件）。终态异议不允许再撤回。"""
    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        if obj["status"] in OBJECTION_TERMINAL_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"异议 {objection_no} 已{obj['status']}，当前状态不能撤回",
            )
        now = _now()
        conn.execute(
            "UPDATE ro_objections SET status=?, open_flag=0, closed_at=?, updated_at=? WHERE id=?",
            (OBJ_WITHDRAWN, now, now, row["id"]),
        )
        _add_event(
            conn, task_no=obj["task_no"], endpoint=obj["endpoint"], round_no=obj["round_no"],
            event_type=EVENT_WITHDRAW, ref_type="objection", ref_no=objection_no, actor=actor,
            detail=reason or "经办人撤回异议",
        )
        return _objection_dict(conn.execute("SELECT * FROM ro_objections WHERE id=?", (row["id"],)).fetchone())


# ---------------------------------------------------------------------------
# 回执更正决定（审计日志提交确认时使用）
# ---------------------------------------------------------------------------

def _write_audit_log(
    conn: sqlite3.Connection,
    *,
    objection_no: str,
    decision_no: str,
    operation_type: str,
    target: str,
    detail: str,
    operator: str | None,
    result: str,
    next_handler: str,
    when_text: str,
) -> dict[str, Any]:
    aid = _next_id(conn, "ro_audit_logs")
    audit_no = f"AUDIT-{aid:06d}"
    now = _now()
    conn.execute(
        "INSERT INTO ro_audit_logs(id, audit_no, objection_no, decision_no, operation_time, "
        "operation_endpoint, operation_type, target, detail, operator, result, next_handler, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            aid, audit_no, objection_no, decision_no, when_text, "审计端", operation_type, target,
            detail, operator or "审计员", result, next_handler, now,
        ),
    )
    row = conn.execute("SELECT * FROM ro_audit_logs WHERE id=?", (aid,)).fetchone()
    return _audit_dict(row)


def submit_correction_decision(
    objection_no: str,
    data: CorrectionRequest | dict[str, Any],
) -> dict[str, Any]:
    """提交回执更正决定：结清异议或转入补证，并给出下一办理人。

    决定严格绑定本异议的任务号/接收端/轮次；引用的胜出回执必须属于同一轮次、
    同一接收端，否则 409 —— 不同接收端上报的回执不能共用一个更正决定。
    """
    p = _coerce(data, CorrectionRequest)
    disposition = normalize_disposition(p.disposition)
    next_handler = (p.next_handler or DEFAULT_NEXT_HANDLER[disposition]).strip()
    when_text = _now_text()

    with database() as conn:
        row = _get_objection_row(conn, objection_no)
        obj = _objection_dict(row)
        if obj["status"] in OBJECTION_TERMINAL_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"异议 {objection_no} 已{obj['status']}，当前状态不允许再签核更正决定",
            )

        winner = None
        if p.winner_receipt_no:
            winner = conn.execute(
                "SELECT * FROM ro_receipts WHERE receipt_no=?", (p.winner_receipt_no,)
            ).fetchone()
            if winner is None:
                raise HTTPException(status_code=404, detail=f"胜出回执不存在：{p.winner_receipt_no}")
            if (
                winner["task_no"] != obj["task_no"]
                or winner["endpoint"] != obj["endpoint"]
                or winner["round_no"] != obj["round_no"]
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "更正决定只能绑定同一任务号、同一接收端、同一确认轮次的回执；"
                        f"回执 {p.winner_receipt_no} 属于 "
                        f"{winner['task_no']}/{winner['endpoint']}/R{winner['round_no']}，"
                        f"与异议 {objection_no} 的 {obj['task_no']}/{obj['endpoint']}/R{obj['round_no']} 不一致，"
                        "不同接收端上报的回执不能共用一个更正决定"
                    ),
                )

        decision_row = None
        if p.decision_no:
            existing = conn.execute(
                "SELECT * FROM ro_decisions WHERE decision_no=?", (p.decision_no,)
            ).fetchone()
            if existing is not None:
                if existing["kind"] != "correction":
                    raise HTTPException(status_code=409, detail=f"决定号 {p.decision_no} 不是回执更正决定")
                if existing["objection_no"] != objection_no:
                    raise HTTPException(
                        status_code=409,
                        detail=f"更正决定 {p.decision_no} 属于另一异议，不能跨异议/跨接收端共用",
                    )
                if bool(existing["applied"]):
                    d = _decision_dict(existing)
                    audit = conn.execute(
                        "SELECT * FROM ro_audit_logs WHERE decision_no=? ORDER BY id DESC LIMIT 1",
                        (p.decision_no,),
                    ).fetchone()
                    return {
                        "objection": obj,
                        "decision": d,
                        "audit_log": _audit_dict(audit) if audit else None,
                        "message": f"更正决定 {p.decision_no} 已生效，异议当前状态：{obj['status']}",
                        "replayed": True,
                    }
                decision_row = existing

        if decision_row is None:
            did = _next_id(conn, "ro_decisions")
            decision_no = p.decision_no or f"GZ-{did:06d}"
            opens = None if p.opens_new_case is None else int(p.opens_new_case)
            payload = json.dumps(
                {
                    "disposition": disposition,
                    "next_handler": next_handler,
                    "reason": p.reason,
                    "winner_receipt_no": p.winner_receipt_no,
                    "opens_new_case": p.opens_new_case,
                    "acceptance_no": p.acceptance_no,
                },
                ensure_ascii=False,
            )
            conn.execute(
                "INSERT INTO ro_decisions(id, decision_no, kind, objection_no, task_no, endpoint, round_no, "
                "conclusion, conclusion_code, disposition, prior_decision_no, opens_new_case, "
                "winner_receipt_no, next_handler, decider, reason, applied, payload, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    did, decision_no, "correction", objection_no, obj["task_no"], obj["endpoint"], obj["round_no"],
                    f"回执更正决定：{disposition}", None, disposition, obj["review_decision_no"], opens,
                    p.winner_receipt_no, next_handler, p.decider or p.operator, p.reason, 1, payload, _now(),
                ),
            )
            decision_row = conn.execute("SELECT * FROM ro_decisions WHERE id=?", (did,)).fetchone()
        else:
            decision_no = decision_row["decision_no"]

        # 应用处置到异议当前状态
        now = _now()
        if disposition == DISPOSITION_SETTLE:
            conn.execute(
                "UPDATE ro_objections SET status=?, open_flag=0, correction_decision_no=?, "
                "next_handler=?, acceptance_no=COALESCE(?, acceptance_no), updated_at=?, closed_at=? WHERE id=?",
                (OBJ_SETTLED, decision_no, next_handler, p.acceptance_no, now, now, row["id"]),
            )
            event_type = EVENT_SETTLE
            event_detail = (
                f"回执更正决定 {decision_no} 结清异议；下一次可由 {next_handler} 继续办理"
                + (f"；胜出回执 {p.winner_receipt_no}" if p.winner_receipt_no else "")
            )
        else:
            conn.execute(
                "UPDATE ro_objections SET status=?, open_flag=1, correction_decision_no=?, "
                "next_handler=?, acceptance_no=COALESCE(?, acceptance_no), updated_at=? WHERE id=?",
                (OBJ_EVIDENCE, decision_no, next_handler, p.acceptance_no, now, row["id"]),
            )
            event_type = EVENT_TO_EVIDENCE
            event_detail = (
                f"回执更正决定 {decision_no} 将异议转入补证；下一次可由 {next_handler} 继续办理"
            )

        _add_event(
            conn, task_no=obj["task_no"], endpoint=obj["endpoint"], round_no=obj["round_no"],
            event_type=event_type, ref_type="decision", ref_no=decision_no,
            actor=p.decider or p.operator, detail=event_detail,
        )

        audit_detail = (
            f"使用回执更正决定 {decision_no}：{disposition}；"
            f"旧异议号 {objection_no}；下一办理人 {next_handler}"
            + (f"；胜出回执 {p.winner_receipt_no}" if p.winner_receipt_no else "")
            + (f"；另一受理编号 {p.acceptance_no}" if p.acceptance_no else "")
            + (f"；理由：{p.reason}" if p.reason else "")
        )
        audit_log = _write_audit_log(
            conn,
            objection_no=objection_no,
            decision_no=decision_no,
            operation_type="回执更正决定确认",
            target=objection_no,
            detail=audit_detail,
            operator=p.decider or p.operator,
            result=disposition,
            next_handler=next_handler,
            when_text=when_text,
        )

        updated_obj = _objection_dict(
            conn.execute("SELECT * FROM ro_objections WHERE id=?", (row["id"],)).fetchone()
        )
        decision = _decision_dict(
            conn.execute("SELECT * FROM ro_decisions WHERE decision_no=?", (decision_no,)).fetchone()
        )

    # 事务提交后镜像到通用 audit 模块
    _mirror_audit_to_store(
        audit_no=audit_log["audit_no"],
        objection_no=objection_no,
        decision_no=decision_no,
        operation_type="回执更正决定确认",
        target=objection_no,
        detail=audit_detail,
        operator=p.decider or p.operator or "审计员",
        result=disposition,
        next_handler=next_handler,
        when=when_text,
    )

    return {
        "ok": True,
        "message": f"回执更正决定 {decision_no} 已确认：{disposition}；下一次可由 {next_handler} 继续办理",
        "objection": updated_obj,
        "decision": decision,
        "audit_log": audit_log,
        "next_handler": next_handler,
        "disposition": disposition,
    }


submit_decision = submit_correction_decision
correct_receipt = submit_correction_decision


def settle_objection(objection_no: str, *, next_handler: str | None = None, decider: str | None = None,
                     reason: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """快捷：以「结清异议」处置提交更正决定。"""
    return submit_correction_decision(
        objection_no,
        CorrectionRequest(
            disposition=DISPOSITION_SETTLE, next_handler=next_handler, decider=decider,
            reason=reason, **{k: v for k, v in kwargs.items() if k in CorrectionRequest.model_fields},
        ),
    )


def transfer_to_evidence(objection_no: str, *, next_handler: str | None = None, decider: str | None = None,
                         reason: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """快捷：以「转入补证」处置提交更正决定。"""
    return submit_correction_decision(
        objection_no,
        CorrectionRequest(
            disposition=DISPOSITION_EVIDENCE, next_handler=next_handler, decider=decider,
            reason=reason, **{k: v for k, v in kwargs.items() if k in CorrectionRequest.model_fields},
        ),
    )


def apply_audit_confirmation(
    *,
    objection_no: str | None = None,
    decision_no: str | None = None,
    disposition: str | None = None,
    next_handler: str | None = None,
    operator: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """审计日志提交确认入口：凭回执更正决定结清异议或转入补证。

    若给定已存在且未生效的更正决定号，则直接应用该决定；
    否则按传入处置新建并应用更正决定。
    """
    if decision_no:
        with database() as conn:
            drow = conn.execute(
                "SELECT * FROM ro_decisions WHERE decision_no=? AND kind='correction'",
                (decision_no,),
            ).fetchone()
            if drow is None:
                raise HTTPException(status_code=404, detail=f"回执更正决定不存在：{decision_no}")
            target_no = drow["objection_no"]
            if bool(drow["applied"]):
                return {
                    "ok": True,
                    "message": f"更正决定 {decision_no} 已生效",
                    "objection": _objection_dict(
                        conn.execute("SELECT * FROM ro_objections WHERE objection_no=?", (target_no,)).fetchone()
                    ),
                    "decision": _decision_dict(drow),
                }
            payload = CorrectionRequest(
                disposition=drow["disposition"] or DISPOSITION_SETTLE,
                next_handler=drow["next_handler"] or next_handler,
                decider=drow["decider"] or operator,
                reason=drow["reason"] or reason,
                decision_no=decision_no,
            )
    if not objection_no:
        raise HTTPException(status_code=422, detail="审计确认必须提供异议号或更正决定号")
    if not disposition and not decision_no:
        raise HTTPException(
            status_code=422,
            detail="审计确认必须使用回执更正决定：提供 decision_no 或 disposition（结清异议/转入补证）",
        )
    return submit_correction_decision(
        objection_no,
        CorrectionRequest(
            disposition=disposition or DISPOSITION_SETTLE,
            next_handler=next_handler,
            decider=operator,
            reason=reason,
            decision_no=decision_no,
        ),
    )


def _extract_ref_from_remark(remark: str) -> dict[str, Any]:
    ref: dict[str, Any] = {}
    text = remark.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            ref.update(normalize_keys(parsed))
            return ref
    except (json.JSONDecodeError, ValueError):
        pass
    patterns = {
        "objection_no": r"(?:异议号|旧异议号|objection_no)[:：=\s]+([A-Za-z0-9\-]+)",
        "decision_no": r"(?:更正决定号|决定号|decision_no)[:：=\s]+([A-Za-z0-9\-]+)",
        "disposition": r"(?:处置|处理结果|disposition)[:：=\s]*([^\s;；,，]+)",
        "next_handler": r"(?:下一办理人|下一次可由谁办理|next_handler)[:：=\s]*([^\s;；,，]+)",
        "operator": r"(?:操作人|办理人|operator)[:：=\s]*([^\s;；,，]+)",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, text)
        if match:
            ref[key] = match.group(1)
    return ref


def _refs_from_audit_entry(audit_entry: dict[str, Any]) -> dict[str, Any]:
    """从审计日志本身的操作对象/详情中识别回执异议引用。

    只认本流程生成的编号前缀（YI- 异议号、GZ- 更正决定号）或显式的
    “异议号/更正决定号”键值文本，避免把普通业务编号（如 DISP-...）误判为异议。
    """
    ref: dict[str, Any] = {}
    texts = [
        str(audit_entry.get("操作对象") or ""),
        str(audit_entry.get("操作详情") or ""),
        str(audit_entry.get("操作类型") or ""),
    ]
    blob = " ".join(texts)
    yi = re.search(r"\b(YI-\d{4,})\b", blob)
    gz = re.search(r"\b(GZ-\d{4,})\b", blob)
    if yi:
        ref["objection_no"] = yi.group(1)
    if gz:
        ref["decision_no"] = gz.group(1)
    for key, pattern in {
        "objection_no": r"(?:异议号|旧异议号)[:：=\s]+(YI-[A-Za-z0-9\-]+)",
        "decision_no": r"(?:回执更正决定号|更正决定号)[:：=\s]+(GZ-[A-Za-z0-9\-]+)",
        "disposition": r"(?:处置|处理结果)[:：=\s]*([^\s;；,，]+)",
        "next_handler": r"(?:下一办理人|下一次可由谁办理)[:：=\s]*([^\s;；,，]+)",
    }.items():
        match = re.search(pattern, blob)
        if match:
            ref.setdefault(key, match.group(1))
    if audit_entry.get("操作人"):
        ref.setdefault("operator", audit_entry["操作人"])
    return ref


def apply_audit_from_payload(payload: Any, audit_entry: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """供通用 audit 模块动作钩子调用：从 ActionPayload / 审计日志备注 / 审计日志
    内容中提取回执更正引用并应用决定；没有可信引用时返回 None（普通审计动作）。"""
    data: dict[str, Any] = {}
    if payload is not None:
        if hasattr(payload, "model_dump"):
            data = payload.model_dump(exclude_none=True)
        elif isinstance(payload, dict):
            data = dict(payload)
    ref = normalize_keys(data)
    ref.pop("action", None)
    remark = ref.pop("remark", None)
    if isinstance(remark, str) and remark.strip():
        for key, value in _extract_ref_from_remark(remark).items():
            ref.setdefault(key, value)
    if audit_entry:
        for key, value in _refs_from_audit_entry(audit_entry).items():
            ref.setdefault(key, value)
    objection_no = ref.get("objection_no")
    decision_no = ref.get("decision_no")
    if not objection_no and not decision_no:
        return None
    return apply_audit_confirmation(
        objection_no=objection_no,
        decision_no=decision_no,
        disposition=ref.get("disposition"),
        next_handler=ref.get("next_handler"),
        operator=ref.get("operator"),
        reason=ref.get("reason") or ref.get("note"),
    )


# ---------------------------------------------------------------------------
# 轮次查询 / 审计日志查询 / 汇总
# ---------------------------------------------------------------------------

def round_timeline(task_no: str, endpoint: str, round_no: int = 1) -> dict[str, Any]:
    """按同一轮次查回提交、撤回、补证、补送、复核、结清等全部事件。"""
    with database() as conn:
        receipts = _round_receipts(conn, task_no, endpoint, round_no)
        events = _round_events(conn, task_no, endpoint, round_no)
        objections = _round_objections(conn, task_no, endpoint, round_no)
        decisions = _round_decisions(conn, task_no, endpoint, round_no)
    current_status = objections[-1]["status"] if objections else (receipts[-1]["status"] if receipts else "未知")
    return {
        "task_no": task_no,
        "任务编号": task_no,
        "endpoint": endpoint,
        "接收端": endpoint,
        "round_no": round_no,
        "轮次号": round_no,
        "current_state": current_status,
        "当前状态": current_status,
        "receipts": receipts,
        "events": events,
        "timeline": events,
        "objections": objections,
        "decisions": decisions,
    }


events_by_round = round_timeline


def list_rounds(task_no: str | None = None, endpoint: str | None = None) -> list[dict[str, Any]]:
    with database() as conn:
        sql = (
            "SELECT ro.task_no AS task_no, ro.endpoint AS endpoint, ro.round_no AS round_no, "
            "(SELECT status FROM ro_receipts r WHERE r.task_no=ro.task_no "
            "AND r.endpoint=ro.endpoint AND r.round_no=ro.round_no ORDER BY r.id DESC LIMIT 1) AS receipt_status, "
            "COUNT(DISTINCT r.id) AS receipt_count, "
            "COUNT(DISTINCT e.id) AS event_count, "
            "MAX(e.created_at) AS last_event_at "
            "FROM (SELECT DISTINCT task_no, endpoint, round_no FROM ro_receipts "
            "UNION SELECT DISTINCT task_no, endpoint, round_no FROM ro_events) AS ro "
            "LEFT JOIN ro_receipts r ON r.task_no=ro.task_no AND r.endpoint=ro.endpoint AND r.round_no=ro.round_no "
            "LEFT JOIN ro_events e ON e.task_no=ro.task_no AND e.endpoint=ro.endpoint AND e.round_no=ro.round_no "
        )
        clauses, params = [], []
        if task_no:
            clauses.append("ro.task_no=?")
            params.append(task_no)
        if endpoint:
            clauses.append("ro.endpoint=?")
            params.append(endpoint)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " GROUP BY ro.task_no, ro.endpoint, ro.round_no ORDER BY ro.task_no, ro.endpoint, ro.round_no"
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "task_no": r["task_no"], "任务编号": r["task_no"],
                "endpoint": r["endpoint"], "接收端": r["endpoint"],
                "round_no": r["round_no"], "轮次号": r["round_no"],
                "current_state": r["receipt_status"], "当前状态": r["receipt_status"],
                "receipt_count": r["receipt_count"], "event_count": r["event_count"],
                "last_event_at": r["last_event_at"],
            }
            for r in rows
        ]


def list_audit_logs(objection_no: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    with database() as conn:
        if objection_no:
            rows = conn.execute(
                "SELECT * FROM ro_audit_logs WHERE objection_no=? ORDER BY id DESC LIMIT ?",
                (objection_no, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM ro_audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_audit_dict(r) for r in rows]


def summary() -> dict[str, Any]:
    with database() as conn:
        obj_counts = {
            status: int(conn.execute(
                "SELECT COUNT(*) FROM ro_objections WHERE status=?", (status,)
            ).fetchone()[0])
            for status in [OBJ_PENDING_SIGN, OBJ_SIGNED, OBJ_REVIEWING, OBJ_HANDOFF,
                           OBJ_EVIDENCE, OBJ_SETTLED, OBJ_WITHDRAWN, OBJ_REJECTED]
        }
        return {
            "objections_total": int(conn.execute("SELECT COUNT(*) FROM ro_objections").fetchone()[0]),
            "open_objections": int(conn.execute("SELECT COUNT(*) FROM ro_objections WHERE open_flag=1").fetchone()[0]),
            "receipts_total": int(conn.execute("SELECT COUNT(*) FROM ro_receipts").fetchone()[0]),
            "resends_total": int(conn.execute("SELECT COUNT(*) FROM ro_receipts WHERE kind='补送回执'").fetchone()[0]),
            "decisions_total": int(conn.execute("SELECT COUNT(*) FROM ro_decisions").fetchone()[0]),
            "audit_logs_total": int(conn.execute("SELECT COUNT(*) FROM ro_audit_logs").fetchone()[0]),
            "by_status": obj_counts,
        }


# ---------------------------------------------------------------------------
# 服务式调用入口（与模块函数等价，方便按 Service 类引用的测试/集成）
# ---------------------------------------------------------------------------

class ReceiptObjectionService:
    """回执异议更正流程的服务门面：属性访问直接委托给本模块的领域函数。

    例如 ``ReceiptObjectionService().create_objection(payload)`` 等价于
    ``create_objection(payload)``；HTTP 路由与通用资源适配见
    :mod:`app.services.receipt_objection`。
    """

    def __getattr__(self, name: str) -> Any:
        return globals()[name]


# ---------------------------------------------------------------------------
# HTTP 接口
# ---------------------------------------------------------------------------

@router.get("/api/receipt-objections/summary")
def http_summary() -> dict[str, Any]:
    return summary()


@router.get("/api/receipt-objections/audit-logs")
def http_list_audit_logs(objection_no: str | None = Query(default=None)) -> list[dict[str, Any]]:
    return list_audit_logs(objection_no=objection_no)


@router.get("/api/receipt-objections/rounds")
def http_list_rounds(
    task_no: str | None = Query(default=None),
    endpoint: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return list_rounds(task_no=task_no, endpoint=endpoint)


@router.get("/api/receipt-objections/round-timeline")
def http_round_timeline(
    task_no: str = Query(...),
    endpoint: str = Query(...),
    round_no: int = Query(default=1, ge=1),
) -> dict[str, Any]:
    return round_timeline(task_no, endpoint, round_no)


@router.get("/api/receipt-objections")
def http_list_objections(
    status: str | None = Query(default=None),
    task_no: str | None = Query(default=None),
    endpoint: str | None = Query(default=None),
    objection_no: str | None = Query(default=None),
    open_only: bool = Query(default=False),
    keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    items, total = list_objections(
        status=status, task_no=task_no, endpoint=endpoint, objection_no=objection_no,
        open_only=open_only, keyword=keyword, page=page, size=size,
    )
    return {"items": items, "total": total, "page": page, "size": size}


@router.post("/api/receipt-objections")
def http_create_objection(payload: ObjectionCreate) -> dict[str, Any]:
    return create_objection(payload)


@router.post("/api/receipt-objections/receipts")
def http_submit_receipt(payload: ReceiptSubmit) -> dict[str, Any]:
    return submit_receipt(payload)


@router.post("/api/receipt-objections/receipts/{receipt_id}/confirm")
def http_confirm_receipt(receipt_id: int) -> dict[str, Any]:
    return confirm_receipt(receipt_id)


@router.post("/api/receipt-objections/receipts/{receipt_id}/withdraw")
def http_withdraw_receipt(receipt_id: int, payload: WithdrawRequest | None = None) -> dict[str, Any]:
    body = payload or WithdrawRequest()
    return withdraw_receipt(receipt_id, actor=body.actor, reason=body.reason)


@router.post("/api/receipt-objections/resends")
def http_resend(payload: ResendSubmit) -> dict[str, Any]:
    return resend_receipt(payload)


@router.post("/api/receipt-objections/evidence")
def http_submit_evidence(payload: EvidenceSubmit) -> dict[str, Any]:
    return submit_evidence(payload)


@router.get("/api/receipt-objections/{objection_no}")
def http_get_objection(objection_no: str) -> dict[str, Any]:
    return get_objection_detail(objection_no)


@router.post("/api/receipt-objections/{objection_no}/sign")
def http_sign(objection_no: str, payload: SignRequest | None = None) -> dict[str, Any]:
    body = payload or SignRequest()
    return sign_objection(objection_no, auditor=body.auditor, note=body.note)


@router.post("/api/receipt-objections/{objection_no}/review")
def http_review(objection_no: str, payload: ReviewRequest | None = None) -> dict[str, Any]:
    return record_review_decision(objection_no, payload or ReviewRequest())


@router.post("/api/receipt-objections/{objection_no}/auditor-review")
def http_auditor_review(objection_no: str, payload: ReviewRequest | None = None) -> dict[str, Any]:
    return auditor_review(objection_no, payload or ReviewRequest())


@router.post("/api/receipt-objections/{objection_no}/handoff")
def http_handoff(objection_no: str, payload: HandoffRequest | None = None) -> dict[str, Any]:
    return submit_handoff(objection_no, payload or HandoffRequest())


@router.get("/api/receipt-objections/{objection_no}/brief")
def http_brief(objection_no: str) -> dict[str, Any]:
    return handoff_brief(objection_no)


@router.post("/api/receipt-objections/{objection_no}/decisions")
def http_submit_decision(objection_no: str, payload: CorrectionRequest) -> dict[str, Any]:
    return submit_correction_decision(objection_no, payload)


@router.post("/api/receipt-objections/{objection_no}/audit-confirm")
def http_audit_confirm(objection_no: str, payload: AuditConfirmRequest | None = None) -> dict[str, Any]:
    body = payload or AuditConfirmRequest()
    return apply_audit_confirmation(
        objection_no=objection_no,
        decision_no=body.decision_no,
        disposition=body.disposition,
        next_handler=body.next_handler,
        operator=body.operator or body.decider,
        reason=body.reason,
    )


@router.post("/api/receipt-objections/{objection_no}/withdraw")
def http_withdraw_objection(objection_no: str, payload: WithdrawRequest | None = None) -> dict[str, Any]:
    body = payload or WithdrawRequest()
    return withdraw_objection(objection_no, actor=body.actor, reason=body.reason)


# 回执域别名入口：/api/callback/objections/* 与 /api/receipt-objections/* 同一套处理。
alias_router = APIRouter(tags=["回执异议(回执域入口)"])

_ALIAS_ROUTES: list[tuple[str, str, Any, list[str]]] = [
    ("/api/callback/objections", "POST", http_create_objection, ["POST"]),
    ("/api/callback/objections", "GET", http_list_objections, ["GET"]),
    ("/api/callback/objections/round-timeline", "GET", http_round_timeline, ["GET"]),
    ("/api/callback/objections/resends", "POST", http_resend, ["POST"]),
    ("/api/callback/objections/evidence", "POST", http_submit_evidence, ["POST"]),
    ("/api/callback/objections/{objection_no}", "GET", http_get_objection, ["GET"]),
    ("/api/callback/objections/{objection_no}/sign", "POST", http_sign, ["POST"]),
    ("/api/callback/objections/{objection_no}/review", "POST", http_review, ["POST"]),
    ("/api/callback/objections/{objection_no}/handoff", "POST", http_handoff, ["POST"]),
    ("/api/callback/objections/{objection_no}/brief", "GET", http_brief, ["GET"]),
    ("/api/callback/objections/{objection_no}/decisions", "POST", http_submit_decision, ["POST"]),
    ("/api/callback/objections/{objection_no}/audit-confirm", "POST", http_audit_confirm, ["POST"]),
    ("/api/callback/objections/{objection_no}/withdraw", "POST", http_withdraw_objection, ["POST"]),
]
for _path, _method, _handler, _methods in _ALIAS_ROUTES:
    alias_router.add_api_route(
        _path, _handler, methods=_methods, include_in_schema=True,
        name=f"callback_objection_{_handler.__name__}",
    )


__all__ = [
    "router",
    "alias_router",
    # 常量
    "RECEIPT_DRAFT", "RECEIPT_CONFIRMED", "RECEIPT_WITHDRAWN",
    "OBJ_PENDING_SIGN", "OBJ_SIGNED", "OBJ_REVIEWING", "OBJ_HANDOFF",
    "OBJ_EVIDENCE", "OBJ_SETTLED", "OBJ_WITHDRAWN", "OBJ_REJECTED",
    "REVIEW_OLD_ROUND", "REVIEW_OLD_ROUND_TEXT",
    "DISPOSITION_SETTLE", "DISPOSITION_EVIDENCE",
    # 模型
    "ReceiptSubmit", "ResendSubmit", "EvidenceSubmit", "ObjectionCreate",
    "SignRequest", "ReviewRequest", "HandoffRequest", "CorrectionRequest",
    "WithdrawRequest", "AuditConfirmRequest",
    # 回执/轮次
    "submit_receipt", "register_receipt", "confirm_receipt", "acknowledge_receipt",
    "withdraw_receipt", "resend_receipt", "supplement_receipt", "submit_evidence",
    "round_timeline", "events_by_round", "list_rounds",
    # 异议
    "create_objection", "raise_objection", "file_objection",
    "get_objection", "get_objection_detail", "get_objection_by_id", "list_objections",
    "sign_objection", "accept_objection", "sign_for_objection",
    "record_review_decision", "make_review_decision",
    "auditor_review", "review_objection",
    "submit_handoff", "submit_review_handoff", "handoff_brief", "get_handoff",
    "withdraw_objection",
    # 更正决定 / 审计确认
    "submit_correction_decision", "submit_decision", "correct_receipt",
    "settle_objection", "transfer_to_evidence",
    "apply_audit_confirmation", "apply_audit_from_payload",
    "list_audit_logs", "summary", "note_callback_action",
    "ReceiptObjectionService",
]
