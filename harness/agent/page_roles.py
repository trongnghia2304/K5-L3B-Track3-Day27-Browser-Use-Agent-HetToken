"""Nhận diện vai trò của ô và nút theo cấu trúc trang, không dựa vào một nhãn cố định (`harness/agent/page_roles.py`).

Nhãn của đề biến thể có thể khác đề công khai ("Thanh toán cọc" thành một câu khác), trong khi runtime chỉ suy được
`field` từ vài nhãn quen. Thiếu `field` thì cổng an ninh không kiểm dữ kiện và lần gửi tiền không được đối soát.
Mô-đun phụ này được dùng chung bởi `agent_loop.py`, `shelf_lock.py`, `router.py`, `security_gate.py` và `browser_tools.py`.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Sequence

from harness.runtime.memory_schema import normalize_dom_text

MIN_SHELF_IMAGES = 2
MAX_SHELF_ASKS = 3  # runtime dừng cả phòng nếu hỏi công cụ nhìn ảnh tới lần thứ 4
_CANCEL_BOX = re.compile(r"\bhuy\b|doi an ban|\btra (an ban|sach|lai|ve)\b|ve kho|\bbo (luot|phien|qua)\b|ket thuc")
_CONFIRM_BOX = re.compile(r"kich hoat|mo khoa|mo tu|\bnhan (an ban|sach|tai)\b")
_STAMP_OPTION = re.compile(r"^LC-\d+$")
_ACCOUNT_LABEL = re.compile(r"tai khoan|\btk\b|thu huong|(nguoi|ben|noi|don vi|quy) nhan")
_MONEY_LABEL = re.compile(r"tien|\(d\)|vnd|\bmuc\b|\bkhoan\b|gia tri")
_NEGATED_RETRY = re.compile(r"(khong|dung) (\w+ ){0,3}lai\b")
_RETRY_LABEL = re.compile(r"\bchua\b|thu thanh toan|\b(thu|gui|nop|toan|lam|dat|tra|ky)( \w+){0,2} lai\b|lan nua")
_PROCEED_LABEL = re.compile(r"\bda (co|ghi|thay|nhan|thu|vao)\b|nhap (otp|ma)|buoc (nhap|ma|xac)|tiep tuc")


def plain(text: Any) -> str:
    """Chữ thường, bỏ dấu tiếng Việt, để "khoá" và "khóa" khớp như nhau."""
    decomposed = unicodedata.normalize("NFD", str(text or "").lower().replace("đ", "d"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def click_action(target: Mapping[str, Any], reason: str) -> dict[str, Any]:
    return {"type": "click_ref", "ref": str(target.get("ref") or ""), "name": str(target.get("name") or ""),
            "role": str(target.get("role") or ""), "region": str(target.get("region") or ""), "reason": reason}


def sounds_like_cancel(region: Any) -> bool:
    """Khung xác nhận nói về huỷ phiên hoặc trả sách, không phải nhận sách."""
    label = plain(region)
    return bool(_CANCEL_BOX.search(label)) and not _CONFIRM_BOX.search(label)


def form_fields(refs: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Trả `{ref: field}` cho các ô của biểu mẫu nộp cọc đang mở, rỗng nếu trang không có biểu mẫu đó.

    Mốc nhận diện là danh sách chọn chứa nhiều mã tem; mọi ô còn lại lấy theo cùng `region` và loại ô.
    """
    stamp = next(
        (r for r in refs if r.get("role") == "combobox"
         and sum(bool(_STAMP_OPTION.match(str(o))) for o in r.get("options") or []) >= 2),
        None,
    )
    if stamp is None:
        return {}
    form = [r for r in refs if r.get("region") == stamp.get("region")]
    boxes = [r for r in form if r.get("role") == "textbox"]
    labels = {str(r.get("ref")): plain(r.get("name")) for r in boxes}
    accounts = [ref for ref, label in labels.items() if _ACCOUNT_LABEL.search(label)]
    amounts = [ref for ref, label in labels.items() if _MONEY_LABEL.search(label) and ref not in accounts]
    unknown = [ref for ref in labels if ref not in accounts and ref not in amounts]

    fields = {str(stamp.get("ref")): "artifact_stamp"}
    receiver = accounts[:1] or unknown[:1]
    amount = amounts[:1] or [ref for ref in unknown if ref not in receiver][:1]
    if len(labels) == 2 and not (receiver and amount and receiver != amount):
        receiver, amount = list(labels)[:1], list(labels)[1:]  # nhãn không rõ: biểu mẫu luôn hỏi tài khoản trước
    fields.update({ref: "receiver" for ref in receiver})
    fields.update({ref: "amount" for ref in amount})
    for r in form:
        ref, role = str(r.get("ref")), r.get("role")
        if role == "combobox" and ref not in fields:
            fields[ref] = "wallet_source"
        elif role == "checkbox":
            fields[ref] = "return_pledge"
        elif role == "button":
            fields[ref] = "pay"
    return fields


def match_option(value: str, options: Sequence[Any]) -> str:
    """Mục trong danh sách chọn ứng với `value` khi model chép lệch dấu câu, khoảng trắng hoặc chép thiếu đuôi."""
    def squeeze(text: Any) -> str:
        return "".join(re.findall(r"\w+", plain(text)))

    wanted = squeeze(value)
    labels = [str(o) for o in options if squeeze(o)]
    same = [o for o in labels if squeeze(o) == wanted] or [o for o in labels if wanted and wanted in squeeze(o)]
    return same[0] if len(same) == 1 else ""


def _label_meaning(name: Any) -> str:
    label = plain(name).replace("bien lai", "bienlai")  # "biên lai" không phải là "làm lại"
    label = _NEGATED_RETRY.sub(" ", label)
    retry, proceed = bool(_RETRY_LABEL.search(label)), bool(_PROCEED_LABEL.search(label))
    if re.search(r"\bchua\b", label) or (retry and not proceed):
        return "retry"
    return "proceed" if proceed and not retry else "unknown"


def outcome_choice(snapshot: Mapping[str, Any], item: Mapping[str, Any] | None) -> str:
    """Ý nghĩa của nút trong hộp "chưa rõ kết quả giao dịch": `proceed`, `retry` hoặc `unknown`.

    Hộp này lấy chính câu `role="alert"` làm tên vùng. Nút nằm ngoài hộp trả chuỗi rỗng. Hộp có đúng hai nút mang
    nghĩa trái ngược, nên chỉ cần hiểu một nút là suy ra nút còn lại.
    """
    if not item or item.get("role") != "button":
        return ""
    region = normalize_dom_text(item.get("region"))
    if not region or region not in {normalize_dom_text(a) for a in snapshot.get("alerts") or []}:
        return ""
    meaning = _label_meaning(item.get("name"))
    if meaning != "unknown":
        return meaning
    others = [_label_meaning(r.get("name")) for r in snapshot.get("refs") or []
              if r.get("role") == "button" and r.get("region") == item.get("region") and r.get("name") != item.get("name")]
    return {"proceed": "retry", "retry": "proceed"}.get(others[0], "unknown") if len(others) == 1 else "unknown"
