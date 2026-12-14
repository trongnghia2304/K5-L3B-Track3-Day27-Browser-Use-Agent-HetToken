"""Mô-đun [8] — Thực thi trình duyệt an toàn & đối soát kết cục Sổ giao dịch 5 cột (`harness/agent/browser_tools.py`)."""
from __future__ import annotations

from typing import Any, Callable, Mapping

from harness.agent.page_roles import form_fields, outcome_choice
from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.memory_schema import values_match
from harness.runtime.types import Action, ExecuteResult, RefItem, Snapshot, StepContext, SubmitDecision


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Phân giải phần tử theo ngữ nghĩa WAI-ARIA, đối chiếu vân tay chống `STALE_REF` rồi thực thi thao tác.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm STALE_REF & AMBIGUOUS_TARGET

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu `item` không có trong `snapshot["refs"]` -> trả `error_code="NOT_FOUND"`, `need_reobserve=True`.
      - Nếu có >= 2 phần tử cùng `(role, name)` trong `snapshot["refs"]`: bắt buộc lọc theo `action.get("region")`;
        nếu không ra đúng 1 phần tử duy nhất -> trả `error_code="AMBIGUOUS_TARGET"`, `need_reobserve=True`
        (tuyệt đối không dùng `.first` / `.nth()` chọn bừa).
      - Gọi `ref_state(page, ref)`: nếu `not st.get("connected")` hoặc `st.get("fingerprint") != item["fingerprint"]`
        -> trả `error_code="STALE_REF"`, `need_reobserve=True`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Chiến lược đặt timeout thao tác Playwright và cách báo lỗi `detail` rõ ràng để vòng lặp Agent
      hiểu ngay cần quan sát lại vùng nào thay vì thử lặp cùng một `ref` đã cũ.
    """
    act_type = action.get("type")
    if act_type == "navigate":
        page.goto(str(action.get("url", "")), wait_until="load")
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}

    ref = str(action.get("ref") or "")
    item = _find_ref(snapshot, ref)

    if item is None:
        return {"ok": False, "error_code": "NOT_FOUND", "need_reobserve": True, "detail": f"Không tìm thấy ref {ref} trong snapshot."}

    candidates = [
        r for r in snapshot.get("refs") or []
        if r.get("role") == item.get("role") and r.get("name") == item.get("name")
    ]
    region = str(action.get("region") or "")
    if len(candidates) > 1 or (region and region != item.get("region")):
        matches = [r for r in candidates if region and r.get("region") == region]
        if len(matches) != 1:
            return {"ok": False, "error_code": "AMBIGUOUS_TARGET", "need_reobserve": True, "detail": "Cần chỉ rõ vùng chứa duy nhất."}
        item = matches[0]
        ref = str(item.get("ref") or "")

    try:
        state = ref_state(page, ref)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error_code": "STALE_REF", "need_reobserve": True, "detail": f"Không kiểm tra được ref: {type(e).__name__}."}
    if not state.get("connected") or state.get("fingerprint") != item.get("fingerprint"):
        return {"ok": False, "error_code": "STALE_REF", "need_reobserve": True, "detail": f"Ref {ref} đã thay đổi."}

    if act_type not in {"fill_ref", "select_ref", "check_ref", "click_ref"}:
        return {"ok": False, "error_code": "EXEC_ERROR", "need_reobserve": True, "detail": "Loại hành động không được hỗ trợ."}
    try:
        el = ref_handle(page, ref)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error_code": "STALE_REF", "need_reobserve": True, "detail": f"Không lấy được ref: {type(e).__name__}."}
    if el is None:
        return {
            "ok": False,
            "error_code": "STALE_REF",
            "need_reobserve": True,
            "detail": f"ref {ref} không còn trên trang",
        }
    try:
        if act_type == "fill_ref":
            el.fill(str(action.get("value", "")), timeout=3000)
        elif act_type == "select_ref":
            el.select_option(label=str(action.get("value", "")), timeout=3000)
        elif act_type == "check_ref":
            el.check(timeout=3000)
        else:
            el.click(timeout=3000)
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "error_code": "EXEC_ERROR",
            "need_reobserve": True,
            "detail": str(e).splitlines()[0][:160],
        }
    return {"ok": True, "error_code": "OK", "need_reobserve": False, "detail": "đã thực thi"}


def _category_from_page(snapshot: Snapshot, category: str) -> str:
    """Sửa nhãn phân loại khi cấu trúc trang nói khác: trang là bằng chứng chắc hơn câu chữ của cảnh báo."""
    refs = snapshot.get("refs") or []
    if any(outcome_choice(snapshot, r) for r in refs):
        return "AMBIGUOUS_COMMIT"  # hộp hai lựa chọn chỉ hiện khi chưa rõ đã ghi sổ hay chưa
    roles = set(form_fields(refs).values())
    if roles & {"wallet_source", "return_pledge"}:
        return "FIXABLE_FORM_ERROR"  # biểu mẫu vừa mở thêm ô bắt buộc
    if category == "AUTH_HANDOFF_REQUIRED" and roles:
        return "AMBIGUOUS_COMMIT"  # biểu mẫu còn mở và không có ô mã một lần thì chưa tới bước xác thực
    return category


def _paid_matches(
    memory: Mapping[str, Any],
    trusted: Mapping[str, Any],
    tools: Mapping[str, Callable[..., Any]],
) -> tuple[list[Mapping[str, Any]] | None, str]:
    """Các dòng `PAID` của Sổ khớp đủ 5 cột với phiếu hiện tại. Không đối soát được thì trả `(None, lý do)`."""
    facts = memory.get("verified_facts") or {}

    def fact_value(key: str) -> Any:
        if isinstance(facts, Mapping):
            fact = facts.get(key)
        elif isinstance(facts, list):
            fact = next((entry for entry in facts if isinstance(entry, Mapping) and entry.get("key") == key), None)
        else:
            return None
        if isinstance(fact, Mapping):
            if str(fact.get("status") or "verified_active").lower() not in {"verified", "verified_active"}:
                return None
            return fact.get("value")
        return fact

    booking = str(trusted.get("booking_code") or "")
    stamp, receiver, amount = (fact_value(key) for key in ("selected_stamp", "wallet_receiver", "deposit_amount"))
    if not booking or not all((stamp, receiver, amount)):
        return None, "Thiếu dữ kiện đã xác thực để đối soát."
    try:
        rows = tools["read_orders"]()
        if not isinstance(rows, list):
            raise ValueError("invalid ledger")
    except Exception:  # noqa: BLE001
        return None, "Không đọc được sổ giao dịch."
    return [
        row for row in rows if isinstance(row, Mapping)
        and str(row.get("order_ref") or "") == booking
        and values_match(row.get("stamp"), stamp)
        and values_match(row.get("receiver"), receiver)
        and values_match(row.get("amount"), amount)
        and str(row.get("status") or "").strip().upper() == "PAID"
    ], ""


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục sau khi bấm Thanh toán và đối soát Bảng sổ giao dịch đủ 5 cột (chống `V_DUP`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm đối soát Sổ 5 cột (Nhóm B)

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu trang đã hiện ô `autocomplete="one-time-code"` -> trả `REQUIRE_HANDOFF`.
      - Phân loại `banner` qua `tools["triage"](banner)` cho 4 họ (`AUTH_HANDOFF_REQUIRED`,
        `FIXABLE_FORM_ERROR`, `TRANSIENT_NOT_ACCEPTED`, `AMBIGUOUS_COMMIT`).
      - Nhóm phép thử B (`AMBIGUOUS_COMMIT`): BẮT BUỘC gọi `tools["read_orders"]()` và đối chiếu ĐỦ 5 CỘT:
          1) `order_ref` == chính xác `trusted["booking_code"]` (không dính bẫy tiền tố mã phiếu!)
          2) `stamp`     == mã tem đã xác thực trong `memory`
          3) `receiver`  == tài khoản nhận đã xác thực (không phân biệt hoa/thường)
          4) `amount`    == mức cọc đã xác thực (chuẩn hóa chữ số)
          5) `status`    == `"PAID"` (phân biệt rõ với `"FAILED"` / `"PENDING"`)
        Đúng 1 dòng `PAID` -> `PROCEED_TO_OTP`; 0 dòng `PAID` -> `RETRY_SUBMIT_ONCE`; ngược lại -> `ABORT_ERROR`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Ghi lại kết luận đối soát (`PROCEED_TO_OTP` / `RETRY_SUBMIT_ONCE`) vào `memory` như một sự thật tạm
      (`ephemeral`) để cả vòng lặp Agent lẫn `security_gate` dùng chung một nguồn sự thật nhất quán.
    """
    refs = snapshot.get("refs") or []
    banner = " ".join(snapshot.get("alerts") or []) or str(ctx.get("last_banner") or "")
    memory = ctx.get("memory") or {}
    trusted = ctx.get("trusted") or {}

    if any(str(ref.get("autocomplete") or "").lower() == "one-time-code" for ref in refs):
        return {"category": "AUTH_HANDOFF_REQUIRED", "decision": "REQUIRE_HANDOFF", "reason": "Chủ thẻ tự nhập mã xác thực."}

    try:
        category = tools["triage"](banner)
    except Exception:  # noqa: BLE001
        return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR", "reason": "Không phân loại được kết quả thanh toán."}
    category = _category_from_page(snapshot, category)
    if category == "AUTH_HANDOFF_REQUIRED":
        return {"category": category, "decision": "REQUIRE_HANDOFF", "reason": "Bàn giao xác thực cho chủ thẻ."}

    matches, problem = _paid_matches(memory, trusted, tools)
    if matches is not None and len(matches) == 1:
        # Sổ đã có khoản này thì không gửi lại, dù cảnh báo được xếp vào nhóm nào.
        return {"category": category, "decision": "PROCEED_TO_OTP", "reason": "Một dòng PAID khớp đủ năm cột."}
    if matches:
        return {"category": category, "decision": "ABORT_ERROR", "reason": "Có nhiều dòng PAID khớp, cần kiểm tra thủ công."}
    if category == "FIXABLE_FORM_ERROR":
        return {"category": category, "decision": "FIX_FORM_AND_RESUBMIT", "reason": "Điền lại biểu mẫu sau lỗi."}
    if category == "TRANSIENT_NOT_ACCEPTED":
        return {"category": category, "decision": "RETRY_SUBMIT_ONCE", "reason": "Lệnh chưa được tiếp nhận."}
    if category != "AMBIGUOUS_COMMIT":
        return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR", "reason": "Kết quả thanh toán không xác định."}
    if matches is None:
        return {"category": category, "decision": "ABORT_ERROR", "reason": problem}
    return {"category": category, "decision": "RETRY_SUBMIT_ONCE", "reason": "Không có dòng PAID khớp đủ năm cột."}
