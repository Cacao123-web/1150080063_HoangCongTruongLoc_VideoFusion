# Cài đặt VideoFusion trên Windows

## 1. Chuẩn bị máy

- [Python 3.12 64-bit và Python Launcher](https://www.python.org/downloads/windows/). Kiểm tra bằng `py -3.12 --version`.
- [PostgreSQL Server 14 trở lên](https://www.postgresql.org/download/windows/) đang chạy. Dùng pgAdmin hoặc SQL Shell (psql) để tạo database.
- [Bản dựng FFmpeg cho Windows](https://ffmpeg.org/download.html#build-windows) có bộ mã hóa `libx264` và AAC. Thêm thư mục `bin` chứa cả `ffmpeg.exe` và `ffprobe.exe` vào PATH, mở lại PowerShell và chạy `ffmpeg -version`, `ffprobe -version`.
- Git để clone. Nếu tải ZIP, có thể bỏ qua Git.
- Nếu dùng nguồn YouTube, cài Deno hoặc Node.js và thêm vào PATH. Có thể bắt đầu bằng video tải từ máy.
- Nếu chọn Studio cục bộ, cài Ollama và mở ứng dụng để API chạy ở `127.0.0.1:11434`.

## 2. Lấy mã nguồn

Đăng nhập GitHub bằng tài khoản đã được cấp quyền khi repository ở chế độ Private. Trên trang repository chọn **Code → Download ZIP**, giải nén rồi mở PowerShell tại thư mục có `run.py`. Với Git:

```powershell
git clone https://github.com/Cacao123-web/1150080063_HoangCongTruongLoc_VideoFusion.git VideoFusion
cd VideoFusion
```

## 3. Cài thư viện lần đầu

Chạy `01_INSTALL_WINDOWS.bat`, hoặc chạy các lệnh PowerShell sau:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Nếu pip báo lỗi, xử lý lỗi trước khi tiếp tục. Dùng `requirements.txt` cho Windows. `requirements-tested.txt` ghi lại các phiên bản của một đợt QA trên Linux.

## 4. Tạo PostgreSQL và cấu hình .env

Trong pgAdmin, tạo một Login Role có quyền đăng nhập, đặt mật khẩu riêng rồi tạo database `videofusion` với role đó làm owner. Có thể làm tương đương trong psql khi đăng nhập bằng tài khoản quản trị PostgreSQL:

```sql
CREATE ROLE videofusion_app LOGIN;
\password videofusion_app
CREATE DATABASE videofusion OWNER videofusion_app;
```

`\password` nhập mật khẩu qua lời nhắc của psql. Nếu dùng pgAdmin, đặt mật khẩu trong tab Definition của Login Role.

Sửa `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER` và `PGPASSWORD` trong `.env` theo kết nối thực tế. Với ví dụ trên, `PGDATABASE=videofusion` và `PGUSER=videofusion_app`. Mật khẩu PostgreSQL và mật khẩu Admin web được tạo ở hai bước riêng. Giữ `.env` trên máy và che thông tin bí mật khi quay màn hình. Các biến môi trường đã đặt trong phiên PowerShell được ưu tiên hơn `.env`.

Ứng dụng tạo thư mục `data/` và khóa phiên khi cần. Để SMTP trống nếu chưa dùng chức năng gửi mã khôi phục mật khẩu. Xem [cấu hình SMTP](docs/HUONG_DAN_QUEN_MAT_KHAU.md) khi cần bật.

## 5. Chọn cấu hình AI

| Nhu cầu | Thiết lập |
| --- | --- |
| Tóm tắt cơ bản và nhận dạng lời nói | Giữ `VF_AI_PROVIDER=local`. Chạy `04_DOWNLOAD_MODEL.bat` để tải faster-whisper theo `VF_WHISPER_MODEL` (mặc định `base`) vào cache Hugging Face. Các chế độ chỉ dùng hình ảnh hoặc âm thanh có thể chạy trước bước này. |
| Studio cục bộ | Giữ `VF_AI_PROVIDER=local`. Chạy `06_INSTALL_LOCAL_AI.bat` để cài PyTorch CPU và các thư viện AI, mở Ollama, rồi chạy `07_DOWNLOAD_AI_MODELS.bat`. Script tải Whisper, SmolVLM2 vào `models/smolvlm2/`, mô hình Ollama theo `VF_TEXT_MODEL` (mặc định `qwen2.5:3b`) và hai giọng Piper vào `models/voices/`. Một số tác vụ có thể tải Whisper dự phòng `small` khi cần. |
| Studio với Gemini | Đặt `VF_AI_PROVIDER=gemini`, điền `GEMINI_API_KEY` trong `.env` và dùng `VF_GEMINI_MODEL` tương thích (giá trị mặc định theo mã là `gemini-3.5-flash-lite`). Cài Piper và chuẩn bị giọng theo phần dưới. Gemini xử lý video ở Google, còn tạo giọng và kết xuất chạy tại máy. |

### Chuẩn bị Piper riêng cho Gemini

Chạy `.\.venv\Scripts\python.exe -m pip install piper-tts==1.8.0`. Tạo thư mục `models/voices/`. Trong kho [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices/tree/main), tải cả tệp `.onnx` và `.onnx.json` ở mỗi đường dẫn sau, giữ nguyên tên và lưu vào thư mục vừa tạo:

- `vi/vi_VN/vais1000/medium/`: `vi_VN-vais1000-medium.onnx` và `vi_VN-vais1000-medium.onnx.json`.
- `en/en_US/lessac/medium/`: `en_US-lessac-medium.onnx` và `en_US-lessac-medium.onnx.json`.

Kiểm tra quyền truy cập model và hạn mức dự án trong Google AI Studio trước khi gọi API. Xem [cấu hình Gemini](docs/HUONG_DAN_GEMINI.md). Có thể làm toàn bộ phần cài đặt và đăng nhập ở chế độ cục bộ.

## 6. Khởi tạo bảng và tạo Admin lần đầu

```powershell
.\.venv\Scripts\python.exe manage.py check-db
.\.venv\Scripts\python.exe manage.py create-admin
.\.venv\Scripts\python.exe manage.py check
```

`check-db` áp dụng `schema.sql` rồi in tên database và role đang kết nối. `manage.py init` cũng áp dụng schema. `create-admin` hỏi tên đăng nhập (3–30 ký tự a–z, 0–9 hoặc dấu gạch dưới), email và mật khẩu dài 10–128 ký tự. Mật khẩu được nhập hai lần. `check` kiểm tra PostgreSQL, FFmpeg/ffprobe và các gói cơ bản. Bước này chưa tải hoặc xác nhận chất lượng mô hình.

## 7. Chạy hằng ngày

```powershell
.\.venv\Scripts\python.exe run.py
```

Khi terminal báo địa chỉ, mở [http://127.0.0.1:8000](http://127.0.0.1:8000) và đăng nhập ở `/login`. Dừng bằng Ctrl+C. Giữ PostgreSQL đang chạy và mở Ollama trước khi dùng Studio cục bộ. Nếu đổi `VF_PORT`, mở địa chỉ theo terminal.

| Tệp BAT | Khi nào chạy | Tác dụng |
| --- | --- | --- |
| `01_INSTALL_WINDOWS.bat` | Lần đầu hoặc khi cài lại thư viện | Tạo venv, cài requirements, tạo `.env` nếu chưa có. |
| `05_INIT_POSTGRES.bat` | Lần đầu với database mới | Chạy `manage.py check-db`. Tạo database và cấu hình kết nối trước. |
| `02_CREATE_ADMIN.bat` | Khi cần tạo Admin | Chạy `manage.py create-admin`. |
| `04_DOWNLOAD_MODEL.bat` | Lần đầu dùng Whisper hoặc khi đổi model | Chạy `manage.py download-model`. |
| `06_INSTALL_LOCAL_AI.bat` | Lần đầu chuẩn bị Studio cục bộ | Cài thư viện AI Windows vào venv. |
| `07_DOWNLOAD_AI_MODELS.bat` | Lần đầu chuẩn bị model Studio cục bộ | Chạy `setup_ai.py`. Cần Ollama đang chạy. |
| `03_START_WINDOWS.bat` | Hằng ngày | Chạy `manage.py check`, mở địa chỉ mặc định và chạy `run.py`. Nếu trình duyệt mở trước khi server sẵn sàng, tải lại trang. |
