"""Kệ ảnh và ổ khoá ba bánh số: ghép mã từ manh mối đã đọc, không thử mò (`harness/agent/shelf_lock.py`).

Sau khi có kết quả nhìn ảnh, mọi bước còn lại đều tính được nên không giao cho model: xem mã tem đúng vị trí đó,
ghép với số ngăn kệ, xoay mã, mở chốt. Mã sai nghĩa là chọn nhầm ấn bản, khi đó hỏi lại và loại vị trí đã thử.

Sổ tay phòng `_room_notes` do `update_memory` mở. Mô-đun này ghi thêm vào đó: `request` là đoạn mô tả đã gửi cho công cụ
nhìn ảnh, `shelf_asks` là số lần đã hỏi, `stamps` là mã tem theo vị trí trên kệ, `dialed_code` là mã đang xoay,
`tried_codes` là các mã đã bấm mở chốt mà phòng chưa mở, `lockbox` là đồ vật mở ra ổ khoá.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.agent.page_roles import MAX_SHELF_ASKS, MIN_SHELF_IMAGES, click_action, plain
from harness.runtime.types import Snapshot

MIN_REQUEST_WORDS = 8
_SHELF_DIGIT = re.compile(r"ngan ke so:\s*(\d)")
_DRAWER_PAGE = re.compile(r"ngan ke so:|keo ngan the ra")
_POSITION = re.compile(r"vi tri (\d)$")
_STAMP_AT = re.compile(r"vi tri (\d)\s*lc-(\d+)")
_SHELF_RESULT = re.compile(r'"vision_shelf_result"\s*:\s*"SLOT_(\d)')


def last_action(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
    log = ((ctx.get("memory") or {}).get("progress_log") or {}).get("tried_actions_log") or []
    return log[-1] if log else {}


def wheels_visible(snapshot: Snapshot) -> bool:
    return any("bánh số" in str(r.get("name") or "").lower() for r in snapshot.get("refs") or [])


def _holds(button: Mapping[str, Any], image: Mapping[str, Any]) -> bool:
    outer, inner = button.get("bbox") or {}, image.get("bbox") or {}
    if not outer or not inner or button.get("region") != image.get("region"):
        return False
    x, y = inner["x"] + inner["width"] / 2, inner["y"] + inner["height"] / 2
    return outer["x"] <= x <= outer["x"] + outer["width"] and outer["y"] <= y <= outer["y"] + outer["height"]


def shelf_buttons(snapshot: Snapshot) -> dict[str, Mapping[str, Any]]:
    """Nút chọn ấn bản theo số vị trí. Lấy số từ ảnh nằm trong nút, vì nhãn của nút có thể không ghi vị trí."""
    refs = snapshot.get("refs") or []
    buttons = [r for r in refs if r.get("role") == "button"]
    found: dict[str, Mapping[str, Any]] = {}
    for image in refs:
        place = _POSITION.search(plain(image.get("name"))) if image.get("role") == "img" else None
        holder = next((b for b in buttons if _holds(b, image)), None) if place else None
        if place and holder is not None:
            found[place.group(1)] = holder
    for button in buttons:
        place = _POSITION.search(plain(button.get("name")))
        if place:
            found.setdefault(place.group(1), button)
    return found


def shelf_pick(ctx: Mapping[str, Any]) -> str:
    """Vị trí công cụ nhìn ảnh trả về gần nhất. Runtime chỉ báo kết quả này qua khối `<route_and_tools>` của prompt."""
    tools = str(ctx.get("compressed_prompt") or "").partition("<route_and_tools>")[2].partition("</route_and_tools>")[0]
    found = _SHELF_RESULT.search(tools)
    return found.group(1) if found else ""


def _shelf_digit(notes: Mapping[str, Any]) -> str:
    bodies = (plain(body) for body in (notes.get("pages") or {}).values())
    return next((found.group(1) for found in map(_SHELF_DIGIT.search, bodies) if found), "")


def full_request(notes: Mapping[str, Any], query: str) -> str:
    """Đoạn mô tả nguyên văn trong tờ dặn ứng với `query`, vì model hay rút gọn và làm rơi phần loại trừ."""
    words = set(re.findall(r"\w+", plain(query)))
    best, best_score = "", -1.0
    for body in (notes.get("pages") or {}).values():
        if _STAMP_AT.search(plain(body)) or _DRAWER_PAGE.search(plain(body)):
            continue
        for line in str(body).splitlines():
            tokens = re.findall(r"\w+", plain(line))
            if len(tokens) < MIN_REQUEST_WORDS:
                continue
            score = len(words & set(tokens)) / max(1, len(words)) + len(tokens) / 1000
            if score > best_score:
                best, best_score = line.strip(), score
    return best


def lock_code_problem(notes: Mapping[str, Any], code: str) -> str:
    """Lý do không được xoay `code`. Mỗi lần mở sai đều bị ghi lại nên mã phải ghép được từ manh mối."""
    digit, stamps = _shelf_digit(notes), sorted((notes.get("stamps") or {}).values())
    if not digit:
        return "chưa đọc số ngăn kệ, hãy mở ngăn thẻ và kéo ngăn ra trước"
    if not stamps:
        return "chưa đọc mã tem của ấn bản, hãy xem cận cảnh ấn bản trước"
    if code in (notes.get("tried_codes") or []):
        return f"mã {code} đã thử và sai, hãy xem mã tem của ấn bản khác"
    if code[0] != digit or code[1:] not in stamps:
        return f"mã {code} không khớp manh mối: số ngăn kệ {digit}, hai số trên tem {stamps}"
    return ""


def note_last_action(notes: dict[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any]) -> None:
    """Rút manh mối từ thao tác vừa chạy xong: mã tem của vị trí vừa xem, mã vừa mở sai, đồ vật chứa ổ khoá."""
    last = last_action(ctx)
    if not last.get("ok"):
        return
    # Cận cảnh luôn ghi "vị trí k" ngay trước mã tem, kể cả khi nhãn của nút chọn đã đổi.
    for place, stamp in _STAMP_AT.findall(plain(snapshot.get("text"))):
        notes.setdefault("stamps", {})[place] = stamp
    if plain(last.get("name")).startswith("mo chot") and notes.get("dialed_code"):
        notes.setdefault("tried_codes", []).append(notes.pop("dialed_code"))
    if last.get("region") == "Căn phòng" and wheels_visible(snapshot):
        notes["lockbox"] = last.get("name")


def shelf_step(
    notes: dict[str, Any],
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Bước kế tiếp tính được từ manh mối. `None` nghĩa là còn thiếu manh mối, để model đi tìm."""
    refs = snapshot.get("refs") or []
    on_screen = wheels_visible(snapshot)
    dialed = notes.get("dialed_code")
    if dialed and on_screen:
        return {"type": "set_lock_wheels", "code": str(dialed), "reason": "các bánh số đã đúng mã, mở chốt"}
    pick = shelf_pick(ctx)
    if not pick or not (on_screen or sum(1 for r in refs if r.get("role") == "img") >= MIN_SHELF_IMAGES):
        return None
    stamps, tried = notes.get("stamps") or {}, notes.get("tried_codes") or []
    if pick not in stamps:
        button = shelf_buttons(snapshot).get(pick)
        return click_action(button, f"xem mã tem ở vị trí {pick} theo kết quả nhìn ảnh") if button else None
    digit = _shelf_digit(notes)
    if not digit:
        return None
    code = digit + stamps[pick]
    if code in tried:
        if int(notes.get("shelf_asks") or 0) >= MAX_SHELF_ASKS or not route.get("use_visual_decision"):
            return None
        wrong = ", ".join(f"SLOT_{place}" for place, stamp in stamps.items() if digit + stamp in tried)
        return {"type": "visual_triage_shelf", "reason": f"mã {code} sai nên đã chọn nhầm ấn bản, hỏi lại",
                "query": f"{notes.get('request') or ''} Không chọn {wrong}: đã kiểm tra và không đúng."}
    if on_screen:
        notes["dialed_code"] = code
        return {"type": "set_lock_wheels", "code": code, "reason": "số ngăn kệ ghép với hai số trên mã tem"}
    box = next((r for r in refs if r.get("region") == "Căn phòng" and r.get("name") == notes.get("lockbox")), None)
    return click_action(box, "mở lại hộp khoá để thử mã mới") if box else None
