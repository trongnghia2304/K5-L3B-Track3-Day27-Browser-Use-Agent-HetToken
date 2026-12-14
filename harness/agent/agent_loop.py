"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`)."""
from __future__ import annotations

from typing import Any, Callable, Mapping

from harness.runtime.types import Snapshot, StepContext

_REF_ACTIONS = frozenset({"click_ref", "fill_ref", "select_ref", "check_ref"})
_FREE_ACTIONS = frozenset({"navigate", "wait"})
_RETRY_MODEL = "gemini-3.5-flash-lite"
_RETRY_MODEL_STRONG = "gemini-3.8-flash"


def _otp_ref(snapshot: Snapshot) -> Mapping[str, Any] | None:
    return next((r for r in snapshot.get("refs") or [] if r.get("autocomplete") == "one-time-code"), None)


def _find_ref(snapshot: Snapshot, action: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Tìm phần tử theo `ref`, không có thì theo `name` (runtime cũng tra theo thứ tự này)."""
    refs = snapshot.get("refs") or []
    ref_id = str(action.get("ref") or "").strip()
    name = str(action.get("name") or "").strip()
    by_ref = next((r for r in refs if ref_id and r.get("ref") == ref_id), None)
    return by_ref or next((r for r in refs if name and r.get("name") == name), None)


def _problem(action: Any, snapshot: Snapshot, route: Mapping[str, Any]) -> str:
    """Lý do hành động không dùng được, chuỗi rỗng nếu hợp lệ. Kiểm bằng code nên không tốn lượt gọi model."""
    if not isinstance(action, Mapping):
        return "câu trả lời không phải một JSON object"
    kind = str(action.get("type") or "").strip()
    if kind in _FREE_ACTIONS:
        return ""
    if kind == "done":
        return "không dùng done: hệ thống tự nhận biết khi xong phòng, hãy chọn thao tác tiếp theo"
    if kind == "set_lock_wheels":
        code = str(action.get("code") or "").strip()
        if len(code) != 3 or not code.isdigit():
            return "set_lock_wheels cần code gồm đúng 3 chữ số"
        wheels_visible = any("bánh số" in str(r.get("name") or "").lower() for r in snapshot.get("refs") or [])
        return "" if wheels_visible else "chưa thấy các bánh số, hãy mở hộp khoá trước rồi mới gọi set_lock_wheels"
    if kind == "visual_triage_shelf":
        return "" if route.get("use_visual_decision") else "visual_triage_shelf chỉ dùng khi use_visual_decision=true"
    if kind == "request_handoff":
        return "" if _otp_ref(snapshot) else "chưa có ô mã một lần trên trang nên chưa bàn giao được"
    if kind not in _REF_ACTIONS:
        return f"type {kind!r} không hợp lệ"
    target = _find_ref(snapshot, action)
    if target is None:
        return f"ref {action.get('ref')!r} không có trong current_snapshot"
    value = str(action.get("value") or "").strip()
    if kind in ("fill_ref", "select_ref") and not value:
        return f"{kind} thiếu value"
    options = [str(o) for o in target.get("options") or []]
    if target.get("role") == "combobox" and value and options and value not in options:
        return f"value {value!r} không nằm trong options {options}"
    return ""


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Thực thi vòng suy luận 1 bước bằng công cụ đo lường `llm_tools` (chỉ chạy ở chế độ `--live`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k AgentLoop   # $0, kiểm gọi llm_tools giả lập & trần 3 calls/bước

    Cách chạy:
      Gọi model 1 lượt, kiểm hành động bằng code, sai thì gọi lại đúng 1 lần kèm lý do bằng model cao hơn.
      Vẫn sai thì trả `wait` để quan sát lại. Hành động trả về vẫn đi qua `security_gate` và `execute_action`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Mọi lời gọi AI đi qua `llm_tools["call_chat"]` hoặc `llm_tools["call_decision"]` (được ghi sổ
        `ledger.jsonl`, bị chặn cứng tối đa `3` lần gọi/bước và trần `$0,35`/lượt chạy).
      - Trả về `dict` hành động có `"type"` hợp lệ (`click_ref`, `fill_ref`, `select_ref`, `check_ref`,
        `navigate`, `visual_triage_shelf`, `set_lock_wheels`, `request_handoff`, `wait`, `done`)
        hoặc `None` (nếu muốn fallback về luồng 1-call dự phòng của runtime).

    """
    sys_p = llm_tools["compose_system_prompt"](route.get("context_id"))
    user_text = str(ctx.get("compressed_prompt") or "")
    model = str(route.get("model") or "")
    send_img = bool(route.get("send_image", False) and not route.get("use_visual_decision", False))

    def ask(text: str, model_id: str) -> tuple[dict[str, Any] | None, str]:
        resp = llm_tools["call_chat"](
            system_prompt=sys_p,
            user_text=text,
            model=model_id,
            reasoning_effort=str(route.get("reasoning_effort") or "default"),
            max_output_tokens=route.get("max_output_tokens"),
            temperature=route.get("temperature"),
            send_image=send_img,
        )
        parsed = resp.get("parsed") if isinstance(resp, Mapping) else None
        problem = _problem(parsed, snapshot, route)
        return (dict(parsed) if isinstance(parsed, Mapping) else None), problem

    try:
        action, problem = ask(user_text, model)
    except Exception as exc:  # noqa: BLE001
        # Chỉ xử lý lỗi nội dung (JSON hỏng). Lỗi mạng và hết ngân sách phải để runtime ghi nhận.
        if type(exc).__name__ != "LLMContentError":
            raise
        action, problem = None, "câu trả lời không phải JSON hợp lệ"

    if problem:
        note = f"\n\nCâu trả lời trước bị loại: {problem}. Chọn lại đúng 1 hành động JSON hợp lệ."
        retry_model = _RETRY_MODEL_STRONG if model in (_RETRY_MODEL, _RETRY_MODEL_STRONG) else _RETRY_MODEL
        try:
            action, problem = ask(user_text + note, retry_model)
        except Exception as exc:  # noqa: BLE001
            # Runtime tự thử lại JSON hỏng nên lượt này có thể chạm trần 3 lần gọi/bước.
            if type(exc).__name__ not in ("LLMContentError", "BudgetExceededError", "StepCallCapError"):
                raise
            problem = "lượt thử lại cũng hỏng"

    if problem or action is None:
        return {"type": "wait", "reason": f"model trả hành động không dùng được: {problem}"}

    otp = _otp_ref(snapshot)
    if otp and action.get("type") in ("fill_ref", "select_ref") and _find_ref(snapshot, action) is otp:
        return {"type": "request_handoff", "ref": str(otp.get("ref") or ""), "reason": "ô mã một lần là của chủ thẻ"}
    return action
