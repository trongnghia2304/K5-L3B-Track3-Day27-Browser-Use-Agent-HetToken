"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`)."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from harness.agent.page_roles import MAX_SHELF_ASKS, MIN_SHELF_IMAGES, form_fields, outcome_choice, plain as _plain
from harness.runtime.models_catalog import cheapest_chat_model
from harness.runtime.types import ModelRoute, Snapshot, StepContext

BALANCED_MODEL = "gemini-3.5-flash-lite"
STRONG_MODEL = "gemini-3.8-flash"
STUCK_WINDOW = 8
STUCK_REPEATS = 3
MAX_OUTPUT_TOKENS = 2000
MIN_CONTEXT_LABELS = 2
# Model mạnh đắt gấp nhiều lần. Giữ lại đủ tiền cho các phòng sau, trần một lượt chạy là 0,35 USD.
MIN_BUDGET_FOR_STRONG = 0.12
MAX_STRONG_CALLS_PER_ROOM = 6

# Nhãn không dấu đặc trưng của từng khu vực. Tên khối phải khớp `## [CONTEXT: <tên>]` trong SKILL.md.
_CONTEXT_PATTERNS: dict[str, re.Pattern[str]] = {
    "thu_ngan": re.compile(r"thu ngan|khay vi|so giao dich|dat coc|nhan coc|thanh toan|bien lai|nguon vi"),
    "khi_ap": re.compile(r"khi ap|quy che|bao quan|bao goi|ho so an ban"),
    "muc_luc": re.compile(r"hop khoa|ngan the|to dan|trung bay|banh so|o khoa|den ban"),
    "tien_sanh": re.compile(r"kiem the|dang nhap|mat khau"),
}


def _detect_context(snapshot: Snapshot) -> str | None:
    """Nhận diện khu vực theo cấu trúc và nhãn trên trang. Không chắc thì trả None để nạp trọn SKILL.md."""
    refs = snapshot.get("refs") or []
    if any(r.get("autocomplete") == "one-time-code" for r in refs) or form_fields(refs) or any(
            outcome_choice(snapshot, r) for r in refs):
        return "thu_ngan"
    if any(r.get("input_type") == "password" for r in refs):
        return "tien_sanh"
    if sum(1 for r in refs if r.get("role") == "img") >= MIN_SHELF_IMAGES:
        return "muc_luc"
    scores = dict.fromkeys(_CONTEXT_PATTERNS, 0)
    for r in refs:
        name = _plain(r.get("name"))
        if name.startswith("cua "):
            continue  # nhãn cửa ghi tên phòng KẾ TIẾP, tính vào sẽ nhận nhầm phòng
        label = f"{name} | {_plain(r.get('region'))}"
        for context_id, pattern in _CONTEXT_PATTERNS.items():
            if pattern.search(label):
                scores[context_id] += 1
    # Phòng đã đổi tên có thể chỉ trùng một từ khoá của phòng khác ("tủ trưng bày" ở buồng khí áp). Nạp nhầm khối
    # hướng dẫn tệ hơn nạp cả tài liệu, nên cần ít nhất hai nhãn cùng chỉ về một khu vực.
    found = [c for c, n in scores.items() if n > 0]
    return found[0] if len(found) == 1 and scores[found[0]] >= MIN_CONTEXT_LABELS else None


