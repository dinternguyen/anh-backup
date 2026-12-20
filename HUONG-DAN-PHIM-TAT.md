# Phím tắt "Backup ảnh" trên iPhone

Phím tắt này tìm ảnh/video mới, hỏi server xem tấm nào đã có, rồi gửi những tấm còn thiếu lên
`https://anh.dinternguyen.com`. Server tự đẩy song song lên Google Photos và Dropbox.

Trước khi làm: vào dashboard → **Thiết bị** → nhập tên (vd. `iPhone 16`) → **Tạo token** → **Chép token**.

## 1. Tạo phím tắt

Mở app **Phím tắt** → **+** → đặt tên **Backup ảnh**. Thêm lần lượt các tác vụ:

1. **Văn bản** → dán token (bắt đầu bằng `anh_`). → **Đặt biến** tên `Token`.
2. **Tìm ảnh** (Find Photos)
   - Thêm bộ lọc: **Ngày thêm** · **trong khoảng thời gian gần nhất** · `3` **ngày**
   - Sắp xếp theo: **Ngày thêm** · **Cũ nhất trước**
   - (Không đặt giới hạn số lượng.)
3. **Lặp lại với từng mục** trong *Ảnh*. Bên trong vòng lặp:
   1. **Lấy chi tiết của ảnh** (Get Details of Photos) → **Tên** của *Mục lặp lại* → **Đặt biến** `Ten`.
   2. **Lấy chi tiết của ảnh** → **Ngày chụp** của *Mục lặp lại*.
   3. **Định dạng ngày** → *Ngày chụp* · Định dạng ngày: **ISO 8601**, bật **Bao gồm giờ ISO 8601** → **Đặt biến** `Chup`.
   4. **Văn bản**: `Ten`‑`Chup` (chèn 2 biến, nối bằng dấu `-`) → **Mã hóa URL** → **Đặt biến** `Key`.
   5. **Mã hóa URL** → *Ten* → **Đặt biến** `TenURL`. **Mã hóa URL** → *Chup* → **Đặt biến** `ChupURL`.
   6. **Lấy nội dung của URL**
      - URL: `https://anh.dinternguyen.com/api/has?format=text&key=` + biến **Key**
      - Phương thức: **GET**
      - Tiêu đề (Headers): `Authorization` = `Bearer ` + biến **Token** (có dấu cách sau Bearer)
   7. **Nếu** *Nội dung của URL* **là** `chua`  (server trả `co` hoặc `chua`):
      - **Lấy nội dung của URL**
        - URL: `https://anh.dinternguyen.com/api/upload?filename=` + **TenURL** + `&taken=` + **ChupURL** + `&key=` + **Key**
        - Phương thức: **POST**
        - Tiêu đề: `Authorization` = `Bearer ` + **Token**
        - Nội dung yêu cầu (Request Body): **Tệp** → chọn biến *Mục lặp lại*
      - **Thêm vào biến** `DaGui` ← *Nội dung của URL*
   8. **Kết thúc Nếu**
4. **Kết thúc Lặp lại**
5. **Đếm** *DaGui* → **Hiện thông báo**: `Đã gửi` *Đếm* `ảnh lên VPS`.
   (Không muốn thông báo thì bỏ bước này.)

> Nếu ô "Nếu" không hiện lựa chọn **là**, thêm tác vụ **Lấy văn bản từ đầu vào** ngay trước nó
> rồi đặt điều kiện trên *Văn bản* đó.

## 2. Cho nó tự chạy

**Phím tắt** → tab **Tự động hóa** → **+** → **Tạo mục tự động hóa cá nhân**:

- **Bộ sạc** → **Được kết nối** → **Chạy ngay lập tức** (tắt "Thông báo khi chạy" nếu muốn im lặng) →
  chọn phím tắt **Backup ảnh**.
- (Thêm tùy chọn) **Thời gian trong ngày** → 2:00 sáng hằng ngày → **Chạy ngay lập tức** → **Backup ảnh**.

Cắm sạc là ảnh mới lên VPS; server lo phần còn lại kể cả khi điện thoại đã rút sạc.

## 3. Lần đầu: đưa cả thư viện cũ lên

Tạo bản sao phím tắt, ở bước **Tìm ảnh** đổi bộ lọc thành *khoảng thời gian bạn muốn* (vd. từng năm một)
và chạy tay khi iPhone đang cắm sạc + Wi‑Fi. iOS có thể dừng phím tắt chạy quá lâu; cứ chạy lại,
những tấm đã gửi sẽ được bỏ qua nhờ bước kiểm tra `has`.

## Ghi chú

- Ảnh HEIC, Live Photo (phần ảnh tĩnh), video MOV đều nhận. Google Photos không nhận ảnh > 200 MB;
  video tối đa 20 GB.
- Tấm nào trùng nội dung (cùng SHA‑256) server tự bỏ qua, nên chạy lại không sinh bản trùng.
- Token mất/lộ: dashboard → **Thu hồi token**, tạo token mới, dán lại vào bước 1.
