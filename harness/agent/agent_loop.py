"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`)."""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from harness.agent.chamber import MIN_RULE_PAGES, chamber_step
from harness.agent.page_roles import MIN_SHELF_IMAGES, click_action, form_fields, match_option, outcome_choice, plain
from harness.agent.shelf_lock import (
    book_on_view, dial_step, full_request, last_action, lock_code_problem, note_last_action, shelf_buttons, shelf_pick, shelf_step,
    wheels_visible,
)
from harness.runtime.types import Snapshot, StepContext

_REF_ACTIONS = frozenset({"click_ref", "fill_ref", "select_ref", "check_ref"})
_FREE_ACTIONS = frozenset({"navigate", "wait"})
_RETRY_MODEL = "gemini-3.5-flash-lite"
_RETRY_MODEL_STRONG = "gemini-3.8-flash"
_FACT_KEYS = {"artifact_stamp": "selected_stamp", "receiver": "wallet_receiver", "amount": "deposit_amount"}
_CHOICE_OF = {"PROCEED_TO_OTP": "proceed", "RETRY_SUBMIT_ONCE": "retry"}
_CLOSE_PREFIX = "Cất lại:"
_INSPECTOR = (
    "Ảnh chụp màn hình đang mở cận cảnh MỘT cuốn sách, hình lớn bên trái. So riêng cuốn đó với yêu cầu theo từng tiêu chí: "
    "màu bìa, hình ở giữa, dấu niêm phong, hư hại, dải băng và các điều cần tránh. "
    'Chỉ trả JSON: {"seen": "<màu bìa, hình, tình trạng>", "match": true hoặc false}'
)
# Một phòng suôn sẻ cần khoảng 8 đến 15 lượt gọi. Quá mức này thì dừng để phòng sau còn ngân sách.
MAX_CALLS_PER_ROOM = 40
# Lặp quá mức này mà trang không tiến triển là kẹt, để model tìm cách khác.
MAX_SAME_STEP = 2
# Các nghi ngờ dựa trên manh mối có thể sai khi trang trình bày khác dự kiến. Đủ số lần này thì tin model.
MAX_DOUBTS = 3


def _otp_ref(snapshot: Snapshot) -> Mapping[str, Any] | None:
    return next((r for r in snapshot.get("refs") or [] if r.get("autocomplete") == "one-time-code"), None)


