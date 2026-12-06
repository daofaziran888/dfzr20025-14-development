"""回执异议与更正流转契约测试。

覆盖题目给出的完整业务场景与不变量：
* 回执异议入口、按确认轮次重新办理、审计员签收/复核/流转/核准更正；
* 撤回、补证、结清可按同一轮次查回，当前状态决定下一步能否签核；
* 原回执失败、审计认定旧轮次需复核后，甲端按同一轮补发成功（带原任务号/原接收端）；
* 审计流转只提交旧异议号与先前复核决定，不指定新开案或胜出材料；
* 接手人凭流转摘要判断旧案补证/另一受理编号补送，并可提交新决定；
* 乙端回执不受影响；原确认回执留作原业务事实；
* 相同申请只有一份未结异议；不同接收端不能共用更正决定；
* 审计日志确认时按更正决定结清或转入补证，并给出下一办理人。

测试直接调用领域函数（与 tests/test_api.py 验证 dispatch_feature 的方式一致），
使用独立临时 SQLite，不依赖网络与服务进程。
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import receipt_objection as ro
from app.receipt_objection import (
    OBJ_EVIDENCE,
    OBJ_HANDOFF,
    OBJ_REVIEWING,
    OBJ_SETTLED,
    OBJ_PENDING_SIGN,
    DISPOSITION_EVIDENCE,
    DISPOSITION_SETTLE,
    REVIEW_OLD_ROUND_TEXT,
)


TASK = "TASK-OBJECTION-001"
ENDPOINT_A = "甲端"
ENDPOINT_B = "乙端"


class ReceiptObjectionScenarioTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = str(Path(self.temp) / "receipt_objection.sqlite3")
        self.enterContext(patch.dict(os.environ, {"RECEIPT_OBJECTION_DB": self.db}))

    # -- 场景装配 ---------------------------------------------------------

    def _confirmed_failed_receipt(self, task=TASK, endpoint=ENDPOINT_A, round_no=1):
        receipt = ro.submit_receipt(
            {
                "task_no": task,
                "endpoint": endpoint,
                "round_no": round_no,
                "result": "失败",
                "success": False,
                "summary": "原回执结果失败",
                "actor": "甲端上报员",
            }
        )
        return ro.confirm_receipt(receipt["id"])

    def _open_objection_with_review_and_resend(self):
        """走到“审计已认定旧轮次需复核、甲端同轮补发成功、审计完成稀疏流转”。"""
        original = self._confirmed_failed_receipt()
        other = ro.submit_receipt(
            {
                "task_no": TASK,
                "endpoint": ENDPOINT_B,
                "round_no": 1,
                "result": "同意",
                "success": True,
                "summary": "乙端另一份回执",
                "confirm": True,
            }
        )
        objection = ro.create_objection(
            {
                "任务编号": TASK,
                "接收端": ENDPOINT_A,
                "轮次号": 1,
                "异议理由": "经办人对已确认的失败结果提出异议，要求重新办理本轮确认",
                "经办人": "经办员小周",
                "原确认人": "确认人老吴",
                "申请编号": "APP-SCENE-001",
            }
        )
        objection_no = objection["objection_no"]
        review = ro.auditor_review(
            objection_no,
            {"auditor": "审计员老陈", "conclusion": REVIEW_OLD_ROUND_TEXT},
        )
        resend = ro.resend_receipt(
            {
                "original_task_no": TASK,
                "original_endpoint": ENDPOINT_A,
                "round_no": 1,
                "result": "成功",
                "success": True,
                "actor": "甲端上报员",
                "summary": "甲端为同一轮补发成功",
            }
        )
        handoff = ro.submit_handoff(
            objection_no,
            {
                "prior_decision_no": review["decision_no"],
                "auditor": "审计员老陈",
                "successor": "接手人小吴",
            },
        )
        return {
            "original": original,
            "other": other,
            "objection": ro.get_objection(objection_no),
            "objection_no": objection_no,
            "review": review,
            "resend": resend,
            "handoff": handoff,
        }

    # -- 主场景 -----------------------------------------------------------

    def test_full_scenario_handoff_brief_and_two_decisions(self):
        ctx = self._open_objection_with_review_and_resend()
        no = ctx["objection_no"]

        # 异议创建后处于待签收，签收+复核后进入复核中，流转后待接手。
        self.assertEqual(ctx["objection"]["status"], OBJ_HANDOFF)
        self.assertEqual(ctx["handoff"]["kind"], "handoff")
        # 审计人只提交旧异议号与先前复核决定：不指定新开案、不指定胜出材料。
        self.assertIsNone(ctx["handoff"]["opens_new_case"])
        self.assertEqual(ctx["handoff"]["winner_receipt_no"], "")
        self.assertEqual(ctx["handoff"]["prior_decision_no"], ctx["review"]["decision_no"])

        # 补送带原任务号/原接收端，命中旧轮次并具备更正办理资格，带受理编号。
        resend = ctx["resend"]
        self.assertTrue(resend["correction_eligible"])
        self.assertTrue(resend["具备更正办理资格"])
        self.assertEqual(resend["original_task_no"], TASK)
        self.assertEqual(resend["original_endpoint"], ENDPOINT_A)
        self.assertTrue(resend["acceptance_no"])

        # 接手人凭这次决定能判断：可提交新决定，且存在“另一受理编号办理补送”路径。
        brief = ro.handoff_brief(no)
        self.assertTrue(brief["can_submit_new_decision"])
        self.assertTrue(brief["old_case_needs_evidence"])
        self.assertEqual(brief["another_acceptance_no"], resend["acceptance_no"])
        route_keys = {route["key"]: route for route in brief["routes"]}
        self.assertTrue(route_keys["new_decision"]["available"])
        self.assertTrue(route_keys["acceptance_resend"]["available"])
        self.assertEqual(
            route_keys["acceptance_resend"]["acceptance_no"], resend["acceptance_no"]
        )

        # 同一轮次可查回完整事件链（含撤回/补证/结清所需的轮次归属）。
        timeline = ro.round_timeline(TASK, ENDPOINT_A, 1)
        event_types = [event["event_type"] for event in timeline["events"]]
        for expected in (
            ro.EVENT_SUBMIT,
            ro.EVENT_CONFIRM,
            ro.EVENT_OBJECTION,
            ro.EVENT_SIGN,
            ro.EVENT_REVIEW,
            ro.EVENT_RESEND,
            ro.EVENT_HANDOFF,
        ):
            self.assertIn(expected, event_types)

        # 先转入补证，并指定下一办理人。
        to_evidence = ro.submit_correction_decision(
            no,
            {
                "disposition": DISPOSITION_EVIDENCE,
                "decider": "接手人小吴",
                "next_handler": "经办员小周",
                "reason": "旧案仍需补充核对材料",
            },
        )
        self.assertEqual(to_evidence["objection"]["status"], OBJ_EVIDENCE)
        self.assertTrue(to_evidence["objection"]["open"])
        self.assertEqual(to_evidence["next_handler"], "经办员小周")
        self.assertEqual(to_evidence["audit_log"]["next_handler"], "经办员小周")
        self.assertEqual(to_evidence["audit_log"]["result"], DISPOSITION_EVIDENCE)

        # 经办人按同一轮次补证后，状态回到复核中，可提交新的决定。
        evidence = ro.submit_evidence(
            {"objection_no": no, "materials": ["核对说明.pdf", "佐证照片.zip"], "actor": "经办员小周"}
        )
        self.assertEqual(evidence["objection"]["status"], OBJ_REVIEWING)

        # 再提交新的更正决定：结清异议，指定补送回执胜出，下一办理人为审计核准归档。
        settled = ro.submit_correction_decision(
            no,
            {
                "disposition": DISPOSITION_SETTLE,
                "decider": "接手人小吴",
                "next_handler": "审计员老陈（核准归档）",
                "winner_receipt_no": resend["receipt_no"],
                "reason": "补送材料齐备且与原任务/接收端一致，更正成立",
            },
        )
        self.assertEqual(settled["objection"]["status"], OBJ_SETTLED)
        self.assertFalse(settled["objection"]["open"])
        self.assertEqual(
            settled["decision"]["winner_receipt_no"], resend["receipt_no"]
        )

        # 结清事件与补证事件都按同一轮次查回，且结清详情给出下一办理人。
        timeline_after = ro.round_timeline(TASK, ENDPOINT_A, 1)
        types_after = [event["event_type"] for event in timeline_after["events"]]
        self.assertIn(ro.EVENT_EVIDENCE, types_after)
        self.assertIn(ro.EVENT_SETTLE, types_after)
        settle_event = [e for e in timeline_after["events"] if e["event_type"] == ro.EVENT_SETTLE][-1]
        self.assertIn("审计员老陈（核准归档）", settle_event["detail"])

        # 审计日志可按异议号查回，且最新一条使用了结清更正决定并给出下一办理人。
        logs = ro.list_audit_logs(objection_no=no)
        self.assertGreaterEqual(len(logs), 2)
        self.assertTrue(all(log["objection_no"] == no for log in logs))
        self.assertEqual(logs[0]["result"], DISPOSITION_SETTLE)
        self.assertIn("审计员老陈（核准归档）", logs[0]["next_handler"])

        # 已经确认的原回执留作原业务事实：状态/结果/类型均未被改写。
        with ro.database() as conn:
            original_row = conn.execute(
                "SELECT * FROM ro_receipts WHERE id=?", (ctx["original"]["id"],)
            ).fetchone()
        self.assertEqual(original_row["status"], ro.RECEIPT_CONFIRMED)
        self.assertEqual(original_row["result"], "失败")
        self.assertEqual(original_row["kind"], "原始回执")

        # 乙端的另一个回执与异议流程完全隔离。
        b_timeline = ro.round_timeline(TASK, ENDPOINT_B, 1)
        self.assertEqual(b_timeline["objections"], [])
        self.assertEqual([e["ref_no"] for e in b_timeline["events"] if e["ref_type"] == "objection"], [])
        self.assertEqual(ctx["other"]["status"], ro.RECEIPT_CONFIRMED)
        self.assertEqual(ctx["other"]["result"], "同意")

        # 终态后当前状态阻止下一步签核/流转/再决定。
        for call in (
            lambda: ro.sign_objection(no, auditor="审计员老陈"),
            lambda: ro.submit_handoff(no, {}),
            lambda: ro.submit_correction_decision(no, {"disposition": DISPOSITION_SETTLE}),
            lambda: ro.withdraw_objection(no),
        ):
            with self.assertRaises(HTTPException) as cm:
                call()
            self.assertEqual(cm.exception.status_code, 409)

    # -- 不变量 -----------------------------------------------------------

    def test_duplicate_application_has_only_one_open_objection(self):
        self._confirmed_failed_receipt()
        payload = {
            "task_no": TASK,
            "endpoint": ENDPOINT_A,
            "reason": "同一申请重复办理",
            "handler": "经办员小周",
            "application_no": "APP-DUP-1",
        }
        first = ro.create_objection(payload)
        with self.assertRaises(HTTPException) as cm:
            ro.create_objection(dict(payload, reason="再次提交"))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn(first["objection_no"], cm.exception.detail)

        items, total = ro.list_objections(open_only=True)
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["objection_no"], first["objection_no"])

        # 异议结清后，同一申请键允许再次办理（不存在未结异议）。
        ro.auditor_review(first["objection_no"], {"auditor": "陈"})
        ro.submit_correction_decision(
            first["objection_no"],
            {"disposition": DISPOSITION_SETTLE, "next_handler": "审计员"},
        )
        again = ro.create_objection(payload)
        self.assertNotEqual(again["objection_no"], first["objection_no"])

    def test_different_endpoints_cannot_share_correction_decision(self):
        self._confirmed_failed_receipt(endpoint=ENDPOINT_A)
        b_receipt = ro.submit_receipt(
            {"task_no": TASK, "endpoint": ENDPOINT_B, "result": "成功", "confirm": True}
        )
        a = ro.create_objection(
            {"task_no": TASK, "endpoint": ENDPOINT_A, "reason": "甲端异议", "handler": "周"}
        )
        ro.auditor_review(a["objection_no"], {"auditor": "陈"})

        # 用乙端回执作为甲端异议的胜出材料 -> 409。
        with self.assertRaises(HTTPException) as cm:
            ro.submit_correction_decision(
                a["objection_no"],
                {
                    "disposition": DISPOSITION_SETTLE,
                    "next_handler": "审计员",
                    "winner_receipt_no": b_receipt["receipt_no"],
                },
            )
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("不能共用一个更正决定", cm.exception.detail)

        # 乙端建立自己的异议；把甲端更正决定号拿去给乙端使用 -> 409。
        b = ro.create_objection(
            {"task_no": TASK, "endpoint": ENDPOINT_B, "reason": "乙端异议", "handler": "钱"}
        )
        ro.auditor_review(b["objection_no"], {"auditor": "陈"})
        decision_a = ro.submit_correction_decision(
            a["objection_no"],
            {"disposition": DISPOSITION_SETTLE, "next_handler": "审计员", "decider": "吴"},
        )
        with self.assertRaises(HTTPException) as cm:
            ro.submit_correction_decision(
                b["objection_no"],
                {
                    "disposition": DISPOSITION_EVIDENCE,
                    "next_handler": "经办人钱",
                    "decision_no": decision_a["decision"]["decision_no"],
                },
            )
        self.assertEqual(cm.exception.status_code, 409)

        # 甲端异议已结清，乙端仍处于复核中且不受影响。
        self.assertEqual(ro.get_objection(a["objection_no"])["status"], OBJ_SETTLED)
        self.assertEqual(ro.get_objection(b["objection_no"])["status"], OBJ_REVIEWING)

    def test_withdraw_evidence_settle_all_queryable_by_same_round(self):
        receipt = self._confirmed_failed_receipt(task="TASK-ROUND", endpoint="丙端")
        objection = ro.create_objection(
            {"task_no": "TASK-ROUND", "endpoint": "丙端", "reason": "轮次事件归集", "handler": "周"}
        )
        no = objection["objection_no"]

        # 回执撤回事件挂在同一轮次（撤回后原记录状态为已撤回）。
        withdrawn = ro.withdraw_receipt(receipt["id"], actor="上报员", reason="主动撤回")
        self.assertEqual(withdrawn["status"], ro.RECEIPT_WITHDRAWN)

        ro.sign_objection(no, auditor="陈")
        ro.record_review_decision(no, {"auditor": "陈"})
        ro.submit_handoff(no, {})
        ro.submit_correction_decision(
            no, {"disposition": DISPOSITION_EVIDENCE, "next_handler": "经办人周"}
        )
        ro.submit_evidence({"objection_no": no, "materials": ["补证1"]})
        ro.submit_correction_decision(
            no, {"disposition": DISPOSITION_SETTLE, "next_handler": "审计员归档"}
        )

        timeline = ro.round_timeline("TASK-ROUND", "丙端", 1)
        by_type = {}
        for event in timeline["events"]:
            by_type.setdefault(event["event_type"], []).append(event)
        for required in (ro.EVENT_WITHDRAW, ro.EVENT_EVIDENCE, ro.EVENT_SETTLE):
            self.assertIn(required, by_type, f"缺少按轮次查回的事件：{required}")
        # 所有事件归属同一轮次键。
        self.assertTrue(all(e["round_no"] == 1 for e in timeline["events"]))
        self.assertEqual(timeline["current_state"], OBJ_SETTLED)

        # round-timeline 对应的列表接口数据同样可按任务/端过滤。
        rounds = ro.list_rounds(task_no="TASK-ROUND")
        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["endpoint"], "丙端")

    def test_resend_requires_original_refs_and_existing_round(self):
        # 带任务/端但查无已确认旧轮次 -> 409，不具备更正办理资格。
        with self.assertRaises(HTTPException) as cm:
            ro.resend_receipt({"task_no": "MISSING-TASK", "endpoint": ENDPOINT_A, "result": "成功"})
        self.assertEqual(cm.exception.status_code, 409)
        # 完全不带原任务号/原接收端 -> 422。
        with self.assertRaises(HTTPException) as cm2:
            ro.resend_receipt({})
        self.assertEqual(cm2.exception.status_code, 422)

        # 命中既有轮次的补送成功并获得资格。
        self._confirmed_failed_receipt(task="TASK-RESEND", endpoint=ENDPOINT_A)
        resend = ro.resend_receipt(
            {"original_task_no": "TASK-RESEND", "original_endpoint": ENDPOINT_A,
             "round_no": 1, "result": "成功"}
        )
        self.assertTrue(resend["correction_eligible"])
        self.assertEqual(resend["status"], ro.RECEIPT_CONFIRMED)

    def test_objection_requires_confirmed_round(self):
        # 只有待确认回执，不能提异议。
        draft = ro.submit_receipt({"task_no": "TASK-DRAFT", "endpoint": "丁端", "result": "待确认"})
        self.assertEqual(draft["status"], ro.RECEIPT_DRAFT)
        with self.assertRaises(HTTPException) as cm:
            ro.create_objection(
                {"task_no": "TASK-DRAFT", "endpoint": "丁端", "reason": "未结案不能异议"}
            )
        self.assertEqual(cm.exception.status_code, 409)

    def test_chinese_keys_and_english_keys_equivalent(self):
        self._confirmed_failed_receipt(task="TASK-KEYS", endpoint="戊端")
        cn = ro.create_objection(
            {"任务编号": "TASK-KEYS", "接收端": "戊端", "轮次号": "1", "异议理由": "中文键", "经办人": "周"}
        )
        self.assertTrue(cn["objection_no"].startswith("YI-"))
        self.assertEqual(cn["task_no"], "TASK-KEYS")
        self.assertEqual(cn["round_no"], 1)

        self._confirmed_failed_receipt(task="TASK-KEYS-2", endpoint="戊端")
        en = ro.create_objection(
            {"task_no": "TASK-KEYS-2", "endpoint": "戊端", "reason": "英文键", "handler": "周"}
        )
        self.assertEqual(en["status"], OBJ_PENDING_SIGN)

    def test_audit_confirmation_entry_used_by_generic_audit_action(self):
        from app.schemas import ActionPayload
        from app.services import service_for

        self._confirmed_failed_receipt(task="TASK-AUDIT", endpoint=ENDPOINT_A)
        objection = ro.create_objection(
            {"task_no": "TASK-AUDIT", "endpoint": ENDPOINT_A, "reason": "审计联动", "handler": "周"}
        )
        no = objection["objection_no"]
        ro.auditor_review(no, {"auditor": "审计员陈"})
        decision = ro.submit_correction_decision(
            no,
            {"disposition": DISPOSITION_EVIDENCE, "decider": "接手人吴", "next_handler": "经办员周"},
        )

        audit_service = service_for("audit")
        audit_entry, missing = audit_service.create_entry(
            {
                "操作时间": "2026-12-06 09:00:00",
                "操作端": "审计端",
                "操作类型": "审计日志提交确认",
                "操作对象": no,
                "操作详情": "回执更正复核",
                "操作人": "审计员陈",
                "结果": "待确认",
            }
        )
        self.assertEqual(missing, [])
        payload = ActionPayload(
            action="提交确认",
            remark=f"异议号={no}；决定号={decision['decision']['decision_no']}",
        )
        entry, message = audit_service.run_action(audit_entry["id"], "提交确认", payload)
        self.assertIn("回执更正", entry["操作详情"])
        self.assertIn(DISPOSITION_EVIDENCE, entry["结果"])
        self.assertIn("经办员周", entry["结果"])
        # 决定幂等：再次触发不产生新的状态错误。
        entry2, _ = audit_service.run_action(audit_entry["id"], "提交确认", payload)
        self.assertEqual(entry2["status"], "待确认")

    def test_router_exposes_contract_paths(self):
        paths = {route.path for route in ro.router.routes}
        for path in (
            "/api/receipt-objections",
            "/api/receipt-objections/{objection_no}",
            "/api/receipt-objections/{objection_no}/sign",
            "/api/receipt-objections/{objection_no}/review",
            "/api/receipt-objections/{objection_no}/handoff",
            "/api/receipt-objections/{objection_no}/brief",
            "/api/receipt-objections/{objection_no}/decisions",
            "/api/receipt-objections/{objection_no}/audit-confirm",
            "/api/receipt-objections/resends",
            "/api/receipt-objections/round-timeline",
            "/api/receipt-objections/evidence",
        ):
            self.assertIn(path, paths, f"缺少路由 {path}")
        alias_paths = {route.path for route in ro.alias_router.routes}
        self.assertIn("/api/callback/objections/{objection_no}/decisions", alias_paths)
        self.assertIn("/api/callback/objections", alias_paths)

    def test_audit_refs_extracted_from_audit_entry_content(self):
        # 普通业务审计日志（种子数据风格）不应被误判为异议引用。
        self.assertIsNone(
            ro.apply_audit_from_payload(
                None,
                {"操作对象": "DISP-SAFE-202601", "操作详情": "向安全审批中心派发任务", "操作人": "小陈"},
            )
        )
        # 审计日志内容本身携带异议号与处置时，提交确认钩子可直接应用决定。
        self._confirmed_failed_receipt(task="TASK-ENTRY-REF", endpoint=ENDPOINT_A)
        objection = ro.create_objection(
            {"task_no": "TASK-ENTRY-REF", "endpoint": ENDPOINT_A, "reason": "日志内容引用", "handler": "周"}
        )
        no = objection["objection_no"]
        bundle = ro.apply_audit_from_payload(
            None,
            {
                "操作对象": no,
                "操作详情": f"审计日志提交确认：异议号={no}；处置：转入补证；下一办理人：经办员周",
                "操作人": "审计员陈",
            },
        )
        self.assertIsNotNone(bundle)
        self.assertEqual(ro.get_objection(no)["status"], OBJ_EVIDENCE)
        self.assertEqual(ro.get_objection(no)["next_handler"], "经办员周")

    def test_generic_receipt_objection_service_adapter(self):
        from app.services import service_for

        self._confirmed_failed_receipt(task="TASK-GENERIC", endpoint=ENDPOINT_A)
        service = service_for("receipt_objection")
        entry, missing = service.create_entry(
            {"任务编号": "TASK-GENERIC", "接收端": ENDPOINT_A, "异议理由": "通用接口登记"}
        )
        self.assertEqual(missing, [])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["status"], OBJ_PENDING_SIGN)

        page, total = service.list_entries(keyword="TASK-GENERIC")
        self.assertGreaterEqual(total, 1)
        self.assertTrue(any(item["objection_no"] == entry["objection_no"] for item in page))

        got = service.get_entry(entry["id"])
        self.assertEqual(got["objection_no"], entry["objection_no"])

        updated, message = service.run_action(entry["id"], "签收异议", None)
        self.assertIsNotNone(updated)
        self.assertIn("签收", message)


if __name__ == "__main__":
    unittest.main()
