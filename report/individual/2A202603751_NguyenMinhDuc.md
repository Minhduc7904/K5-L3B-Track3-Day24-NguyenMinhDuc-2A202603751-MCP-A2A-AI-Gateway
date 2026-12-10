# Báo cáo Day 24 · Track 3 · Nguyễn Minh Đức · 2A202603751

Fork: https://github.com/Minhduc7904/K5-L3B-Track3-Day24-NguyenMinhDuc-2A202603751-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `fb1d014` ("Du doan thi nghiem + solve_case multi-agent"), tạo trước lần chạy `fault=0` đầu tiên (runs.csv: `2026-12-10T10:01:18Z`).

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm; luồng của `solve_case` tất định nên `requests` = `server_calls` = 370 như lần `dev` cuối (`workflow_sha` fb246b512a06), không có gì để retry. |
| `fault=0.05` | ≈ 19 (khoảng 10–30) | 0 | Server lỗi độc lập với xác suất p = 0,05 mỗi lời gọi (`random() < fault_rate`). Kỳ vọng retry ≈ 370 × (p + p²) ≈ 19. Một request chỉ thất bại hẳn khi cả 3 lần đều lỗi: p³ = 1,25·10⁻⁴ → kỳ vọng 0,05 failure cho cả lần chạy → 0 fallback. |
| `fault=0.2` | ≈ 89 (khoảng 70–110) | 0 fallback của CLI; ≈ 3 case bị hạ cấp | Retry ≈ 370 × (0,2 + 0,04) ≈ 89; `server_calls` ≈ 370 × (1 + 0,2 + 0,04) ≈ 459. Xác suất một request thất bại hẳn p³ = 0,008 → ≈ 3 `failures`. Vì agent dùng `gateway.try_call`, lỗi không thành `GatewayError` lên CLI nên cột `fallback_cases` vẫn 0; thay vào đó khoảng 3 case bị agent tự hạ cấp thành `insufficient_evidence` / `needs_investigation` (confidence 0,2). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng hoàn toàn (0 retry, 0 fallback, `requests` = `server_calls` = 370).
- `fault=0.05`: đúng. Dự đoán ≈ 19 retry, đo được 19 retry; 0 failure, 0 fallback.
- `fault=0.2`: số retry đo được (104) cao hơn dự đoán (≈ 89) khoảng 17 %, và số request thất bại hẳn là 5 thay vì ≈ 3.
  Cơ chế: lỗi tiêm là Bernoulli độc lập (`random() < 0.2` trong server), nên với 363 request thì độ lệch chuẩn
  của số retry khoảng √(363 × 0,24 × 0,76) ≈ 8; 104 lệch khoảng 1,8σ, vẫn là dao động ngẫu nhiên chứ không phải
  cơ chế mới. Số failure theo phân phối Poisson với trung bình ≈ 2,9; ra 5 là chuyện bình thường (xác suất ≈ 17 %).
  Dự đoán "`fallback_cases` = 0 của CLI, nhưng có case bị hạ cấp" là đúng: CLI báo 0 fallback, còn 5 case bị agent hoặc
  verifier hạ cấp thành `insufficient_evidence` (mục 1). Một điểm tôi không dự đoán: `requests` giảm từ 370 xuống
  363, vì khi một specialist không lấy được evidence thì coordinator dừng nhánh đó và không gọi tiếp `get_policy` / tool sau.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `fb246b512a06` | 370 | 370 | 0 | 0 | 0 |
| `fault=0.05` | `fb246b512a06` | 370 | 389 | 19 | 0 | 0 |
| `fault=0.2` | `fb246b512a06` | 363 | 467 | 104 | 5 | 0 |
| `final` (fault 0, lần chạy được chấm) | `fb246b512a06` | 370 | 370 | 0 | 0 | 0 |