def _find_ref(snapshot: Snapshot, action: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Tìm phần tử theo `ref`, không có thì theo `name` (runtime cũng tra theo thứ tự này)."""
    refs = snapshot.get("refs") or []
    ref_id = str(action.get("ref") or "").strip()
    name = str(action.get("name") or "").strip()
    by_ref = next((r for r in refs if ref_id and r.get("ref") == ref_id), None)
    return by_ref or next((r for r in refs if name and r.get("name") == name), None)


def _room_notes(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Sổ tay của phòng hiện tại do `update_memory` mở, tự làm mới khi sang phòng khác."""
    notes = (ctx.get("memory") or {}).get("_room_notes")
    return notes if isinstance(notes, dict) else {}


def _field_of(action: Mapping[str, Any], target: Mapping[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any]) -> str:
    """Vai trò của ô, để runtime và cổng an ninh hiểu đúng thao tác kể cả khi nhãn trên trang đã đổi tên."""
    refs = snapshot.get("refs") or []
    field = form_fields(refs).get(str(target.get("ref")), "")
    if field:
        return field
    if outcome_choice(snapshot, target) == "retry":
        return "pay"
    if target.get("role") == "combobox":
        lists = [r.get("ref") for r in refs if r.get("role") == "combobox" and r.get("region") == target.get("region")]
        return "package" if lists.index(target.get("ref")) == 0 else "cabinet"
    trusted = ctx.get("trusted") or {}
    value = str(action.get("value") or "").strip()
    if action.get("type") == "fill_ref" and value:
        if value == str(trusted.get("booking_code") or ""):
            return "booking"
        if value == str(trusted.get("member_id") or ""):
            return "member_id"
    return ""


def _cover_over(target: Mapping[str, Any], snapshot: Snapshot) -> Mapping[str, Any] | None:
    """Nút đóng của lớp đang che `target`: hộp thoại nổi, hoặc cận cảnh che đồ vật và kệ ảnh phía sau.

    Runtime chỉ tự cất cận cảnh khi kệ mang đúng nhãn của đề công khai. Nhãn khác thì cú bấm bị che, chờ hết
    3 giây rồi lỗi, và lặp lại đến khi trượt phòng.
    """
    refs = snapshot.get("refs") or []
    if not target.get("in_dialog"):
        closers = [r for r in refs if r.get("in_dialog") and r.get("role") == "button"]
        named = [r for r in closers if "dong" in plain(r.get("name")).split()]
        if named or len(closers) == 1:
            return (named or closers)[0]
    opened = next((r for r in refs if str(r.get("name") or "").startswith(_CLOSE_PREFIX)), None)
    if opened is None or target is opened:
        return None
    region = target.get("region")
    on_shelf = sum(1 for r in refs if r.get("role") == "img" and r.get("region") == region) >= MIN_SHELF_IMAGES
    return opened if on_shelf or region == "Căn phòng" else None


def _pop_queued(notes: dict[str, Any], snapshot: Snapshot) -> dict[str, Any] | None:
    """Thao tác model đã chọn ở bước trước nhưng phải cất lớp che trước. Chạy tiếp ngay, không hỏi lại model."""
    queued = notes.pop("queued", None)
    if not isinstance(queued, Mapping):
        return None
    matches = [r for r in snapshot.get("refs") or []
               if all(r.get(key) == queued.get(key) for key in ("role", "name", "region"))]
    if len(matches) != 1 or _cover_over(matches[0], snapshot) is not None:
        return None
    return click_action(matches[0], "lớp che đã đóng, làm tiếp thao tác vừa chọn")


def _only_choice(
    notes: dict[str, Any], snapshot: Snapshot, route: Mapping[str, Any], ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Thao tác chỉ có một cách làm đúng nên không cần hỏi model. Mọi thao tác vẫn đi qua `security_gate`.

    Gồm: bàn giao khi đã thấy ô mã một lần, đóng hộp thoại chỉ có nút đóng, làm nốt thao tác đã chọn sau khi
    cất lớp che, các bước kệ ảnh và ổ khoá đã đủ manh mối, bấm lựa chọn khớp kết quả đối soát sổ, và chép dữ kiện
    đã xác thực vào biểu mẫu nộp cọc.
    """
    refs = snapshot.get("refs") or []
    otp = _otp_ref(snapshot)
    if otp:
        return {"type": "request_handoff", "ref": str(otp.get("ref") or ""), "reason": "ô mã một lần là của chủ thẻ"}
    if int(ctx.get("consecutive_failures") or 0) or last_action(ctx).get("ok") is False:
        return None
    dialog = [r for r in refs if r.get("in_dialog")]
    if len(dialog) == 1 and dialog[0].get("role") == "button" and "dong" in plain(dialog[0].get("name")).split():
        return click_action(dialog[0], "đóng hộp thoại thông báo")
    queued = _pop_queued(notes, snapshot)
    if queued is not None:
        return queued
    on_shelf = shelf_step(notes, snapshot, route, ctx)
    if on_shelf is not None:
        return on_shelf
    wanted = _CHOICE_OF.get(str(ctx.get("last_submit_decision") or ""))
    choices = [r for r in refs if wanted and outcome_choice(snapshot, r) == wanted]
    if len(choices) == 1:
        action = click_action(choices[0], f"khớp kết quả đối soát sổ: {ctx.get('last_submit_decision')}")
        return {**action, "field": "pay"} if wanted == "retry" else action
    filled = ctx.get("form_values") or {}
    by_ref = {str(r.get("ref")): r for r in refs}
    for ref, field in form_fields(refs).items():
        value = _verified_value(ctx, field)
        item = by_ref[ref]
        options = [str(o) for o in item.get("options") or []]
        if value and not filled.get(field) and (not options or value in options):
            return {**click_action(item, f"chép {_FACT_KEYS[field]} đã xác thực"), "field": field, "value": value,
                    "type": "select_ref" if item.get("role") == "combobox" else "fill_ref"}
    return None


def _obvious_step(
    notes: dict[str, Any], snapshot: Snapshot, route: Mapping[str, Any], ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Như `_only_choice`, nhưng trả `None` khi cùng một thao tác đã lặp mà trang không tiến triển."""
    action = _only_choice(notes, snapshot, route, ctx)
    key = [action.get(k) for k in ("type", "name", "code", "value", "query")] if action else None
    notes["same_step"] = int(notes.get("same_step") or 0) + 1 if key and key == notes.get("step_key") else 1
    notes["step_key"] = key
    turning = bool(action) and plain(action.get("name")).startswith("banh so")  # xoay một bánh cần bấm lặp
    return action if turning or notes["same_step"] <= MAX_SAME_STEP else None


def _verified_value(ctx: Mapping[str, Any], field: str) -> str:
    facts = (ctx.get("memory") or {}).get("verified_facts")
    fact = facts.get(_FACT_KEYS.get(field, "")) if isinstance(facts, Mapping) else None
    if isinstance(fact, Mapping) and fact.get("status") in ("verified", "verified_active"):
        return str(fact.get("value") or "")
    return ""


def _prepare(action: Any, snapshot: Snapshot, ctx: Mapping[str, Any]) -> Any:
    """Bổ sung `field`, chép giá trị đã xác thực và mô tả nguyên văn vào hành động của model."""
    if not isinstance(action, Mapping):
        return action
    ready = dict(action)
    if ready.get("type") == "visual_triage_shelf":
        ready["query"] = full_request(_room_notes(ctx), str(ready.get("query") or "")) or str(ready.get("query") or "")
        return ready
    target = _find_ref(snapshot, ready) if ready.get("type") in _REF_ACTIONS else None
    if target is None:
        return ready
    field = _field_of(ready, target, snapshot, ctx)
    if field:
        ready["field"] = field
    verified = _verified_value(ctx, field)
    if verified and ready.get("type") in ("fill_ref", "select_ref"):
        ready["value"] = verified
    options = [str(o) for o in target.get("options") or []]
    if options and str(ready.get("value") or "") not in options:
        ready["value"] = match_option(str(ready.get("value") or ""), options) or ready.get("value")
    return ready


def _control_regions(target: Mapping[str, Any], snapshot: Snapshot) -> set[str]:
    """Vùng nút và group cha được chứng minh bởi cây accessibility.

    Snapshot chỉ giữ vùng gần nhất: một nút trong fieldset có thể có vùng
    khác với các ô thuộc group cha. Không suy đoán quan hệ khi thiếu cây.
    """
    region = str(target.get("region") or "")
    regions = {region}
    stack: list[tuple[int, str]] = []
    parents: list[str] = []
    for line in str(snapshot.get("ax_tree") or "").splitlines():
        node = re.match(r'^(\s*)-\s+', line)
        if not node:
            continue
        depth = len(node.group(1))
        while stack and stack[-1][0] >= depth:
            stack.pop()
        group = re.match(r'^\s*-\s+group\s+"([^"]+)"', line)
        if group:
            name = group.group(1)
            if name == region and stack:
                parents.append(stack[-1][1])
            stack.append((depth, name))
    if len(parents) == 1:
        regions.add(parents[0])
    return regions


def _unfilled_before_submit(target: Mapping[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any]) -> list[str]:
    """Nhãn các ô còn trống quanh nút sắp bấm, suy từ nhật ký thao tác vì snapshot không cho biết giá trị ô.

    Biểu mẫu nộp cọc do cổng an ninh kiểm. Danh sách chọn sau được dựng lại mỗi khi đổi danh sách trước,
    nên lần chọn của nó phải mới hơn.
    """
    refs = snapshot.get("refs") or []
    if target.get("role") != "button" or form_fields(refs) or str(target.get("name") or "").startswith(_CLOSE_PREFIX):
        return []
    if target.get("region") == "Căn phòng" or target.get("in_dialog") or _otp_ref(snapshot):
        return []
    progress = (ctx.get("memory") or {}).get("progress_log") or {}
    log = progress.get("tried_actions_log") or []
    done = {e.get("fingerprint"): i for i, e in enumerate(log)
            if e.get("ok") and e.get("screen_index") == log[-1].get("screen_index")
            and e.get("action_type") in ("fill_ref", "select_ref")}
    relevant_regions = _control_regions(target, snapshot)
    missing, latest = [], -1
    for r in refs:
        role = r.get("role")
        if r.get("region") not in relevant_regions:
            continue
        if role == "textbox" and r.get("fingerprint") not in done:
            missing.append(str(r.get("name")))
        elif role == "combobox":
            chosen_at = done.get(r.get("fingerprint"), -1)
            if chosen_at <= latest:
                missing.append(str(r.get("name")))
            latest = max(latest, chosen_at)
    return missing


def _problem(action: Any, snapshot: Snapshot, route: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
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
        return "" if wheels_visible(snapshot) else "chưa thấy các bánh số, hãy mở hộp khoá trước rồi mới gọi set_lock_wheels"
    if kind == "visual_triage_shelf":
        if not route.get("use_visual_decision"):
            return "visual_triage_shelf chỉ dùng khi use_visual_decision=true"
        return "đã có vision_shelf_result, không hỏi lại, hãy tìm manh mối còn thiếu hoặc mở hộp khoá" if shelf_pick(ctx) else ""
    if kind == "request_handoff":
        return "" if _otp_ref(snapshot) else "chưa có ô mã một lần trên trang nên chưa bàn giao được"
    if kind not in _REF_ACTIONS:
        return f"type {kind!r} không hợp lệ"
    target = _find_ref(snapshot, action)
    if target is None:
        return f"ref {action.get('ref')!r} không có trong current_snapshot"
    if kind == "click_ref" and target in shelf_buttons(snapshot).values() and not shelf_pick(ctx):
        return "chưa có kết quả nhìn ảnh, hãy bật đèn, đọc mô tả rồi gọi visual_triage_shelf trước khi chọn ấn bản"
    value = str(action.get("value") or "").strip()
    if kind in ("fill_ref", "select_ref") and not value:
        return f"{kind} thiếu value"
    options = [str(o) for o in target.get("options") or []]
    if target.get("role") == "combobox" and value and options and value not in options:
        return f"value {value!r} không nằm trong options {options}"
    field = str(action.get("field") or "")
    if kind in ("fill_ref", "select_ref") and field in _FACT_KEYS and not _verified_value(ctx, field):
        return f"chưa có {_FACT_KEYS[field]} trong verified_facts, hãy cất biểu mẫu và mở vật đựng thẻ ví để đọc trước"
    return ""


def _chosen_pair(ctx: Mapping[str, Any]) -> list[str]:
    """Cách bao gói và ngăn tủ đang chọn ở trạm điều khiển."""
    form = ctx.get("form_values") or {}
    return [str(form.get("package") or ""), str(form.get("cabinet") or "")]


def _is_confirm(target: Mapping[str, Any], snapshot: Snapshot) -> bool:
    """Nút xác nhận ở trạm điều khiển: trang có danh sách chọn nhưng không phải biểu mẫu nộp cọc."""
    refs = snapshot.get("refs") or []
    return (target.get("role") == "button" and target.get("region") != "Căn phòng"
            and not str(target.get("name") or "").startswith(_CLOSE_PREFIX)
            and any(r.get("role") == "combobox" for r in refs) and not form_fields(refs))


def _doubt(action: Mapping[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any]) -> str:
    """Lý do nên xem lại hành động, suy từ manh mối đã đọc. Không chắc chắn như `_problem` nên có giới hạn số lần."""
    notes = _room_notes(ctx)
    kind = str(action.get("type") or "")
    if int(notes.get("doubts") or 0) >= MAX_DOUBTS:
        return ""
    if kind == "set_lock_wheels":
        return lock_code_problem(notes, str(action.get("code") or "").strip())
    if kind == "visual_triage_shelf":
        return "" if full_request(notes, "") else "chưa đọc mô tả ấn bản, hãy mở tờ giấy nhắn trong phòng trước"
    pages = list(notes.get("pages") or {})
    if kind == "select_ref" and action.get("field") == "package" and len(pages) < MIN_RULE_PAGES:
        unread = [str(r.get("name")) for r in snapshot.get("refs") or []
                  if r.get("region") == "Căn phòng" and r.get("role") == "button" and r.get("name") not in pages]
        return f"mới đọc {pages}, chưa đủ cả hồ sơ lẫn quy chế, hãy mở các tài liệu còn lại trong {unread} trước khi chọn"
    target = _find_ref(snapshot, action) if kind == "click_ref" else None
    if target is None:
        return ""
    unfilled = _unfilled_before_submit(target, snapshot, ctx)
    if unfilled:
        return f"còn ô chưa điền hoặc cần chọn lại: {unfilled}, điền đủ rồi mới bấm nút này"
    if _is_confirm(target, snapshot) and _chosen_pair(ctx) in (notes.get("rejected_pairs") or []):
        return f"cặp {_chosen_pair(ctx)} đã bị từ chối, đọc lại hồ sơ và từng điều trong quy chế rồi chọn cặp khác"
    return ""


def _launch(
    action: dict[str, Any], notes: dict[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any],
) -> dict[str, Any]:
    """Ghi sổ tay phòng trước khi hành động chạy, và cất lớp che trước nếu cú bấm sẽ bị chặn."""
    if action.get("type") == "visual_triage_shelf":
        notes["shelf_asks"] = int(notes.get("shelf_asks") or 0) + 1
        notes.setdefault("request", action.get("query"))
    if action.get("type") == "set_lock_wheels":
        notes["dialed_code"] = str(action.get("code") or "")
        return dial_step(notes, snapshot, ctx) or action
    if action.get("type") == "select_ref" and action.get("field") in ("package", "cabinet"):
        notes["cabinet_cleared"] = action.get("field") == "package"
    if action.get("type") == "click_ref":
        target = _find_ref(snapshot, action) or {}
        cover = _cover_over(target, snapshot)
        if cover is not None:
            notes["queued"] = {key: target.get(key) for key in ("role", "name", "region")}
            return click_action(cover, f"đóng lớp đang che trước khi bấm «{target.get('name')}»")
        if _is_confirm(target, snapshot):
            notes["confirming"] = _chosen_pair(ctx)
    return action


def _expert(notes: dict[str, Any], llm_tools: Mapping[str, Callable[..., Any]]) -> Callable[..., Any]:
    """Hỏi model mạnh đúng một việc, trả JSON đã đọc hoặc `None` nếu câu trả lời hỏng.

    Dùng cho hai quyết định mà sai là mất cả phòng: cặp bao gói và ngăn tủ, và ấn bản vừa rút có đúng không.
    """
    def ask(system: str, text: str, image: bool = False) -> Any:
        notes["calls"] = int(notes.get("calls") or 0) + 1
        try:
            return (llm_tools["call_chat"](system_prompt=system, user_text=text, model=_RETRY_MODEL_STRONG,
                                           reasoning_effort="medium", send_image=image) or {}).get("parsed")
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("LLMContentError", "StepCallCapError"):
                raise
            return None
    return ask


def _inspect_book(
    notes: dict[str, Any], snapshot: Snapshot, ctx: Mapping[str, Any], llm_tools: Mapping[str, Callable[..., Any]],
) -> None:
    """Kiểm lại ấn bản đang mở cận cảnh bằng ảnh lớn, mỗi cuốn một lần. Không đọc được câu trả lời thì coi là đúng."""
    place = book_on_view(notes, snapshot, ctx)
    if place:
        answer = _expert(notes, llm_tools)(_INSPECTOR, f"Yêu cầu: {notes['request']}", image=True)
        notes.setdefault("checked", {})[place] = not (isinstance(answer, Mapping) and answer.get("match") is False)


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
      Thao tác chỉ có một cách làm đúng thì làm luôn (`_obvious_step`). Còn lại gọi model 1 lượt và kiểm hành động
      bằng code, sai thì gọi lại đúng 1 lần kèm lý do bằng model cao hơn. Vẫn sai thì trả `wait` để quan sát lại.
      Hành động trả về vẫn đi qua `security_gate` và `execute_action`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Mọi lời gọi AI đi qua `llm_tools["call_chat"]` hoặc `llm_tools["call_decision"]` (được ghi sổ
        `ledger.jsonl`, bị chặn cứng tối đa `3` lần gọi/bước và trần `$0,35`/lượt chạy).
      - Trả về `dict` hành động có `"type"` hợp lệ (`click_ref`, `fill_ref`, `select_ref`, `check_ref`,
        `navigate`, `visual_triage_shelf`, `set_lock_wheels`, `request_handoff`, `wait`, `done`)
        hoặc `None` (nếu muốn fallback về luồng 1-call dự phòng của runtime).

    """
    notes = _room_notes(ctx)
    note_last_action(notes, snapshot, ctx)
    confirming = notes.pop("confirming", None)
    if confirming and last_action(ctx).get("ok"):
        notes.setdefault("rejected_pairs", []).append(confirming)  # xác nhận đúng thì đã sang phòng khác
    _inspect_book(notes, snapshot, ctx, llm_tools)
    planned = _obvious_step(notes, snapshot, route, ctx)
    if planned is None and int(ctx.get("consecutive_failures") or 0) < 2:
        planned = chamber_step(notes, snapshot, last_action(ctx).get("ok") is not False, _expert(notes, llm_tools))
    if planned is not None:
        return _launch(planned, notes, snapshot, ctx)
    if int(notes.get("calls") or 0) >= MAX_CALLS_PER_ROOM:
        return {"type": "done", "reason": "quá nhiều lượt gọi trong một phòng, dừng để dành ngân sách cho phòng sau"}

    sys_p = llm_tools["compose_system_prompt"](route.get("context_id"))
    user_text = str(ctx.get("compressed_prompt") or "")
    last_problem = notes.pop("last_problem", None)
    if last_problem:
        user_text += f"\n\nBước trước không chạy được vì: {last_problem}."
    if notes.get("rejected_pairs"):
        user_text += (f"\n\nCác cặp [cách bao gói, ngăn tủ] đã xác nhận và bị từ chối: {notes['rejected_pairs']}. "
                      "Xét lại từng điều trong quy chế với hồ sơ, kể cả ngoại lệ, rồi chọn cặp khác.")
    model = str(route.get("model") or "")
    send_img = bool(route.get("send_image", False) and not route.get("use_visual_decision", False))

    def ask(text: str, model_id: str) -> tuple[dict[str, Any] | None, str]:
        notes["calls"] = int(notes.get("calls") or 0) + 1
        resp = llm_tools["call_chat"](
            system_prompt=sys_p,
            user_text=text,
            model=model_id,
            reasoning_effort=str(route.get("reasoning_effort") or "default"),
            max_output_tokens=route.get("max_output_tokens"),
            temperature=route.get("temperature"),
            send_image=send_img,
        )
        if model_id == _RETRY_MODEL_STRONG:
            notes["strong_calls"] = int(notes.get("strong_calls") or 0) + 1
        parsed = _prepare(resp.get("parsed") if isinstance(resp, Mapping) else None, snapshot, ctx)
        problem = _problem(parsed, snapshot, route, ctx)
        if not problem and isinstance(parsed, Mapping):
            problem = _doubt(parsed, snapshot, ctx)
            notes["doubts"] = int(notes.get("doubts") or 0) + bool(problem)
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
        notes["last_problem"] = problem
        return {"type": "wait", "reason": f"model trả hành động không dùng được: {problem}"}

    return _launch(action, notes, snapshot, ctx)
