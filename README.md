# VideoFusion

VideoFusion là ứng dụng tóm tắt video và tạo video kể chuyện trên Windows với Python 3.12, Flask, PostgreSQL và FFmpeg. Có thể chạy Studio với AI cục bộ hoặc Google Gemini.

Xem [hướng dẫn cài đặt từng bước](HUONG_DAN_CAI_DAT.md) để lấy mã nguồn, cài thư viện, tạo PostgreSQL, cấu hình AI và tạo Admin. Sau khi cài xong, chạy từ thư mục dự án:

```powershell
.\.venv\Scripts\python.exe run.py
```

Mở [http://127.0.0.1:8000](http://127.0.0.1:8000). Có thể dùng `03_START_WINDOWS.bat` để kiểm tra môi trường và khởi động hằng ngày.

- [Thuật toán](ALGORITHM.md)
- [Hướng dẫn Gemini](docs/HUONG_DAN_GEMINI.md)
- [Cấu hình khôi phục mật khẩu](docs/HUONG_DAN_QUEN_MAT_KHAU.md)