Ngoài `runs.csv`, tôi đếm thêm số case bị agent tự hạ cấp (confidence 0,2, đọc ngay từ `outputs/` sau mỗi lần chạy):
`fault=0`: 0 case; `fault=0.05`: 0 case; `fault=0.2`: 5 case (`L3A_MOCK_008`, `027`, `030`, `046`, `096`).

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, 19 retry che hết 19 lỗi 503: 0 failure, 0 case bị hạ cấp,
  và output giống hệt lần `fault=0`. Ở `fault=0.2`, 104 retry che được 104 trên 109 lần lỗi (≈ 95 %); 5 request
  lỗi cả 3 lần (xác suất 0,2³ = 0,8 % mỗi request) thành `failures.transient = 5`. Vậy với `RetryPolicy(max_attempts=3)`,
  retry che kín ở fault 0,05; từ fault 0,2 bắt đầu có case mất evidence.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời gọi logic của agent;
  `server_calls` đếm mỗi lần thật sự gửi tới server, kể cả lần retry. Do không có cache hit (mỗi `(case_id, tool, args)`
  chỉ được gọi một lần), `server_calls` = `requests` + `retries`: fault 0,05 là 389 = 370 + 19 (+5,1 %); fault 0,2 là
  467 = 363 + 104 (+28,7 %). Ở fault 0 hai số bằng nhau (370).
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? Cột `fallback_cases` = 0 vì
  agent gọi `gateway.try_call` chứ không để `GatewayError` lên CLI. 5 case bị hạ cấp: `L3A_MOCK_027` và `096`
  (`get_order` lỗi 3 lần → không có evidence nào → verifier báo `DOWNGRADED_NO_EVIDENCE_CITED`), `008`, `030`
  (`get_order_items`/`get_payments` lỗi → `PAYMENTS_OR_ITEMS_UNREACHABLE`), `046` (`SHIPMENT_OR_ITEMS_UNREACHABLE`).
  Cả 5 thành `insufficient_evidence` / `needs_investigation`, confidence 0,2, hoàn 0 BRL. Ở lần `fault=0` các case này
  là `insufficient_evidence` (027), `duplicate_charge` (030, 096), `payment_mismatch` (008), `late_delivery_seller` (046).
  Như vậy ở fault 0,2 có 4/100 case mất kết luận đúng (027 vẫn đúng nhãn nhưng không còn ref nào để trích dẫn).
  Hệ thống không đoán số tiền khi thiếu evidence. Vì vậy lần chạy được chấm là `final` ở fault 0.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Tóm tắt: trong 11 kịch bản, hệ naive crash ở 8, hệ resilient không crash ở kịch bản nào (8 OK, 3 FALLBACK có kiểm soát).



- **`server_503_twice`**: naive crash ngay ở lời gọi đầu (1 call, `RuntimeError ... 503`). Resilient thắng với 4 call,
  2 retry: `classify()` xếp lỗi chứa marker 503 (`TRANSIENT_MARKERS`) vào `ErrorKind.TRANSIENT`, `_call_with_retry`
  thử lại tối đa `RetryPolicy.max_attempts = 3` lần với backoff `0,5 × 2^(n-1)` giây ± 25 % jitter, nên lần thứ 3 thành công.
- **`duplicate_calls`**: naive gửi 5 call lên server cho cùng một evidence; resilient chỉ gửi 2 call, 3 lần còn lại được
  dedup. Cơ chế: `idempotency_key(case_id, tool, args)` cùng cache `_results` (cache hit) và `_inflight` (các lời gọi
  đồng thời cùng key chờ chung một future), nên server không bị gọi trùng và agent nhận lại đúng cùng một `evidence_ref`.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**`L3A_MOCK_007`**. Khách nói: "I paid for order 17730abf… and never heard back."

- Coordinator xếp intent `payment`, giao `LOOKUP_ORDER` cho order-agent.
- order-agent gọi `get_order` và nhận `ev_MOCK_95VlQDIOkicA2UsF4f7uSAe4FcdDmLiC` với `data.found = false`, warning
  "entity not found in source system". order-agent bàn giao `ORDER_NOT_FOUND`.
