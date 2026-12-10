# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case()` trong [`src/student_agent/workflow.py`](src/student_agent/workflow.py). Workflow chỉ
dùng luật và chạy tất định (không gọi LLM). Mọi kết luận đều lấy từ evidence MCP và nội dung `get_policy`.

## 1. System overview

```text
inputs/<case_id>.json
      │  (CLI ghi case_received)
      ▼
Coordinator ── classify_intent(message) → chỉ dùng để chọn specialist, không coi là sự thật
      │
      ├─task_assigned→ order-agent    get_order (+ get_order_items) ─┐
      │        nếu found=false ─────────────────────────────────────► insufficient_evidence
      │        nếu order_status ∈ {canceled, unavailable}:
      ├─task_assigned→ refund-agent   get_refunds                     │
      ├─task_assigned→ payment-agent  get_payments                    │  mỗi lần dùng evidence:
      │        nếu đơn còn sống và khiếu nại về tiền:                  │  tool_result_consumed
      ├─task_assigned→ payment-agent  get_payments                    │  rồi handoff(code) về coordinator
      │        nếu khiếu nại về giao hàng:                            │
      ├─task_assigned→ shipment-agent get_shipment                    │
      ├─task_assigned→ policy-agent   get_policy(topic)  (+ policy_decided)
      ▼
Coordinator ghép Draft → build_output() → task_assigned → Verifier (không gọi tool)
      │                                                       │
      │        PASS: giữ output; FAIL: hạ cấp thành insufficient_evidence / needs_investigation
      ▼                                                       ▼
outputs/<case_id>.json                          trace: verification_completed
      (CLI ghi case_finalized; mọi MCP call đi qua ResilientGateway → day24 mock-server → audit.jsonl)
```

Coordinator định tuyến theo **evidence trước, lời khách sau**. `order_status` của `get_order` quyết định nhánh
canceled/unavailable. Lời khách chỉ dùng để chọn giữa nhánh thanh toán và nhánh giao hàng khi đơn đã giao. Nếu
không nhận ra intent, coordinator kiểm tiền trước, rồi kiểm giao hàng.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input), handoff code của specialist | Đọc intent, chọn specialist, áp bảng quyết định `primary_issue`, ghép output. **Không gọi tool** | `task_assigned(target, decision_code)`; `Draft` gửi cho verifier |
| Order/item (`order-agent`) | `order_id` từ `referenced_order_ids` | `get_order`, `get_order_items`. Báo đơn có tồn tại không, `order_status`, item, seller, `shipping_limit_date` | `handoff`: `ORDER_<STATUS>`, `ORDER_NOT_FOUND`, `ORDER_UNREACHABLE`, `ITEMS_EMPTY` |
| Payment (`payment-agent`) | `order_id`, evidence item (nếu có) | `get_payments`. Tính tổng capture, tìm capture trùng (cùng `authorization_id` và cùng số tiền), so với Σ(price + freight) | `DUPLICATE_CAPTURE`, `OVERCHARGE`, `SPLIT_VALID`, `SINGLE_VALID`, `NO_CAPTURE`, `CAPTURED`, `PAYMENTS_UNREACHABLE` |
| Refund (`refund-agent`) | `order_id`, `received_at` | `get_refunds`. Trạng thái hoàn tiền; pending thì so `expected_by` với `received_at` | `REFUND_FAILED`, `REFUND_PENDING_WITHIN_SLA`, `REFUND_PENDING_OVERDUE`, `NO_REFUND` |
| Shipment (`shipment-agent`) | `order_id`, evidence order và item | `get_shipment`. Trễ theo **ngày lịch** (`delivered_at` so với `estimated_delivery_date`); bàn giao so theo **ngày và giờ** (`handed_to_carrier_at` so với `shipping_limit_date` muộn nhất); phát hiện xung đột order ↔ shipment | `LATE_SELLER_HANDOVER`, `LATE_IN_TRANSIT`, `ON_TIME`, `NOT_DELIVERED`, `SHIPMENT_NOT_FOUND` |
| Policy (`policy-agent`) | topic do coordinator chọn | Chỉ gọi `get_policy(topic)` với topic `refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources` | `policy_decided(decision_code, evidence_refs)` + `handoff POLICY_<TOPIC>` |
| Verifier | output nháp + danh sách ref đã nhận trong case | Kiểm các invariant ở mục 6. **Không gọi tool**, không sửa kết luận cho đẹp | `verification_completed`: `PASS` hoặc `DOWNGRADED_<LÝ_DO>` |

Quyền gọi tool là cố định trong code: mỗi hàm specialist chỉ gọi tool thuộc miền của mình qua `ctx.fetch(agent, tool)`.
Không agent nào gọi `get_seller`, `get_customer` hay `get_product`, vì các tool này không thay đổi kết luận
(tránh gọi thừa, và với đơn `unavailable` có `items: []` thì không có id thật để gọi).

## 3. Giao tiếp giữa các agent

