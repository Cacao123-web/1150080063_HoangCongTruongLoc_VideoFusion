# Quên mật khẩu VideoFusion

## Cấu hình SMTP

Điền các biến sau vào `.env` trên máy chạy VideoFusion. `.env.example` có các giá trị mẫu.

| Biến | Giá trị |
| --- | --- |
| `VF_SMTP_HOST` | Máy chủ SMTP của nhà cung cấp gửi hoặc SMTP relay của tổ chức |
| `VF_SMTP_PORT` | Cổng do nhà cung cấp chỉ định, thường là `587` cho STARTTLS hoặc `465` cho TLS ngay khi kết nối |
| `VF_SMTP_TLS` | `starttls` hoặc `ssl` |
| `VF_SMTP_FROM` | Địa chỉ gửi được nhà cung cấp cấp quyền |
| `VF_SMTP_USERNAME` | Tên đăng nhập SMTP |
| `VF_SMTP_PASSWORD` | Thông tin xác thực SMTP do nhà cung cấp cấp |

Với relay TLS đã cấp quyền cho máy chủ, để trống cả tên đăng nhập và mật khẩu nếu relay hỗ trợ gửi theo cách đó. Người nhận dùng địa chỉ đã đăng ký với VideoFusion, bao gồm Gmail và các nhà cung cấp khác. Dịch vụ gửi trong cấu hình mẫu là SMTP chung.

## Migration và khởi động

Mở PowerShell tại thư mục VideoFusion. Dùng cấu hình PostgreSQL hiện tại trong `.env` và chạy:

```powershell
.\.venv\Scripts\python.exe manage.py init
.\.venv\Scripts\python.exe run.py
```

Migration thêm bảng và chỉ mục, có thể chạy lại. Ứng dụng cũng chạy migration khi khởi động. Khởi động lại sau khi đổi cấu hình SMTP. Giữ khóa ký phiên ổn định giữa các lần khởi động và các tiến trình web vì ứng dụng dùng khóa này để bảo vệ mã khôi phục. Ở môi trường triển khai, đặt cùng một giá trị bí mật mạnh cho `VF_SECRET_KEY` trên các tiến trình.

## Sử dụng

1. Mở `/login`, chọn **Quên mật khẩu?** và nhập email đã đăng ký.
2. Mở thư VideoFusion, nhập mã 6 chữ số trong 5 phút. Có thể yêu cầu gửi lại sau 60 giây. Sau khi hệ thống gửi được mã mới, mã trước hết hiệu lực.
3. Nhập và xác nhận mật khẩu mới từ 10 đến 128 ký tự trong vòng 5 phút sau khi xác minh.
4. Quay lại đăng nhập bằng mật khẩu mới. Các phiên trước đó và các yêu cầu khôi phục còn lại của tài khoản hết hiệu lực. Trạng thái khóa do Admin quản lý được giữ nguyên.

VideoFusion lưu địa chỉ tài khoản lúc đăng ký hoặc cập nhật tài khoản và hiện chưa có cờ xác minh email riêng. Địa chỉ SMTP hợp lệ đang gắn với tài khoản được dùng cho khôi phục. Nhập sai 5 lần sẽ khóa yêu cầu hiện tại. Hệ thống nhận tối đa 3 lượt yêu cầu gửi mỗi email và 10 lượt mỗi IP trong một giờ trượt, kể cả khi lần gửi gặp lỗi. IP là địa chỉ kết nối mà máy chủ web nhận được.

## Khi chưa nhận được thư

- Kiểm tra thư rác, mục quảng cáo và bộ lọc của hộp thư. Tìm theo tên VideoFusion.
- Kiểm tra máy chủ, cổng, chế độ TLS, thông tin xác thực SMTP và quyền dùng địa chỉ gửi. Kiểm tra kết nối đi ra từ máy chạy VideoFusion và nhật ký phía nhà cung cấp.
- Thông báo trên web có nội dung chung. Khi gửi thất bại, ứng dụng ghi cảnh báo vận hành chung trong log. Nếu lần gửi lại thất bại, mã trước vẫn dùng được cho đến khi hết hạn hoặc hết lượt thử.
- Kiểm thử thật qua một tài khoản VideoFusion test đã gắn email kiểm thử. Máy chủ SMTP chấp nhận thư là một mốc riêng. Để xác nhận thư vào hộp thư, mở hộp thư test và kiểm tra chính thư đó.