- Coordinator không giao tiếp cho payment-agent: đơn không tồn tại thì mọi tool khác cũng chỉ trả `found=false`,
  nên không có gì để kiểm chứng câu "I paid".
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,3, hoàn 0 BRL, hành động
  `ESCALATE_TO_MANUAL_REVIEW` và `REQUEST_CUSTOMER_DETAILS`. Chỉ trích dẫn ref `found=false` làm bằng chứng của sự vắng mặt.
  Verifier: `PASS`.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần evidence *nói ngược* lời khách (ví dụ đơn đã giao đúng
  hạn). Ở đây không có evidence nào về đơn, nên chỉ có thể kết luận là thiếu evidence.

### 3.2 Một case có `data_conflicts`

**`L3A_MOCK_021`**. Khách nói: "Order be8e8221… arrived 22 days late. I want compensation."

- order-agent gọi `get_order` (`ev_MOCK_0YKpQTc-rL7670fPiZI71phgiOR-iDF-`): `order_delivered_customer_date` =
  2018-01-08 17:35:24, `order_estimated_delivery_date` = 2017-12-18. Gọi tiếp `get_order_items`
  (`ev_MOCK_McH4ze57oPcg0wjZjarvxL7ZJbPuVHLc`): `shipping_limit_date` muộn nhất = 2017-12-04 03:31, freight 14,10.
- shipment-agent gọi `get_shipment` (`ev_MOCK_UyAr_uymHszsN1GsfGk__tlmSz6Kd5PL`): `delivered_at` = 2018-01-09
  19:35:24, `handed_to_carrier_at` = 2017-11-29 18:59. Hai nguồn lệch nhau về ngày giao (01-08 so với 01-09).