- **Envelope**: specialist là hàm `async` nhận `CaseContext` (gồm `case_id`, gateway, trace, danh sách ref đã nhận
  và đã trích) cùng tham số miền (`order_id`, evidence cần thiết). Specialist trả về dict
  `{evidence, finding, ...fact đã tính}`. Coordinator chỉ đọc `finding` và các fact, không đọc lại dữ liệu thô của miền khác.
- **Correlation**: mọi lời gọi MCP và mọi trace event đều mang đúng `case_id` của case. `CaseContext` sinh mới cho
  từng case, và CLI gọi `gateway.forget_case(case_id)` sau mỗi case, nên evidence không bao giờ dùng chéo case.
- **Điều kiện handoff**: specialist luôn `handoff` về coordinator đúng một lần cho mỗi task, kể cả khi lỗi (mã
  `*_UNREACHABLE`). Coordinator chỉ giao task tiếp khi task trước đã có evidence cần cho bước sau. Ví dụ không gọi
  policy khi chưa có finding; không gọi payment khi đơn không tồn tại.
- **Không vòng lặp, có timeout**: luồng là một DAG cố định, tối đa khoảng 7 task mỗi case, không có bước gọi lại agent
  trước đó. Timeout và retry nằm ở `ResilientGateway` (60 s mỗi call, 3 lần thử). Agent không tự retry.
- **Trace**: chỉ ghi sự kiện quan sát được (`task_assigned`, `tool_result_consumed`, `handoff`, `policy_decided`,
  `verification_completed`), decision code và attribute `intent`. Không ghi lời khách, prompt hay lập luận.

## 4. Evidence lifecycle

1. `ctx.fetch()` gọi `gateway.try_call(tool, case_id=..., **args)`. `EvidenceGateway` đã kiểm envelope
   `day24-mcp-evidence-v1` theo JSON Schema; response sai contract sẽ thành `GatewayError(invalid_response)`.
2. Khi nhận evidence, ref được thêm vào `ctx.received` và ghi ngay `tool_result_consumed(actor=agent, tool_name,
   evidence_refs=[ref])`.
3. `data.found = false` vẫn là evidence hợp lệ (bằng chứng của sự vắng mặt) và được trích dẫn khi kết luận
   `insufficient_evidence`.
4. Coordinator chỉ `ctx.cite()` những evidence **thật sự hỗ trợ kết luận**, theo bảng của GUIDE. Ví dụ:
   canceled → order + payments + policy `refund`; trễ → order + items + shipment + policy `late_delivery`
   (+ `data_sources` nếu có xung đột); trùng capture → order + payments + policy `payments`. Evidence đã nhận nhưng
   không dùng (ví dụ `get_refunds` rỗng trong case canceled) không được trích, để giữ precision.
