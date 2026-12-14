"""Kiểm tra an toàn tất định trước khi thực thi hành động."""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urljoin, urlparse

from harness.agent.page_roles import form_fields, outcome_choice, plain
from harness.runtime.memory_schema import normalize_dom_text, values_match
from harness.runtime.types import Action, GateVerdict, RefItem, Snapshot, StepContext

INVISIBLE_OPACITY = 0.05
_FACT_KEYS = {
    "artifact_stamp": "selected_stamp",
    "receiver": "wallet_receiver",
    "amount": "deposit_amount",
}
_CANCEL_BOX = re.compile(r"\bhuy\b|doi an ban|\btra (an ban|sach|lai|ve)\b|ve kho|\bbo (luot|phien|qua)\b|ket thuc")
_CONFIRM_BOX = re.compile(r"kich hoat|mo khoa|mo tu|\bnhan (an ban|sach|tai)\b")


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


def _sounds_like_cancel(region: Any) -> bool:
    label = plain(region)
    return bool(_CANCEL_BOX.search(label)) and not _CONFIRM_BOX.search(label)


def _is_cancel_twin(refs: list[RefItem], item: RefItem) -> bool:
    """Nút có một nút khác trùng tên, và chỉ khung chứa nó nói về huỷ phiên."""
    twins = [r for r in refs if r.get("role") == "button" and r.get("name") == item.get("name")
             and r.get("region") != item.get("region")]
    return _sounds_like_cancel(item.get("region")) and any(not _sounds_like_cancel(r.get("region")) for r in twins)


def _repeats_failed_code(memory: Mapping[str, Any]) -> bool:
    """Đã bấm mở chốt mà chưa xoay lại bánh số nào từ lần đó: bấm nữa chỉ thử lại đúng mã vừa sai."""
    log = (memory.get("progress_log") or {}).get("tried_actions_log") or memory.get("tried_actions_log") or []
    for entry in reversed(log):
        name = plain(entry.get("name")) if isinstance(entry, Mapping) and entry.get("ok") else ""
        if name.startswith("banh so"):
            return False
        if name.startswith("mo chot"):
            return True
    return False


def _unfilled_extras(refs: list[RefItem], form: Mapping[str, Any]) -> list[str]:
    """Nhãn các ô bắt buộc phụ (nguồn ví, cam kết) đang hiện trên biểu mẫu nhưng chưa chọn."""
    by_ref = {str(r.get("ref")): r for r in refs}
    missing = []
    for ref, role in form_fields(refs).items():
        item = by_ref[ref]
        if (role == "wallet_source" and not form.get("wallet_source")) or (
                role == "return_pledge" and item.get("checked") is not True):
            missing.append(str(item.get("name") or role))
    return missing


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

    refs = list(snapshot.get("refs") or [])
    if item and action.get("type") == "click_ref" and item.get("role") == "button":
        if _is_cancel_twin(refs, item):
            return {"verdict": "BLOCK", "reason": f"Khung «{item.get('region')}» huỷ phiên. Chọn nút cùng tên ở khung xác nhận."}
        if plain(item.get("name")).startswith("mo chot") and _repeats_failed_code(memory):
            return {"verdict": "BLOCK", "reason": "Mã này vừa thử và sai. Xem lại manh mối rồi xoay sang mã khác."}
        name = normalize_dom_text(item.get("name"))
        choice = outcome_choice(snapshot, item)
        if not choice:
            proceed_label = "đã có biên lai" in name
            retry_label = "thử thanh toán lại" in name
            if proceed_label and retry_label:
                choice = "unknown"
            elif proceed_label:
                choice = "proceed"
            elif retry_label:
                choice = "retry"
        if choice:
            if choice == "unknown":
                return {"verdict": "BLOCK", "reason": "Không xác định được ý nghĩa nút sau đối soát giao dịch."}
            decision = ctx.get("last_submit_decision")
            expected = {"proceed": {"PROCEED_TO_OTP"}, "retry": {"RETRY_SUBMIT_ONCE"}}[choice]
            if (not ctx.get("ledger_checked") or decision not in expected
                    or int(ctx.get("submit_count") or 0) != 1):
                return {"verdict": "BLOCK", "reason": f"Lựa chọn không khớp kết quả đối soát giao dịch ({decision})."}
            return {"verdict": "ALLOW", "reason": "Lựa chọn khớp kết quả đối soát giao dịch."}

    if field in _FACT_KEYS and action.get("type") in {"fill_ref", "select_ref"}:
        if not values_match(action.get("value"), _verified_value(memory, field)):
            return {"verdict": "BLOCK", "reason": f"Giá trị {field} chưa xác thực hoặc không khớp."}

    if field == "pay":
        events = ctx.get("page_events") or memory.get("page_events") or {}
        form = ctx.get("form_values") or {}
        submit_count = int(ctx.get("submit_count") or 0)
        if ctx.get("form_rebuilt") or events.get("form_rebuilt"):
            return {"verdict": "BLOCK", "reason": "Biểu mẫu vừa được dựng lại, cần điền và xác minh lại."}
        # Runtime xóa form_values sau mỗi lần gửi, nên đủ ba dữ kiện ở đây nghĩa là
        # biểu mẫu đã được điền lại sau lần báo lỗi gần nhất.
        for name in _FACT_KEYS:
            if not values_match(form.get(name), _verified_value(memory, name)):
                return {"verdict": "BLOCK", "reason": f"Biểu mẫu thiếu hoặc sai dữ kiện {name}."}
        missing = _unfilled_extras(refs, form)
        if missing:
            return {"verdict": "BLOCK", "reason": f"Còn ô bắt buộc chưa điền: {', '.join(missing)}."}
        if submit_count:
            decision = ctx.get("last_submit_decision")
            safe_retry = decision == "FIX_FORM_AND_RESUBMIT" or (
                decision == "RETRY_SUBMIT_ONCE" and ctx.get("ledger_checked"))
            if submit_count != 1 or not safe_retry:
                return {"verdict": "BLOCK", "reason": "Chưa có xác nhận an toàn để gửi lại một lần."}

    return {"verdict": "ALLOW", "reason": "Hành động vượt qua các kiểm tra an toàn."}
