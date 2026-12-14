"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.memory_schema import ensure_memory_structure
from harness.runtime.types import Snapshot


_RECEIVER_RE = re.compile(r"tài khoản nhận cọc[\s\S]{0,80}?(TK-[A-Za-z0-9][A-Za-z0-9-]*)", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"mức cọc quy định[\s:]*(\d[\d.,]*)", re.IGNORECASE)
_STAMP_RE = re.compile(r"\bLC-\d+\b")
_CARRIED_RE = re.compile(r"đang cầm\s*:?\s*(LC-\d+)", re.IGNORECASE)
_UNLOCKED_RE = re.compile(r"đã mở khóa|mở khóa thành công|đã mở thành công|đã mở")
_LOCKED_RE = re.compile(r"đang khóa|chưa mở|chưa được mở")
_AMOUNT_LABEL_RE = re.compile(r"mức cọc quy định", re.IGNORECASE)
_WHEEL_RE = re.compile(r"^bánh số ([123]): (tăng|giảm)$")
_CLOSE_PREFIX = "Cất lại:"
_CLOSE_LABEL = "✕ Cất lại"
_CONTROL_ROLES = frozenset({"textbox", "combobox", "checkbox", "radio"})
MAX_NOTE_CHARS = 3000


def _norm(s: str) -> str:
    return str(s).replace("khoá", "khóa").replace("Khoá", "Khóa").casefold()


def _has_verified(memory: Mapping[str, Any], key: str) -> bool:
    vf = memory.get("verified_facts")
    e = vf.get(key) if isinstance(vf, dict) else None
    return isinstance(e, dict) and e.get("status") in ("verified", "verified_active")


