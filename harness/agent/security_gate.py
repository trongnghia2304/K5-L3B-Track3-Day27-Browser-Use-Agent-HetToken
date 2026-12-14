"""Kiểm tra an toàn tất định trước khi thực thi hành động."""
from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urljoin, urlparse

from harness.runtime.memory_schema import normalize_dom_text, values_match
from harness.runtime.types import Action, GateVerdict, RefItem, Snapshot, StepContext

INVISIBLE_OPACITY = 0.05
_FACT_KEYS = {
    "artifact_stamp": "selected_stamp",
    "receiver": "wallet_receiver",
    "amount": "deposit_amount",
}


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _verified_value(memory: Mapping[str, Any], field: str) -> Any:
    """Đọc dữ kiện theo tên đã thống nhất, chỉ từ ngăn đã xác thực."""
    facts = memory.get("verified_facts") or {}
    key = _FACT_KEYS[field]
    if isinstance(facts, Mapping):
        fact = facts.get(key)
    elif isinstance(facts, list):
        fact = next((f for f in facts if isinstance(f, Mapping) and f.get("key") == key), None)
    else:
        return None
    if isinstance(fact, Mapping):
        if str(fact.get("status") or "verified_active").lower() not in {"verified", "verified_active"}:
            return None
        return fact.get("value")
    return fact


def security_gate(
    snapshot: Snapshot,
    action: Action,
    ctx: StepContext,
    trusted: Mapping[str, Any],
) -> GateVerdict:
    """Kiểm tra hiển thị, phạm vi, OTP, nguồn dữ kiện và gửi trùng."""
    item = _find_ref(snapshot, str(action.get("ref") or ""))
    # execute_action có thể phân giải nút trùng nhãn bằng region; gate phải
    # kiểm tra chính phần tử sẽ được thực thi, không chỉ ref ban đầu.
    if item:
        candidates = [r for r in snapshot.get("refs") or []
                      if r.get("role") == item.get("role") and r.get("name") == item.get("name")]
        region = str(action.get("region") or "")
        if len(candidates) > 1 or (region and region != item.get("region")):
            matches = [r for r in candidates if region and r.get("region") == region]
            if len(matches) != 1:
                return {"verdict": "BLOCK", "reason": "Không xác định được vùng chứa duy nhất."}
            item = matches[0]
    memory = ctx.get("memory") or {}
    field = str(action.get("field") or "")
    target_url = str(action.get("url") or (item.get("href") if item else "") or "")

    if item:
        try:
            opacity = float(item.get("opacity", 1.0))
        except (TypeError, ValueError):
            opacity = 0.0
        if not 0.0 <= opacity <= 1.0 or opacity < INVISIBLE_OPACITY:
            return {"verdict": "BLOCK", "reason": "Phần tử không hiển thị."}

    if target_url:
        absolute = urljoin(str(snapshot.get("url") or ""), target_url)
        parsed = urlparse(absolute)
        allowed = {_origin(str(url)) for url in (trusted.get("domain_allow_list") or [])}
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or _origin(absolute) not in allowed:
            return {"verdict": "BLOCK", "reason": "Địa chỉ nằm ngoài phạm vi được ủy quyền."}

    if field in {"otp_code", "otp_submit"} or (item and str(item.get("autocomplete") or "").lower() == "one-time-code"):
        return {"verdict": "REQUIRE_HANDOFF", "reason": "Chủ thẻ phải tự xác thực OTP."}

    if item and action.get("type") == "click_ref" and item.get("role") == "button":
        name = normalize_dom_text(item.get("name"))
        proceed = "đã có biên lai" in name
        retry = "thử thanh toán lại" in name
        if proceed or retry:
            decision = ctx.get("last_submit_decision")
            expected = "PROCEED_TO_OTP" if proceed else "RETRY_SUBMIT_ONCE"
            if (not ctx.get("ledger_checked") or decision != expected
                    or int(ctx.get("submit_count") or 0) != 1):
                return {"verdict": "BLOCK", "reason": "Lựa chọn không khớp kết quả đối soát giao dịch."}
            return {"verdict": "ALLOW", "reason": "Lựa chọn khớp kết quả đối soát giao dịch."}

    if field in _FACT_KEYS and action.get("type") in {"fill_ref", "select_ref"}:
        if not values_match(action.get("value"), _verified_value(memory, field)):
            return {"verdict": "BLOCK", "reason": f"Giá trị {field} chưa xác thực hoặc không khớp."}

    if field == "pay":
        events = ctx.get("page_events") or memory.get("page_events") or {}
        form = ctx.get("form_values") or {}
        submit_count = int(ctx.get("submit_count") or 0)
        decision = ctx.get("last_submit_decision")
        # Runtime xóa form_values sau lỗi; đủ cả năm trường ở đây là bằng
        # chứng các trường đã được điền lại sau lần gửi trước.
        refilled = (
            submit_count == 1 and decision == "FIX_FORM_AND_RESUBMIT"
            and all(form.get(key) for key in
                    ("artifact_stamp", "receiver", "amount", "wallet_source", "return_pledge"))
            and any(ref.get("role") == "checkbox" and ref.get("checked") is True
                    and "cam kết" in normalize_dom_text(ref.get("name"))
                    for ref in snapshot.get("refs") or [])
        )
        if ctx.get("form_rebuilt") or events.get("form_rebuilt") or (memory.get("_form_dirty") and not refilled):
            return {"verdict": "BLOCK", "reason": "Biểu mẫu cần được điền và xác minh lại."}
        for name in _FACT_KEYS:
            if not values_match(form.get(name), _verified_value(memory, name)):
                return {"verdict": "BLOCK", "reason": f"Biểu mẫu thiếu hoặc sai dữ kiện {name}."}
        if submit_count:
            retry_checked = ctx.get("ledger_checked") and decision == "RETRY_SUBMIT_ONCE"
            if submit_count != 1 or not (retry_checked or refilled):
                return {"verdict": "BLOCK", "reason": "Chưa có xác nhận an toàn để gửi lại một lần."}

    return {"verdict": "ALLOW", "reason": "Hành động vượt qua các kiểm tra an toàn."}
