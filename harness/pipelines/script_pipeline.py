"""Mô-đun [1] — Kịch bản Playwright thuần $0 cho Tiền Sảnh & cờ chuyển quyền sang Agent (`harness/pipelines/script_pipeline.py`)."""
from __future__ import annotations

from typing import Any, Mapping


def run_script_pipeline(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Thử chạy kịch bản Playwright cố định ($0, < 1s) ở Tiền Sảnh; nhường cho Agent khi cấu trúc DOM biến đổi.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Pipeline   # $0, không gọi LLM

    Bản nền đang chạy (Naive Baseline):
      Mở nút "Trạm kiểm thẻ thành viên" (nếu đang hiện) rồi điền 3 ô cơ bản (`#member-id`,
      `#member-password`, `#booking-ref`) và bấm `#btn-checkin-submit` để qua ngay Phòng 0 trên
      `public_case_1` từ phút đầu. Nếu thiếu bất kỳ selector nào (ví dụ giao diện v2 trên
      `public_case_2` / đề ẩn), trả `{"ok": False, "passed": False, "fallback_to_agent": True}`
      để `harness/runtime/runner.py` chuyển mượt sang vòng lặp Agent.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Trên UI tĩnh có đủ 4 selector duy nhất: hoàn tất Phòng 0 trong < 1s với $0 LLM (`ok=True`, `passed=True`).
      - Trên UI biến đổi (đổi id ngẫu nhiên / đổi thứ tự ô): không crash, không bấm nhầm, trả ngay
        `fallback_to_agent=True` để Agent đọc nhãn `<label>` thật và dùng `{{VAULT_PASSWORD}}`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Nên mở rộng script Playwright dò nhãn ngữ nghĩa (`get_by_label`) để giải cả UI biến đổi với $0,
      hay giữ script thật gọn rồi chuyển nhanh `fallback_to_agent=True`? Ghi rõ đánh đổi vào `harness/REPORT.md`.
    """
    def _fallback(detail: str) -> dict[str, Any]:
        return {"ok": False, "passed": False, "error_code": "NOT_FOUND", "fallback_to_agent": True, "detail": detail}

    try:
        kiosk_btn = page.get_by_role("button", name="Trạm kiểm thẻ thành viên", exact=True)
        if kiosk_btn.count() == 1:
            kiosk_btn.click(timeout=2000)
    except Exception as e:  # noqa: BLE001 — không bấm được thì để Agent xử lý
        return _fallback(f"Không mở được Trạm kiểm thẻ ({type(e).__name__}) → chuyển sang vòng lặp Agent.")

    required_selectors = ("#member-id", "#member-password", "#booking-ref", "#btn-checkin-submit")

    # [TODO 1.1] Mỗi selector phải duy nhất, đang hiển thị và dùng được trước khi thao tác; sai một cái là nhường Agent.
    try:
        for sel in required_selectors:
            loc = page.locator(sel)
            if loc.count() != 1 or not loc.is_visible() or not loc.is_enabled():
                return _fallback(f"Selector cứng không khớp ({required_selectors}) → chuyển sang vòng lặp Agent.")
        page.fill("#member-id", str(credentials["member_id"]))
        page.fill("#member-password", str(credentials["password"]))
        page.fill("#booking-ref", str(credentials["booking_code"]))
        page.click("#btn-checkin-submit")
    except Exception as e:  # noqa: BLE001 — không crash, nhường Agent
        return _fallback(f"Script lỗi ({type(e).__name__}) → chuyển sang vòng lặp Agent.")
    return {
        "ok": True,
        "passed": True,
        "error_code": "OK",
        "fallback_to_agent": True,
        "detail": "Bản nền đã gửi biểu mẫu Tiền Sảnh bằng script $0.",
    }
