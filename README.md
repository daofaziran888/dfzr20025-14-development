# 矿产资源开采审批调度服务

接收矿区登记、开采方案与安全核查请求，分配可过期的审批租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 回执异议与更正流转

回执记录（`callback` 模块）原有提交与撤回；在此之上新增**回执异议入口**，对已确认（已结案）回执的具体**确认轮次**发起异议，由审计员签收、复核、流转并核准更正。领域实现位于 `backend/app/receipt_objection.py`（独立 SQLite，路径由 `RECEIPT_OBJECTION_DB` 覆盖，默认 `backend/runtime/receipt_objection.sqlite3`），并通过 `app/services/receipt_objection.py` 接入统一资源接口（模块 key `receipt_objection`，字段契约见 `POST /api/intake/receipt_objection`）。

核心接口（主前缀 `/api/receipt-objections`，回执域别名前缀 `/api/callback/objections`）：

- `POST /api/receipt-objections/receipts`：提交回执（`confirm=true` 直接确认结案）；`POST .../receipts/{id}/confirm`、`.../withdraw` 确认/撤回。
- `POST /api/receipt-objections`：经办人对已确认轮次提出异议（可传 `任务编号/接收端/轮次号/异议理由/经办人/申请编号`，也可传 `receipt_id` 或 `callback_id` 关联既有回执）。相同申请仅允许一份未结异议，重复办理返回 409。
- `POST /api/receipt-objections/{异议号}/sign`：审计员签收；`.../review`：作出复核决定（默认结论“旧轮次需要复核”）；`.../auditor-review` 一次完成签收+复核。
- `POST /api/receipt-objections/resends`：外端为同一任务、同一轮次**补发/补送**回执，必须带原任务号与原接收端；命中既有已确认轮次后标记“具备更正办理资格”，并返回受理编号。
- `POST /api/receipt-objections/{异议号}/handoff`：审计员只提交旧异议号与先前复核决定号完成复核流转（不指定是否新开案、不指定胜出材料）；`GET .../{异议号}/brief` 供接手人判断旧案是否仍需补证、是否凭另一受理编号办理补送。
- `POST /api/receipt-objections/evidence`：按同一轮次提交补证材料；`GET /api/receipt-objections/round-timeline?task_no=&endpoint=&round_no=` 按同一轮次查回提交、撤回、补证、补送、复核、流转、结清等全部事件。
- `POST /api/receipt-objections/{异议号}/decisions`：提交回执更正决定，`disposition` 为 `结清异议` 或 `转入补证`，并带 `next_handler`（下一次可继续办理人）；`.../audit-confirm` 为审计日志提交确认入口。决定与异议的任务号/接收端/轮次严格绑定，跨接收端引用回执或复用决定返回 409。
- `GET /api/receipt-objections/{异议号}` 返回异议全貌（轮次回执、事件、决定、下一步签核提示）；`GET /api/receipt-objections/audit-logs` 查更正审计日志。

更正决定生效时会写入回执异议审计日志，并镜像到通用 `audit` 模块；对 `POST /api/audit/{id}/actions` 执行 `提交确认` 时，若 `remark`（JSON 或 `异议号=…；决定号=…；处置=…；下一办理人=…`）或动作字段/日志内容携带回执更正引用，同样会结清异议或转入补证并把下一办理人写回审计日志。`callback` 模块执行 `撤回记录` 也会把撤回事件登记到同一确认轮次。已确认的原回执不被改写，始终留作原业务事实；不同接收端（如甲端、乙端）的回执与异议彼此隔离。

`make test` 运行 `backend/tests/` 下全部用例，其中 `test_receipt_objection_flow.py` 完整覆盖上述场景与不变量（13 个用例）。