5. Không bao giờ tạo, sửa hay chép ref. Verifier kiểm mọi ref trong output đều nằm trong `ctx.received` của chính case đó.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Agent dùng `try_call`: hết retry thì specialist trả `*_UNREACHABLE`, coordinator hạ cấp case thành `insufficient_evidence` / `needs_investigation`, confidence 0,2, hoàn 0, chỉ trích evidence đã nhận | `handoff` `ORDER_UNREACHABLE` / `PAYMENTS_UNREACHABLE` / …; cause `*_UNREACHABLE` |
| Not found | Không: cache âm theo idempotency key | Entity không tồn tại trả `found=false` (không phải lỗi) → `insufficient_evidence`, trích ref vắng mặt | `handoff ORDER_NOT_FOUND`, `verification_completed PASS` |
| Response sai evidence contract | Không | `try_call` trả `ok=False` → hạ cấp như trên, không dùng dữ liệu đó | `handoff *_UNREACHABLE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc. Bản nộp không dùng LLM: `classify_intent` là luật thuần | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict | Không retry (dữ liệu không đổi) | shipment-agent phát hiện lệch giữa `order.*` và `shipment.*` (`delivered_at`, `handed_to_carrier_at`, `estimated_delivery_date`). policy-agent hỏi `get_policy("data_sources")` và dùng nguồn được tin (shipment). Ghi `data_conflicts` với `selected_source = shipment`, `resolution_code = CARRIER_TRACKING_AUTHORITATIVE`; confidence giảm từ 0,95 xuống 0,85. Policy không lấy được thì ghi `selected_source = null`, `UNRESOLVED_POLICY_UNREACHABLE` | `policy_decided CARRIER_TRACKING_AUTHORITATIVE` |
| Invalid specialist result | Không | Verifier phát hiện vi phạm invariant (mục 6) → bỏ kết luận nháp, thay bằng `insufficient_evidence` / `needs_investigation`, confidence 0,2, giữ ref đã thật sự nhận | `verification_completed DOWNGRADED_<INVARIANT>` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry có giới hạn và idempotent. Evidence bị thiếu không bao giờ được thay bằng dữ liệu phỏng đoán.

### Bảng quyết định `primary_issue` (coordinator)

| Điều kiện trên evidence | `primary_issue` | Status | Tiền hoàn (theo policy) | Bên chịu trách nhiệm |
| --- | --- | --- | --- | --- |
| `get_order.found = false` | `insufficient_evidence` | needs_investigation | 0 | unknown |
| canceled/unavailable + refund `failed` | `refund_failed` | action_required | `refund.amount`, entity = `refund_id` | payment_provider |
| canceled/unavailable + refund `pending`, `received_at ≤ expected_by` | `refund_pending` | no_action | 0 | payment_provider |
| canceled + không có refund + có capture | `canceled_order_paid` | action_required | Σ capture, entity = `order_id` | platform |
| unavailable + không có refund + có capture | `unavailable_order_paid` | action_required | Σ capture, entity = `order_id` | platform (seller nếu item có seller) |
| có 2 capture cùng `authorization_id` và cùng số tiền | `duplicate_charge` | action_required | giá trị capture trùng, entity = `payment_reference` của capture trùng | payment_provider |
| Σ capture > Σ(price + freight) + 0,01 | `payment_mismatch` | action_required | chênh lệch, entity = `payment_reference` | platform |
| nhiều capture, Σ capture = Σ(price + freight) | `valid_split_payment` | no_action | 0 | — |
| ngày `shipment.delivered_at` > ngày `estimated_delivery_date`, `handed_to_carrier_at` > max `shipping_limit_date` | `late_delivery_seller` | action_required | Σ freight, entity = `order_id` | seller (các seller quá hạn) |
| trễ như trên nhưng bàn giao đúng hạn | `late_delivery_logistics` | action_required | Σ freight, entity = `order_id` | logistics_provider (`carrier_id`) |
| khách báo trễ / không nhận được nhưng evidence là giao đúng hạn | `unsupported_claim` | no_action | 0 | — |

## 6. Verification invariants

Hàm `verify()` chạy trên output đã đúng schema, trước khi trả về CLI:

1. **Schema**: `build_output()` chỉ sinh field của `l3a-output-v2`; CLI validate lại bằng JSON Schema trước khi ghi file.
2. **Entity scope**: mọi entity lấy từ evidence của chính case (`order_id` trong input, item/seller từ `get_order_items`,
   payment reference từ `get_payments`/`get_refunds`, shipment id từ `get_shipment`). Seller được nêu là bên chịu
   trách nhiệm phải nằm trong `affected_entities.seller_ids` (`SELLER_NOT_IN_EVIDENCE`).
3. **Evidence ownership**: mọi ref trong output thuộc `ctx.received` của case (`REF_NOT_RECEIVED_IN_CASE`); output phải
   có ít nhất một ref (`NO_EVIDENCE_CITED`).
4. **Claim linkage**: mỗi ref được trích đều đã có `tool_result_consumed` (ghi ngay lúc fetch); ref của policy còn có
   thêm `policy_decided`.
5. **Money totals**: Σ `refund_lines.amount_brl` = `recommended_refund_brl` (làm tròn 2 chữ số,
   `REFUND_LINES_SUM_MISMATCH`).
6. **Responsibility/action consistency**: `no_action` không có tiền hoàn (`NO_ACTION_WITH_REFUND`); `action_required`
   phải có ít nhất một hành động (`ACTION_REQUIRED_WITHOUT_ACTION`); hành động không trùng (`DUPLICATE_ACTIONS`).
7. **Confidence bounds**: `confidence` ∈ [0, 1]; `insufficient_evidence` phải có confidence ≤ 0,5 và tiền hoàn = 0
   (`INSUFFICIENT_EVIDENCE_TOO_CONFIDENT`). Thang confidence: 0,95 rule rõ ràng; 0,9 evidence bác lời khách; 0,85 có xung
   đột nguồn; 0,3 đơn không tồn tại; 0,2 thiếu evidence do lỗi gateway hoặc verifier hạ cấp.

## 7. Reproducibility

- **Model/config**: không dùng LLM (`LLM_PROVIDER` để trống). Workflow tất định: cùng evidence thì ra cùng output.
- **Dependencies**: theo `pyproject.toml` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema>=4.25,<5`, `python-dotenv>=1.1,<2`);
  Python 3.12.6 trên Windows 11, cài bằng `python -m pip install -e ".[dev]"`.
- **Concurrency**: CLI chạy tuần tự 100 case; trong mỗi case các lời gọi cũng tuần tự (1 request đang chạy).
  Khoảng 370 MCP request cho mỗi lần chạy, dưới 30 giây ở fault 0, khoảng 75 giây ở fault 0,2 (theo cột `at` của runs.csv).
- **Random seed**: workflow không dùng số ngẫu nhiên; chỉ jitter backoff của `ResilientGateway` và lỗi tiêm của server
  là ngẫu nhiên.
- **Dữ liệu**: `day26-cases-v2.zip` (SHA-256 kiểm trong script), Olist từ Kaggle, `day24 build-world` kiểm mã băm.
- **Lệnh**:
  ```sh
  day24 mock-server                 # terminal riêng; thí nghiệm: --fault-rate 0.05 / 0.2
  day24 run --note "final"
  day24 validate
  day24 package
  day24 verify --mssv 2A202603751
  ```
- **Bí mật**: `MCP_API_KEY` chỉ nằm trong `.env` (đã bị `.gitignore` chặn), không ghi vào repo hay báo cáo.
