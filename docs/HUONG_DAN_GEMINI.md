# Dùng Gemini trong VideoFusion

Mở PowerShell tại thư mục `VideoFusion`. Giữ các thiết lập PostgreSQL đang dùng trong `.env` và thêm các dòng dưới đây. Điền khóa Google AI Studio của dự án Gói miễn phí vào dòng `GEMINI_API_KEY` ngay trên máy.

```dotenv
VF_AI_PROVIDER=gemini
VF_GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_API_KEY=
```

| Biến | Giá trị và tác dụng |
| --- | --- |
| `VF_AI_PROVIDER` | `local` mặc định. `gemini` chuyển bước hiểu nguồn và viết lời kể của luồng Studio sang Google. |
| `VF_GEMINI_MODEL` | Mặc định `gemini-3.5-flash-lite`. Nếu đổi, chọn model Gemini Developer API hỗ trợ video, âm thanh, JSON có cấu trúc và có Free Tier trong dự án. |
| `GEMINI_API_KEY` | Khóa nhập trong `.env`. Biến cùng tên đã đặt trong môi trường tiến trình được ưu tiên. Ứng dụng truyền khóa tường minh cho SDK nên `GOOGLE_API_KEY` không ghi đè. |

Tệp `.env` nằm trong `.gitignore`. Giữ dự án ở Gói miễn phí. Hạn mức tính theo dự án và model, gồm số yêu cầu mỗi phút/ngày và token mỗi phút. Xem hạn mức của chính dự án trong AI Studio. Khi Google trả 429, VideoFusion thử lại hữu hạn theo thời gian chờ mà Google cung cấp. Nếu yêu cầu chờ vượt 60 giây, ứng dụng trả lỗi quota ngay để có thể thử lại sau. [Hạn mức Gemini](https://ai.google.dev/gemini-api/docs/rate-limits) · [Hạn mức dự án trong AI Studio](https://aistudio.google.com/rate-limit?timeRange=last-28-days)

## Cài đặt và chạy

Piper phải có các giọng tiếng Việt và tiếng Anh khi dùng lựa chọn tự nhận diện. FFmpeg và ffprobe phải có trong PATH. Dùng Python 3.12 của môi trường VideoFusion. Nếu môi trường ảo cũ báo Python đã bị di chuyển, sửa đường dẫn bằng cách dựng lại môi trường bằng Python 3.12 trên máy trước khi tiếp tục.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe gemini_ai.py
.\.venv\Scripts\python.exe run.py
```

Lệnh thứ hai chỉ gửi một yêu cầu văn bản ngắn qua SDK chính thức để kiểm tra khóa và model. Nếu VideoFusion đang chạy, kiểm tra hàng đợi, đợi tác vụ xong, rồi dừng phiên server cũ bằng Ctrl+C và khởi động lại một phiên. Để quay về xử lý cục bộ, đặt `VF_AI_PROVIDER=local` rồi nạp lại server theo cùng cách. [Google Gen AI Python SDK](https://googleapis.github.io/python-genai/)

Trong Studio, tải video hoặc nhập YouTube, chọn phút/giây và bấm **Bắt đầu tạo**. Mặc định Gemini chọn tiếng Việt hoặc tiếng Anh theo nguồn. Nếu Gemini không nhận diện được một trong hai, ứng dụng chọn tiếng Việt. Có thể chọn tiếng Việt hoặc English trực tiếp. MP4 và phụ đề xuất tự động. Mở kết quả để tải video, phụ đề, báo cáo hoặc sửa kịch bản. Để đổi thời lượng, mở video trong thư viện và tạo bản mới từ cùng video để dùng lại phân tích đã lưu.

## Giới hạn và dữ liệu gửi cho Google

- Google công bố đầu vào và đầu ra Standard miễn phí đối với `gemini-3.5-flash-lite` ở Free Tier. Model hỗ trợ video, âm thanh và JSON có cấu trúc. Giới hạn là 1.048.576 token đầu vào và 65.536 token đầu ra. [Giá Free Tier](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-flash-lite) · [Thông số model](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite)
- VideoFusion gửi bản MP4 nén chứa hình ảnh và âm thanh trên toàn bộ nguồn, chia thành các phần tối đa 180 giây. Các mốc tương đối được chuyển thành giây tuyệt đối của nguồn. Xử lý tĩnh của Gemini lấy mẫu hình khoảng 1 khung/giây và dùng khoảng 100–300 token mỗi giây video tùy độ phân giải xử lý. VideoFusion đặt trần 8.192 token đầu ra cho mỗi yêu cầu phân tích hoặc viết lời kể. Files API giới hạn 2 GB/tệp ở gói miễn phí. [Xử lý video](https://ai.google.dev/gemini-api/docs/video-understanding) · [Files API](https://ai.google.dev/gemini-api/docs/files)
- Google nhận các đoạn video nén và yêu cầu phân tích, sau đó nhận các ý chính có mốc nguồn và yêu cầu viết kịch bản. Google có thể dùng nội dung gửi qua Free Tier để cải thiện sản phẩm theo điều khoản dịch vụ. VideoFusion xóa tệp tạm phía Google sau mỗi phần và lưu dấu để thử dọn sau khi worker bị hủy hoặc gặp sự cố. Google tự hết hạn tệp Files API sau 48 giờ. [Điều khoản Gemini](https://ai.google.dev/gemini-api/terms) · [Lưu giữ tệp](https://ai.google.dev/gemini-api/docs/files)
- VideoFusion lưu phân tích hợp lệ theo mã SHA-256 của nguồn, provider, model, phiên bản prompt và thông số chia/nén. Kết quả Piper được đo theo từng đoạn để ghép cảnh và căn phụ đề. Gemini có tối đa hai lượt viết lại sau bản đầu. Khi nội dung có căn cứ chỉ đủ cho bản ngắn hơn, trang kết quả hiển thị thời lượng thật và lý do.

Khi cần truy vết, mở `gemini-diagnostics.jsonl` trong thư mục backend của tác vụ. Tệp ghi model thực tế, trạng thái tải lên, HTTP, lý do kết thúc và vị trí lỗi JSON hoặc mốc nguồn. Các phản hồi sai cấu trúc có nội dung được giữ riêng trong thư mục tác vụ để có thể tái hiện ngoại tuyến.