- policy-agent gọi `get_policy("data_sources")` (`ev_MOCK_8fP1kY7hROFSn4LRQDs5MUg9DYDxe_pE`): "Carrier tracking
  (shipment) is authoritative". Ghi `data_conflicts = [{field: delivered_at, sources: [order, shipment],
  selected_source: shipment, resolution_code: CARRIER_TRACKING_AUTHORITATIVE}]`.
- Theo ngày lịch của shipment, đơn giao trễ 22 ngày (01-09 so với 12-18); lời khách nói đúng con số này. Bàn giao
  11-29 18:59 sớm hơn hạn 12-04 03:31, nên lỗi không thuộc seller.
- policy-agent gọi `get_policy("late_delivery")` (`ev_MOCK_05wtjAb1VnrUZeHigD7rDP-OknB3pmaU`): hoàn toàn bộ freight.
- Kết luận: `late_delivery_logistics`, `action_required`, hoàn 14,10 BRL (một dòng, `entity_id` = order_id), bên chịu
  trách nhiệm `logistics_provider` `carrier_loggi`. Confidence 0,85 (không phải 0,95) vì có xung đột nguồn. Ở case này,
  chọn nguồn nào thì kết luận "trễ" vẫn giữ nguyên, nhưng số ngày trễ đổi từ 21 thành 22.

### 3.3 Một case bạn làm sai hoặc không chắc

**`L3A_MOCK_005`** (không chắc phần bên chịu trách nhiệm). Khách nói: "item out of stock and I was charged anyway."

- order-agent: `get_order` (`ev_MOCK_D8cHfoHHqEDmsH17FoYGmJeq9Q0LF1MN`) cho `order_status = unavailable`;
  `get_order_items` (`ev_MOCK_admPIUwwt7E0tZ5KUossaBSup_yxy3UU`) cho `items: []`.
- refund-agent: `get_refunds` không có refund nào (`NO_REFUND`).
- payment-agent: `get_payments` (`ev_MOCK_WFlyHvPVoYhFYnnEdLUwl9vjbDgPW3cR`) cho một lần capture 245,66 BRL.
- policy-agent: `get_policy("refund")` (`ev_MOCK_KRW1Dl9qD0rBzGecTWpA_0IouBE0PRWM`): "Refund the full amount captured",
  `refund_line_entity = order_id`.
- Kết luận: `unavailable_order_paid`, hoàn 245,66 BRL theo order_id, confidence 0,95. Nhãn và số tiền tôi chắc vì đi
  thẳng từ evidence và policy.
- Phần không chắc: **bên chịu trách nhiệm**. Hàng hết thường là lỗi seller, nhưng `items: []` nên không có `seller_id`.
  GUIDE yêu cầu không gọi `get_seller` với id đoán. Tôi chọn `platform` (bên đã thu tiền và phải hoàn), không chọn
  `seller` với `party_id = null`, vì verifier của tôi chặn trường hợp seller không có trong `affected_entities`.
  Nếu đáp án là `seller`, 9 case `unavailable_order_paid` sẽ mất điểm phần trách nhiệm.
- Hướng sửa: hỏi coach hoặc thêm một topic policy về trách nhiệm khi hàng hết. Khi có luật rõ, chỉ cần đổi một dòng
  trong `_canceled_or_unavailable`. Tôi cũng chưa chắc với `payment_mismatch`: hiện tôi quy cho `platform`, chưa quy cho
  `payment_provider`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Mỗi case chỉ có đúng một bất thường được tiêm (ví dụ chỉ trùng capture, không vừa trùng vừa trễ). Vì vậy luật "một `primary_issue` mỗi case" và ngưỡng ±0,01 BRL đạt kết quả tốt trên 100 case mô phỏng. Không suy ra được rằng hệ sẽ đúng trên dữ liệu thật có nhiều lỗi chồng nhau hoặc dữ liệu thiếu field. |
| Lời khiếu nại sinh từ mẫu câu | `classify_intent` dùng từ khoá tiếng Anh và đủ để định tuyến cả 100 case vì chỉ có khoảng 20 mẫu câu. Với tin nhắn thật (tiếng Việt/Bồ Đào Nha, viết tắt, nhiều ý) bộ định tuyến sẽ sai nhiều hơn. Phần kết luận ít bị ảnh hưởng vì luôn lấy từ evidence, nhưng có thể gọi sai specialist. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, tức thời, độ trễ gần 0. Vì vậy 3 lần retry che được 100 % lỗi ở fault 0,05 và ≈ 95 % ở fault 0,2. Lỗi thật thường dồn cục (outage vài phút), lúc đó cả 3 lần retry cùng hỏng và số case bị hạ cấp sẽ cao hơn nhiều so với 5/100 đo được. |
| Chấm bằng scorer so với đáp án có sẵn | Scorer chấm theo đáp án cố định của khoá học, không đánh giá như nhân viên CSKH. Những lựa chọn diễn giải như bên chịu trách nhiệm của case `unavailable_order_paid` hay mã `resolution_actions` có thể đúng nghiệp vụ mà vẫn lệch đáp án. Điểm cao không có nghĩa là khách hàng thật hài lòng. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **AI**: Claude Code (model Claude Opus) hỗ trợ đọc đề, viết bản đầu của `src/student_agent/workflow.py`,
  `ARCHITECTURE.md` và soạn báo cáo này. Tôi đã kiểm lại từng luật nghiệp vụ, đối chiếu output với evidence
  của các case trong mục 3, và tự chạy toàn bộ lệnh `day24 run/validate/simulate/package/verify`. Mọi số đo lấy từ
  `results/runs.csv` và output của các lệnh đó.
- **Tài liệu**: README, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `RUBRIC.md`, `RULES.md`, các
  schema trong `contracts/`, và nội dung `get_policy` của 5 topic.
- **Người trao đổi**: không trao đổi với bạn học về code hay số đo.

## 6. Bonus (nếu làm)

Không làm phần bonus.