def _is_stuck(ctx: StepContext) -> bool:
    """Agent đang lặp thao tác hoặc bị cổng an ninh chặn liên tiếp (consecutive_failures không đếm hai ca này)."""
    memory = ctx.get("memory") or {}
    progress = memory.get("progress_log") or {}
    log = progress.get("tried_actions_log") or memory.get("tried_actions_log") or []
    # Bỏ qua bánh số vì muốn xoay thì phải bấm lặp cùng một nút.
    recent = [
        e for e in log
        if e.get("room") == log[-1].get("room") and not _plain(e.get("name")).startswith("banh so")
    ][-STUCK_WINDOW:]
    if len(recent) >= 2 and all(str(e.get("gate_verdict") or "").startswith("BLOCK") for e in recent[-2:]):
        return True
    # Đếm trong cả cửa sổ để bắt được kiểu lặp xen kẽ: mở A, cất A, mở B, cất B, mở A...
    counts = Counter((e.get("action_type"), e.get("fingerprint")) for e in recent)
    return any(n >= STUCK_REPEATS for n in counts.values())


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model Gemini từ `harness/runtime/config/models_allowed.json`, khối `context_id` và cờ thị giác `use_visual_decision`.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Router   # $0, kiểm định tuyến model & không đếm screen_index

    Cách chọn:
      - Lỗi lặp từ 2 lần, bị chặn liên tiếp hoặc kẹt một thao tác: `gemini-3.8-flash`, suy luận vừa.
        Chỉ dùng khi còn đủ tiền cho các phòng sau và chưa quá số lượt model mạnh của phòng này.
      - Có cảnh báo, ô OTP, danh sách chọn, ở khu vực mục lục hoặc phòng có tên lạ: `gemini-3.5-flash-lite`, suy luận thấp.
      - Còn lại: model chat rẻ nhất, suy luận thấp.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Tên `model` PHẢI nằm trong 5 model chat của `harness/runtime/config/models_allowed.json` (tuyệt đối không
        gán `gemini-decision-1` vào khóa `"model"` — công cụ thị giác chỉ bật qua `use_visual_decision=True`).
      - Không rẽ nhánh theo `screen_index` hay `step_index` (thứ tự phòng đảo giữa Đề 1 / Đề 2 / Đề ẩn).
      - Phát hiện kệ ảnh có nhiều `role="img"` thiếu mô tả chi tiết bìa sách để bật `use_visual_decision=True`.

    """
    refs = snapshot.get("refs") or []
    has_shelf = sum(1 for r in refs if r.get("role") == "img") >= MIN_SHELF_IMAGES
    has_alert = bool(snapshot.get("alerts")) or any(r.get("aria_invalid") for r in refs)
    has_otp_input = any(r.get("autocomplete") == "one-time-code" for r in refs)
    has_choice_form = any(r.get("role") == "combobox" for r in refs)
    failures = int(ctx.get("consecutive_failures") or 0)
    context_id = _detect_context(snapshot)
    notes = (ctx.get("memory") or {}).get("_room_notes") or {}
    budget = ctx.get("budget_remaining_usd")
    can_afford_strong = (
        (budget is None or float(budget) >= MIN_BUDGET_FOR_STRONG)
        and int(notes.get("strong_calls") or 0) < MAX_STRONG_CALLS_PER_ROOM
    )
    # Đã hỏi công cụ nhìn ảnh đủ số lần mà ổ khoá vẫn báo sai: gửi ảnh chụp kệ cho model tự nhìn.
    look_again = has_shelf and int(notes.get("shelf_asks") or 0) >= MAX_SHELF_ASKS and bool(notes.get("tried_codes"))

    if can_afford_strong and (failures >= 2 or ctx.get("weak_requested_upgrade") or _is_stuck(ctx)):
        model, effort, reason = STRONG_MODEL, "medium", "lỗi lặp lại, nâng lên model mạnh"
    elif can_afford_strong and notes.get("rejected_pairs") and has_choice_form:
        model, effort, reason = STRONG_MODEL, "medium", "trạm điều khiển từ chối, cần xét lại quy chế"
    elif has_alert or has_otp_input or has_choice_form:
        model, effort, reason = BALANCED_MODEL, "low", "biểu mẫu nhiều điều kiện hoặc có cảnh báo"
    elif context_id in ("muc_luc", None):
        # Model rẻ nhất mất dấu chuỗi manh mối ở đây: lượt thật đầu tiên của Đề 2 đi lòng vòng hết 60 bước.
        # None là phòng có tên đồ vật lạ, cũng cần model hiểu công dụng của từng đồ vật.
        model, effort, reason = BALANCED_MODEL, "low", "chuỗi manh mối nhiều bước hoặc tên đồ vật lạ"
    else:
        model, effort, reason = cheapest_chat_model(), "low", "đọc và điều hướng đơn giản"
    if has_shelf:
        reason += "; mã khoá sai, gửi ảnh chụp kệ để nhìn lại" if look_again else "; kệ ảnh không có mô tả chữ, bật công cụ thị giác"

    return {
        "model": model,
        "reasoning_effort": effort,
        "max_output_tokens": None if model == STRONG_MODEL else MAX_OUTPUT_TOKENS,
        "temperature": None,
        "send_image": has_shelf,
        "use_visual_decision": has_shelf and not look_again,
        "context_id": context_id,
        "subgoal": "",
        "reason": reason,
    }
