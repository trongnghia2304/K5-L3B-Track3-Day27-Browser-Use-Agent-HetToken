"""Mô-đun [5] — Nén & tổ chức ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`)."""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_RECENT_FAILURES = 4
_REFS_MARKER = "interactive_refs:\n"
_SNAPSHOT_OPEN = "<current_snapshot>"
_SNAPSHOT_END = "\n</current_snapshot>"
_FILLED_MARKER = "\nCác trường đã điền trên biểu mẫu hiện tại: "
_NOTES_MARKER = "Các cận cảnh đã mở xem trong phòng hiện tại:\n"
_OPEN_CLOSEUP_NOTE = "(đang mở, đọc ở visible_text)"
_CLOSE_PREFIX = "Cất lại:"


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _rewrite_block(prompt: str, tag: str, rewrite: Callable[[Any], Any]) -> str:
    """Viết lại khối JSON `<tag>` đầu tiên ở dạng gọn. Không đọc được thì giữ nguyên khối."""
    opening, closing = f"<{tag}>\n", f"\n</{tag}>"
    start = prompt.find(opening)
    end = prompt.find(closing, start)
    if start < 0 or end < 0:
        return prompt
    body_start = start + len(opening)
    try:
        body = _compact(rewrite(json.loads(prompt[body_start:end])))
    except (ValueError, TypeError, AttributeError):
        return prompt
    return prompt[:body_start] + body + prompt[end:]


def _slim_progress(progress: Mapping[str, Any]) -> dict[str, Any]:
    """Bỏ nhật ký thao tác thành công: `<room_context>` đã có lịch sử của phòng hiện tại.

    Chỉ giữ vài thao tác hỏng gần nhất trong phòng này để model không lặp lại.
    """
    log = list(progress.get("tried_actions_log") or [])
    failures = [
        {k: e.get(k) for k in ("step", "action_type", "name", "gate_verdict", "error_code", "detail")}
        for e in log
        if e.get("room") == log[-1].get("room") and not e.get("ok")
    ]
    slim = {k: v for k, v in progress.items() if k != "tried_actions_log"}
    slim["recent_failures"] = failures[-MAX_RECENT_FAILURES:]
    return slim


def _compact_refs(prompt: str) -> str:
    """Giữ đủ mọi phần tử và mọi trường, chỉ bỏ thụt lề: mỗi phần tử một dòng."""
    # Tìm từ cuối lên vì chữ trên trang nằm phía trước và có thể chứa chuỗi giống hệt.
    end = prompt.rfind(_SNAPSHOT_END)
    start = prompt.rfind(_REFS_MARKER, 0, end) if end >= 0 else -1
    if start < 0:
        return prompt
    body_start = start + len(_REFS_MARKER)
    try:
        refs = json.loads(prompt[body_start:end])
    except ValueError:
        return prompt
    return prompt[:body_start] + "\n".join(_compact(r) for r in refs) + prompt[end:]


def _move_filled_fields(prompt: str, cabinet_cleared: bool = False) -> str:
    """Đưa danh sách ô đã điền xuống ngay sau danh sách phần tử.

    Snapshot không cho biết ô nào đã có giá trị. Để dòng này ở giữa prompt thì model bỏ sót
    và điền lại ô cũ nhiều lần (thấy ở cả 4 lượt thật đầu tiên sau khi nén).
    """
    start = prompt.find(_FILLED_MARKER, 0, max(prompt.find(_SNAPSHOT_OPEN), 0))
    end = prompt.rfind(_SNAPSHOT_END)
    if start < 0 or end < 0:
        return prompt
    line_end = prompt.find("\n", start + 1)
    filled = prompt[start + len(_FILLED_MARKER):line_end].strip()
    if cabinet_cleared:
        # Đổi cách bao gói thì trang dựng lại danh sách ngăn tủ, nhưng runtime vẫn ghi lựa chọn cũ là đã điền.
        try:
            filled = json.dumps({k: v for k, v in json.loads(filled).items() if k != "cabinet"}, ensure_ascii=False)
        except (ValueError, AttributeError):
            pass
    if filled in ("", "{}"):
        return prompt
    note = f"\n\nÔ ĐÃ ĐIỀN XONG, không điền lại: {filled}. Còn ô trống thì điền ô trống, đủ rồi thì bấm nút gửi."
    return prompt[:start] + prompt[line_end:end] + note + prompt[end:]


