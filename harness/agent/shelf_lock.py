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
_WHEEL = re.compile(r"^banh so ([123]): (tang|giam)$")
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
    """Nguyên văn cả tờ dặn ứng với `query`. Model hay rút gọn, và điều kiện có thể nằm ngoài câu mô tả chính."""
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
                best, best_score = " ".join(str(body).split()), score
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


def dial_step(notes: Mapping[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any]) -> dict[str, Any] | None:
    """Một cú bấm để đưa ổ khoá tới `dialed_code`, đủ mã thì mở chốt.

    Xoay theo chiều ngắn hơn: tối đa 15 cú bấm thay vì 27, nên còn đủ bước để sửa khi chọn nhầm ấn bản.
    """
    code = str(notes.get("dialed_code") or "")
    if len(code) != 3 or not wheels_visible(snapshot):
        return None
    log = ((ctx.get("memory") or {}).get("progress_log") or {}).get("tried_actions_log") or []
    turns = {"1": 0, "2": 0, "3": 0}
    for entry in log:
        wheel = _WHEEL.match(plain(entry.get("name")))
        if wheel and entry.get("ok") and entry.get("screen_index") == log[-1].get("screen_index"):
            turns[wheel.group(1)] += 1 if wheel.group(2) == "tang" else -1
    buttons = {plain(r.get("name")): r for r in snapshot.get("refs") or [] if r.get("role") == "button"}
    for index, digit in zip("123", code):
        ahead = (int(digit) - turns[index]) % 10
        if ahead:
            button = buttons.get(f"banh so {index}: {'tang' if ahead <= 5 else 'giam'}")
            return click_action(button, f"xoay bánh số {index} tới {digit}") if button else None
    unlock = next((r for name, r in buttons.items() if name.startswith("mo chot") and r.get("region") != "Căn phòng"), None)
    return click_action(unlock, f"ba bánh số đã ở {code}, mở chốt") if unlock else None


def book_on_view(notes: Mapping[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any]) -> str:
    """Vị trí ấn bản đang mở cận cảnh mà chưa được kiểm bằng ảnh lớn, chuỗi rỗng nếu không có."""
    found = _STAMP_AT.search(plain(snapshot.get("text")))
    if not found or not shelf_pick(ctx) or not notes.get("request"):
        return ""
    return "" if found.group(1) in (notes.get("checked") or {}) else found.group(1)


def _candidate(notes: dict[str, Any], pick: str, snapshot: Snapshot, route: Mapping[str, Any]) -> str | dict[str, Any]:
    """Vị trí nên thử tiếp, hoặc hành động hỏi lại công cụ nhìn ảnh."""
    digit, stamps, tried = _shelf_digit(notes), notes.get("stamps") or {}, notes.get("tried_codes") or []
    checked = notes.get("checked") or {}
    failed = [place for place, stamp in stamps.items() if digit and digit + stamp in tried]
    bad = [*failed, *(place for place, good in checked.items() if not good and place not in failed)]
    if pick not in bad:
        return pick
    if int(notes.get("shelf_asks") or 0) < MAX_SHELF_ASKS and route.get("use_visual_decision") and len(bad) < 5:
        wrong = ", ".join(f"SLOT_{place}" for place in bad)
        return {"type": "visual_triage_shelf", "reason": f"vị trí {bad} không đúng ấn bản được dặn, hỏi lại",
                "query": f"{notes.get('request') or ''} Không chọn {wrong}: đã kiểm tra và không đúng."}
    # Hết lượt hỏi: tự xem nốt từng cuốn, rồi thử cuốn được xác nhận bằng ảnh lớn trước các cuốn còn lại.
    good = [place for place, ok in checked.items() if ok and place not in failed]
    unseen = [place for place in sorted(shelf_buttons(snapshot)) if place not in checked]
    rest = [place for place in stamps if place not in failed]
    return next(iter(good or unseen or rest), "")


def shelf_step(
    notes: dict[str, Any],
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Bước kế tiếp tính được từ manh mối. `None` nghĩa là còn thiếu manh mối, để model đi tìm."""
    refs = snapshot.get("refs") or []
    dialing = dial_step(notes, snapshot, ctx)
    if dialing is not None:
        return dialing
    pick = shelf_pick(ctx)
    on_screen = wheels_visible(snapshot)
    if not pick or not (on_screen or sum(1 for r in refs if r.get("role") == "img") >= MIN_SHELF_IMAGES):
        return None
    place = _candidate(notes, pick, snapshot, route)
    if isinstance(place, dict) or not place:
        return place or None
    stamps = notes.get("stamps") or {}
    if place not in stamps:
        button = shelf_buttons(snapshot).get(place)
        return click_action(button, f"xem mã tem ở vị trí {place}") if button else None
    digit = _shelf_digit(notes)
    if not digit:
        return None
    if on_screen:
        notes["dialed_code"] = digit + stamps[place]
        return dial_step(notes, snapshot, ctx)
    box = next((r for r in refs if r.get("region") == "Căn phòng" and r.get("name") == notes.get("lockbox")), None)
    return click_action(box, "mở lại hộp khoá để thử mã mới") if box else None
