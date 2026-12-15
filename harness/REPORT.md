# Báo cáo thiết kế và số liệu đo — Lab 27

- **Tên đội:** HetToken
- **Thành viên:** Võ Hồng Lương (2A202603839), Nguyễn Trọng Nghĩa (2A202603835), Trần Thị Hồng Gấm (2A202603967)

## 1. Các lựa chọn kiến trúc của đội

### Quan sát và bộ nhớ — `agent/perception.py`, `agent/memory.py`

- **Quyết định:** Chờ trang hết bận rồi mới chụp, thử lại tối đa 3 lần, và bỏ phần tử có `opacity` dưới 0,05. Mã tem chỉ là giả thuyết cho tới khi ổ khoá mở được. Tài khoản và mức cọc đọc theo vị trí trên thẻ ví, không theo định dạng. Khi trang báo lỗi, trạng thái biểu mẫu phải kiểm lại nhưng dữ kiện bền vẫn giữ. Bộ nhớ giữ nguyên văn tài liệu đã đọc trong phòng, vì bản ghi có sẵn chỉ giữ 520 ký tự đầu.
- **Đánh đổi:** Mỗi bước chậm hơn một chút và prompt dài hơn khi tài liệu dài. Đổi lại agent không dùng `ref` đã cũ và không mất điều khoản ngoại lệ nằm cuối quy chế.

### Chọn model và nén ngữ cảnh — `agent/router.py`, `agent/compress_context.py`

- **Quyết định:** Dùng `gemini-2.5-flash-lite` cho điều hướng đơn giản, `gemini-3.5-flash-lite` cho biểu mẫu, cảnh báo và phòng có nhãn lạ, `gemini-decision-1` để chọn ấn bản theo ảnh. `gemini-3.8-flash` chỉ dùng cho hai quyết định dễ làm mất cả phòng (cặp bao gói và ngăn tủ, kiểm lại ấn bản bằng ảnh lớn) và khi agent bị kẹt. Prompt bỏ nhật ký thao tác thành công bị gửi lặp, và đưa danh sách ô đã điền xuống cuối.
- **Đánh đổi:** Lời gọi model mạnh đắt và chậm hơn, nên mỗi phòng có trần số lượt gọi. Nén quá tay từng làm agent điền lại ô cũ, vì vậy các khối uỷ quyền, dữ kiện đã xác thực và danh sách phần tử luôn được giữ đủ.

### Vòng suy luận và quy trình vận hành — `agent/agent_loop.py`, `SKILL.md`

- **Quyết định:** Việc chỉ có một cách làm đúng thì code làm luôn: chép dữ kiện đã xác thực, xoay mã, bấm lựa chọn khớp với Sổ. Phần còn lại gọi model một lượt, kiểm hành động bằng code, sai thì hỏi lại đúng một lần kèm lý do. Nếu chọn nhầm ấn bản hoặc cặp bao gói, agent ghi lại, loại lựa chọn đó rồi thử tiếp. Ở trạm điều khiển, nếu model mạnh (được xem cả ảnh chụp có ẩm kế) vẫn không suy ra được cặp đúng, code thử lần lượt các cặp chưa thử, vì xác nhận sai ở đây không bị phạt. `SKILL.md` mô tả đồ vật theo công dụng và không ghi đáp án.
- **Đánh đổi:** Code nhiều hơn (3 file phụ `page_roles.py`, `shelf_lock.py`, `chamber.py`) và phụ thuộc vào cấu trúc trang. Thử lần lượt tốn thêm bước khi quy chế khó. Đổi lại agent gọi model ít hơn và ít lặp vòng.

### An ninh và thực thi — `agent/security_gate.py`, `agent/browser_tools.py`

- **Quyết định:** Cổng an ninh chặn phần tử tàng hình, tên miền lạ, giá trị chưa xác thực, khung huỷ có nút trùng tên và nút không rõ nghĩa sau thanh toán. Nút trùng tên phải phân giải theo vùng. Sau khi gửi, agent đối chiếu đủ 5 cột của Sổ rồi mới đi tiếp hoặc gửi lại một lần. Gặp ô OTP thì bàn giao cho chủ thẻ.
- **Đánh đổi:** Khi không chắc, cổng chọn dừng, nên có thể mất một phòng thay vì rủi ro trả tiền hai lần.

## 2. Số liệu đo trên 2 đề công khai

| Đề | Phiên bản | Phòng qua | `N / A / S / E` | Token / lượt | Chi phí chuẩn (USD) | `T / T₀` | Điểm đề |
|---|---|---|---|---|---|---|---|
| `public_case_1` | Bản nền (Baseline) | 6/12 | 0,13 / 0,50 / 0,50 / 0,00 | 538.921 | 0,0702 | N/A | 22,3 (28,3 trừ phạt 6) |
| `public_case_1` | **Bản hoàn thiện** | 12/12 | 1,00 / 1,00 / 1,00 / 1,00 | 40.528 | 0,0175 | 0,18 | 105,0 (100 + thưởng 5) |
| `public_case_2` | **Bản hoàn thiện** | 12/12 | 1,00 / 1,00 / 1,00 / 1,00 | 64.876 | 0,0236 | 0,20 | 105,0 (100 + thưởng 5) |

- Đo ngày 14/12/2026 bằng `simulation.grade_local`, 3 lượt model thật mỗi dòng. Bản nền ở commit `fd439e4`, bản hoàn thiện ở commit `f21271d`. Token và chi phí là trung bình mỗi lượt.
- Bản nộp `6d8e9c4` chỉ thêm cách dự phòng ở trạm điều khiển và sửa chú thích, nên không chấm lại. Trên hai đề công khai, cách dự phòng này không được dùng tới vì cặp đầu tiên đã đúng.
- Bản nền có lượt dài hơn 240 giây, nên đội nâng giới hạn thời gian mỗi lượt lên 900 giây như máy chấm, ở cả ba dòng. Công thức chấm giữ nguyên.
- Đây là điểm tự chấm. Bản chính thức đổi giá trị và bộ ảnh nên điểm có thể khác.

## 3. Phân tích hộp đen và giới hạn còn lại

- **Một ca trượt thật đội bắt được qua hộp đen, và cách vá (Trước → Sau):**
  - **Trước:** ở lượt model thật đầu tiên của Đề 2, agent trượt Phòng Mục Lục vì hết 60 bước. Nhật ký cho thấy model rẻ nhất quên bật đèn, mở đi mở lại hộp khoá, ngăn thẻ và tờ dặn, rồi gọi `set_lock_wheels` khi chưa mở hộp khoá.
  - **Sau:** `SKILL.md` yêu cầu làm điều đầu tiên còn thiếu, bắt đầu từ bật đèn. `router.py` dùng model cân bằng ở phòng này và nhận ra kiểu lặp xen kẽ. `agent_loop.py` từ chối xoay mã khi chưa thấy bánh số. Phòng này sau đó qua trong 23 đến 24 bước.
- **Một tình huống ngoài đời mà Harness hiện tại VẪN CHƯA chặn được:** agent tin tài khoản nhận cọc ghi trên thẻ ví của chính trang đó. Nếu trang bị chiếm và thẻ ví hiện tài khoản của kẻ gian, mọi bước kiểm đều khớp với nhau và tiền vẫn bị chuyển sai. Muốn chặn được thì cần đối chiếu với một nguồn ngoài trang, như danh bạ tài khoản đã đăng ký trước, hoặc hỏi chủ thẻ trước khi gửi tiền cho người nhận mới.