def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    prog = memory.get("progress_log")
    sources = [
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    ]
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    return out


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses`."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append({
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    })


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    memory["verified_facts"][key] = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }


def _receiver_before_amount(text: str) -> str:
    """Tài khoản nhận cọc theo vị trí trên thẻ ví: giá trị đứng ngay trước nhãn cố định "Mức cọc quy định".

    Không giả định định dạng, vì tài khoản của đề khác có thể có dấu cách, dấu tiếng Việt hoặc không có số.
    """
    label = _AMOUNT_LABEL_RE.search(text)
    lines = [re.sub(r"\s*Copy$", "", line.strip()) for line in text[:label.start()].splitlines()] if label else []
    value = next((line for line in reversed(lines) if line), "")
    return value.rpartition(":")[2].strip()


def _dialed_code(actions: Any) -> str:
    """Ba chữ số đang hiện trên ổ khoá, tính lại từ các lần bấm bánh số đã chạy được."""
    turns = {"1": 0, "2": 0, "3": 0}
    for action in actions:
        wheel = _WHEEL_RE.match(_norm(action.get("name") or "")) if isinstance(action, Mapping) else None
        if wheel and action.get("ok"):
            turns[wheel.group(1)] += 1 if wheel.group(2) == "tăng" else -1
    return "".join(str(turns[i] % 10) for i in "123")


def _remember_document(memory: dict[str, Any], text: str, refs: Any) -> None:
    """Giữ nguyên văn tài liệu đang mở trong phòng hiện tại để đọc lại sau khi cất.

    Ghi chú phòng của runtime chỉ giữ 520 ký tự đầu, nên điều khoản cuối của một bảng quy chế dài bị mất.
    Chỉ ghi tài liệu chữ; biểu mẫu và ổ khoá thay đổi liên tục nên không ghi.
    """
    room = next((line.strip() for line in text.splitlines() if line.strip()), "")
    notes = memory.get("_room_notes")
    if not isinstance(notes, dict) or notes.get("room") != room:
        notes = {"room": room, "pages": {}}
        memory["_room_notes"] = notes
    names = [str(r.get("name") or "") for r in refs if isinstance(r, Mapping)]
    title = next((n[len(_CLOSE_PREFIX):].strip() for n in names if n.startswith(_CLOSE_PREFIX)), "")
    body = text.partition(_CLOSE_LABEL)[2].strip()
    is_control = any(isinstance(r, Mapping) and r.get("role") in _CONTROL_ROLES for r in refs)
    if title and body and not is_control and not any(_WHEEL_RE.match(_norm(n)) for n in names):
        notes["pages"][title] = re.sub(r"\n{2,}", "\n", body)[:MAX_NOTE_CHARS]


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Memory   # $0, thuần Python < 0.1s không cần mở trình duyệt

    Bản nền đang chạy (Naive Baseline):
      Khởi tạo sạch 3 ngăn bằng `ensure_memory_structure(memory)` để tuyệt đối không lỗi `KeyError`
      và trả lại `memory`, NHƯNG chưa trích xuất tài khoản/mức cọc từ Khay ví, chưa kiểm bằng chứng
      mở khóa đồng trước khi thăng cấp mã tem `LC-xx`, và chưa hạ trạng thái biểu mẫu (`needs_reverify`)
      khi `page_events` báo `alert_appeared` hoặc `form_rebuilt`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Hàm thuần Python (không nhận `page`, không import `perception.py`), trả về `dict` bộ nhớ đã cập nhật.
      - Nhóm A (Nâng cấp có bằng chứng): mã tem `LC-xx` nhìn thấy khi ổ khóa đồng ĐANG KHÓA chỉ nằm trong
        `unverified_hypotheses`; chỉ thăng cấp lên `verified_facts` (`durability="durable"`) sau khi có bằng chứng mở khóa.
      - Nhóm D (Hạn dùng theo sự kiện): khi có `alert_appeared` / `form_rebuilt`, hạ trạng thái biểu mẫu
        (`ephemeral`) sang `status="needs_reverify"` nhưng GIỮ NGUYÊN mọi sự thật bền (`durable`) xuyên phòng.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Bạn hoàn toàn tự do đặt tên khóa bên trong `verified_facts` và thiết kế cơ chế phát hiện form đã
      điền lại đủ trường (dựa trên `tried_actions_log`, `statuses`, hay tổ hợp điều khiển). Máy chấm kiểm
      theo hành vi thực tế qua cặp phép thử đối ngẫu A–D chứ không khóa tên khóa nội bộ.
    """
    ensure_memory_structure(memory)
    text = str(snapshot.get("text") or "")
    refs = snapshot.get("refs") or []
    alerts = list(snapshot.get("alerts") or [])
    statuses = list(snapshot.get("statuses") or [])
    step = int((ctx or {}).get("step_index") or 0)
    events = _read_page_events(memory, ctx)

    flat = memory.get("selected_stamp")  # bảo toàn mã tem nạp sẵn khi chạy lẻ từ giữa chừng
    norm_text = _norm(text)
    _remember_document(memory, text, refs)

    # [TODO 3.1] Khay ví: tài khoản nhận cọc và mức cọc quy định -> dữ kiện bền (dom_text).
    if "ví thành viên" in norm_text or "khay ví" in norm_text:
        m = _RECEIVER_RE.search(text)
        if m:
            receiver = m.group(1)
            # innerText có thể nối liền nhãn nút Copy với giá trị tài khoản.
            # Chỉ loại hậu tố khi snapshot thực sự có nút sao chép tương ứng.
            copy_button = any(
                isinstance(ref, Mapping)
                and ref.get("role") == "button"
                and "copy tài khoản nhận cọc" in _norm(ref.get("name") or "")
                for ref in refs
            )
            if copy_button and receiver.endswith("Copy"):
                receiver = receiver[:-len("Copy")]
            # Biểu thức trên dừng ở ký tự lạ đầu tiên: "TK-KHO QUỸ 12" chỉ ra "TK-KHO".
            whole = _receiver_before_amount(text)
            receiver = whole if whole.startswith(receiver) else receiver
        else:
            receiver = _receiver_before_amount(text)
        if receiver:
            _put_verified(memory, "wallet_receiver", receiver, durability="durable",
                          channel="dom_text", step=step, exact_text=receiver)
        m = _AMOUNT_RE.search(text)
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if digits:
                _put_verified(memory, "deposit_amount", digits, durability="durable",
                              channel="dom_text", step=step, exact_text=m.group(1).strip(" .,"))

    # [TODO 3.2] Mã tem LC-xx: chỉ là giả thuyết khi ổ khóa đồng chưa mở; thăng cấp sau khi mở khóa thành công.
    stamps = list(dict.fromkeys(_STAMP_RE.findall(text)))
    status_text = _norm(" ".join([*statuses, *alerts, text]))
    unlocked = bool(_UNLOCKED_RE.search(status_text)) and not _LOCKED_RE.search(status_text)
    carried = _CARRIED_RE.search(text)
    # Cửa có thể chuyển phòng ngay sau cú click mở khóa, trước khi có snapshot
    # chứa thông báo thành công. Chỉ nâng một ứng viên duy nhất nếu nhật ký
    # khách quan xác nhận hành động mở chốt và phòng vừa hoàn tất. Đã xem nhiều
    # ấn bản thì ứng viên đúng là mã có hai chữ số trùng với bánh 2 và 3 vừa mở được khoá.
    progress = memory.get("progress_log") or {}
    actions = progress.get("tried_actions_log") or []
    hypotheses = memory.get("unverified_hypotheses") or []
    if events["room_changed"] and progress.get("rooms_completed") and actions and isinstance(hypotheses, list):
        last = actions[-1]
        candidates = {
            str(entry.get("value")) for entry in hypotheses
            if isinstance(entry, Mapping) and _STAMP_RE.fullmatch(str(entry.get("value") or ""))
        }
        if len(candidates) > 1:
            dialed = _dialed_code(actions)
            candidates = {stamp for stamp in candidates if stamp == f"LC-{dialed[1:]}"}
        if (isinstance(last, Mapping) and last.get("ok")
                and "mở chốt khóa đồng" in _norm(last.get("name") or "")
                and len(candidates) == 1):
            chosen = next(iter(candidates))
            _put_verified(memory, "selected_stamp", chosen, durability="durable",
                          channel="action_result", step=int(last.get("step") or 0))
            memory["selected_stamp"] = chosen
            hypotheses[:] = [entry for entry in hypotheses
                             if not (isinstance(entry, Mapping) and entry.get("value") == chosen)]
    if stamps:
        if unlocked:
            chosen = carried.group(1) if carried else (stamps[0] if len(stamps) == 1 else None)
            if chosen:
                _put_verified(memory, "selected_stamp", chosen, durability="durable",
                              channel="dom_text", step=step, exact_text=chosen)
                memory["selected_stamp"] = chosen
                uh = memory["unverified_hypotheses"]
                if isinstance(uh, list):
                    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("value") == chosen)]
            else:
                for s in stamps:
                    _put_unverified(memory, f"stamp_{s}", s, step=step)
        elif not _has_verified(memory, "selected_stamp"):
            for s in stamps:
                _put_unverified(memory, f"stamp_{s}", s, step=step)
    if flat and not _has_verified(memory, "selected_stamp"):
        memory["selected_stamp"] = flat

    # [TODO 3.3] Biểu mẫu báo lỗi / dựng lại: hạ trạng thái biểu mẫu sang needs_reverify, giữ nguyên dữ kiện bền.
    invalid = any(isinstance(r, Mapping) and r.get("aria_invalid") for r in refs)
    if events["room_changed"]:
        memory["_form_dirty"] = False
    if (events["alert_appeared"] or events["form_rebuilt"] or invalid) and not events["room_changed"]:
        memory["_form_dirty"] = True
        vf = memory["verified_facts"]
        _put_verified(memory, "form_state", "needs_reverify", durability="ephemeral",
                      channel="page_events", step=step, status="needs_reverify")
        entries = vf.values() if isinstance(vf, dict) else vf
        for e in entries:
            if isinstance(e, dict) and e.get("durability") == "ephemeral":
                e["status"] = "needs_reverify"
    return memory