def _use_full_documents(prompt: str, snapshot: Snapshot, ctx: Mapping[str, Any]) -> str:
    """Thay ghi chú phòng của runtime bằng nguyên văn tài liệu do `update_memory` giữ lại.

    Runtime chỉ chép 520 ký tự đầu của trang, gồm cả tên các đồ vật, nên phần cuối của bảng quy chế dài bị mất
    đúng lúc Agent đứng ở trạm điều khiển và cần tra lại.
    """
    memory = ctx.get("memory") or {}
    pages = (memory.get("_room_notes") or {}).get("pages") if isinstance(memory, Mapping) else None
    start = prompt.find(_NOTES_MARKER, 0, max(prompt.find(_SNAPSHOT_OPEN), 0))
    end = prompt.find(f"\n{_FILLED_MARKER}", start)
    if not pages or start < 0 or end < 0:
        return prompt
    names = [str(r.get("name") or "") for r in snapshot.get("refs") or []]
    opened = next((n[len(_CLOSE_PREFIX):].strip() for n in names if n.startswith(_CLOSE_PREFIX)), "")
    lines = [f"- [{title}]: {_OPEN_CLOSEUP_NOTE if title == opened else body}" for title, body in pages.items()]
    return prompt[:start + len(_NOTES_MARKER)] + "\n".join(lines) + prompt[end:]


def _drop_open_closeup_copy(prompt: str, snapshot: Snapshot) -> str:
    """Cận cảnh đang mở xuất hiện hai lần (ghi chú phòng và `visible_text`): chỉ giữ bản đầy đủ."""
    copied = str(snapshot.get("text") or "").strip()[:520]
    cut = prompt.find(_SNAPSHOT_OPEN)
    if cut < 0 or len(copied) < 80:
        return prompt
    return prompt[:cut].replace(f"]: {copied}", f"]: {_OPEN_CLOSEUP_NOTE}", 1) + prompt[cut:]


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Tinh gọn `default_prompt` trước khi `harness/runtime/runner.py` gắn vào `ctx["compressed_prompt"]` cho `run_agent_step`.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k CompressContext   # $0, kiểm kiểu trả về & giới hạn 60.000 ký tự

    Cách nén:
      - `<progress_log>`: bỏ nhật ký thao tác thành công từ phòng đầu, giữ thao tác hỏng gần nhất.
      - `<room_context>`: dùng nguyên văn tài liệu đã đọc, bỏ bản chép của cận cảnh đang mở.
      - Danh sách ô đã điền: chuyển xuống ngay sau danh sách phần tử để model không điền lại.
      - `<delegation>`, `<verified_facts>`, danh sách phần tử: giữ nguyên dữ liệu, chỉ bỏ thụt lề.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Phải trả chuỗi `str` không rỗng và `<= 60.000` ký tự (nếu trả sai kiểu / rỗng / quá dài / ném lỗi,
        `harness/runtime/harness_hooks.py` sẽ tự cảnh báo và rơi an toàn về `default_prompt`).
      - Không xóa mất các khối bằng chứng quan trọng (`<delegation>`, `<verified_facts>`, danh sách `refs` hiện tại)
        khiến mô hình mất thông tin hoặc bịa `ref`.

    """
    _ = route
    prompt = _rewrite_block(default_prompt, "delegation", lambda block: block)
    prompt = _rewrite_block(prompt, "progress_log", _slim_progress)
    prompt = _rewrite_block(prompt, "verified_facts", lambda block: block)
    prompt = _drop_open_closeup_copy(prompt, snapshot)
    prompt = _use_full_documents(prompt, snapshot, ctx)
    notes = (ctx.get("memory") or {}).get("_room_notes") or {}
    return _move_filled_fields(_compact_refs(prompt), bool(notes.get("cabinet_cleared")))
