> **Bản nâng cấp AI local:** xem [NANG_CAP_AI_DOC_TRUOC.md](NANG_CAP_AI_DOC_TRUOC.md). Nội dung bên dưới mô tả bản cơ bản; phần AI mới và giới hạn được ghi trong hướng dẫn nâng cấp.

# Phương pháp đã cài đặt — đọc trước khi viết báo cáo

## Phạm vi thật của bản mã nguồn

Đây là hệ thống nghiên cứu cơ sở có thể chạy cục bộ, không phải mô hình học sâu mới và chưa có bằng chứng tốt hơn các công trình công bố. Flask phục vụ web; PostgreSQL lưu tài khoản/tác vụ; một worker con xử lý từng tác vụ; FFmpeg cắt ghép đầu ra.

Có ba luồng đặc trưng độc lập:

1. **Hình ảnh V:** chia video thành cửa sổ mặc định 5 giây. Lấy mẫu 1 khung/giây, thu nhỏ 160×90, histogram HSV 16×16 bins, đo khoảng cách Bhattacharyya với khung trước. Trung bình khoảng cách trong cửa sổ là điểm thay đổi hình ảnh.
2. **Âm thanh A:** FFmpeg chuyển audio thành PCM 16 kHz mono. Mỗi cửa sổ có điểm RMS + 0.5 × trung bình biến thiên dương của RMS khung 50 ms. Đây là đặc trưng âm học, tách biệt transcript; không phải mô hình phát hiện cảm xúc hoặc sự kiện âm thanh.
3. **Ngôn ngữ L:** faster-whisper, mô hình `base`, CPU INT8, beam 3, VAD bật, tự nhận diện ngôn ngữ. Gán transcript có giao thời gian vào cửa sổ. Biểu diễn TF-IDF unigram/bigram (tối đa 12.000 đặc trưng), đo độ gần với vector trung tâm tài liệu. Đây là độ đại diện từ vựng, chưa phải hiểu ngữ nghĩa sâu.

Mỗi dãy điểm được chuẩn hóa bằng percentile 5–95%, giới hạn [0,1]; dãy hằng nhận điểm 0. Nhận dạng lời nói là mô hình pretrained, không có fine-tuning trong bản này. Không có LLM sinh văn bản, BERT/BART/T5, attention fusion hoặc Transformer đa phương thức được huấn luyện. Nếu báo cáo/đề cương mô tả các phần đó như đã triển khai thì phải sửa cho đúng hoặc triển khai bổ sung; không gán tên mô hình không có trong code.

## Bốn chế độ thực nghiệm

| Chế độ | Điểm |
|---|---|
| visual | V |
| text | L; báo lỗi nếu không có lời nói |
| fusion | 0.3V + 0.2A + 0.5L khi đủ nguồn |
| adaptive | Trọng số ngôn ngữ mỗi cửa sổ nhân với độ tin cậy ASR, sau đó chuẩn hóa lại tổng trọng số |

Độ tin cậy dùng heuristic `exp(avg_logprob) × (1 - no_speech_prob)`, lấy trung bình các đoạn ASR giao cửa sổ. Đây không phải xác suất đã hiệu chuẩn. Trọng số hình ảnh/âm thanh không tự học. Nếu không có audio hoặc không có transcript trên toàn video, nhánh fusion/adaptive loại nguồn thiếu và chuẩn hóa lại trọng số. Báo cáo JSON ghi cảnh báo; giao diện không giả định vẫn có đủ ba nguồn.

Các trọng số 0.3/0.2/0.5 là mặc định kỹ thuật, chưa được tối ưu bằng dữ liệu. Cần điều chỉnh trên tập phát triển và khóa trước khi đánh giá tập kiểm thử. Biến thể adaptive là giả thuyết thử nghiệm, không được gọi là cải tiến hiệu quả trước khi có số liệu.

## Lựa chọn và dựng video

- Sắp xếp phân đoạn theo điểm giảm dần, nếu hòa điểm ưu tiên mốc thời gian sớm hơn.
- Chọn tham lam đến khi hết ngân sách; đoạn cuối có thể bị cắt ngắn để khớp ngân sách.
- Ngân sách là số giây nguyên người dùng chọn, từ 1 đến 600 giây và ngắn hơn video gốc. FFprobe đo thời lượng thành phẩm trước khi hệ thống xác nhận kết quả nằm trong khoảng ±10% so với mục tiêu.
- Sắp xếp các đoạn được chọn lại theo thời gian trước khi ghép.
- Dựng H.264, AAC nếu nguồn có audio, 25 FPS, tối đa 1280×720, giữ tỷ lệ, pixel format yuv420p, faststart.
- Thời lượng thực tế có thể lệch nhẹ do biên khung hình và mã hóa AAC.
- Văn bản đi kèm là transcript trích xuất từ các đoạn giao với vùng được chọn, không phải tóm tắt diễn giải hoặc bản dịch. Câu có thể vượt biên đoạn video.

Hạn chế đã biết: phân đoạn cố định có thể cắt giữa câu; chưa có chống trùng lặp dựa trên ngữ nghĩa; năng lượng lớn/thay đổi cảnh không luôn đồng nghĩa quan trọng; TF-IDF có thể bỏ sót ý hiếm; VAD/ASR có thể sai, nhất là giọng khó hoặc tiếng ồn. Không khẳng định nội dung đầu ra luôn giữ đủ ý chính.

## Đánh giá

Người làm nghiên cứu tự cung cấp tập khoảng thời gian tham chiếu. Gộp các khoảng chồng nhau trước khi tính:

- Precision = số giây giao nhau / số giây được hệ thống chọn.
- Recall = số giây giao nhau / số giây tham chiếu.
- F1 = trung bình điều hòa Precision và Recall.

Đây là **temporal-overlap F1**, chưa cài protocol đánh giá benchmark nhiều annotator cho TVSum/SumMe. ROUGE-1 tính overlap multiset token `\w+` giữa transcript trích xuất và bản tóm tắt tham chiếu. Không có ROUGE-L/ROUGE-2; token tiếng Việt theo âm tiết, không có bộ tách từ chuyên dụng.

Thời gian xử lý mỗi phương pháp bao gồm các nhánh mà nó thực sự chạy và ghép video. `visual` không chạy ASR; `text` không trích xuất hình ảnh. Thời gian trong cơ sở dữ liệu bao gồm tải YouTube nếu xảy ra; thời gian trong JSON bắt đầu sau tải nguồn. So sánh tốc độ nên dùng nguồn đã tải sẵn và mô hình đã tải trước, loại lần làm nóng, lặp nhiều lần trên cùng máy. Thực nghiệm dùng chung source và target; không tự tạo số liệu chất lượng.

## Hướng báo cáo trung thực

Mô tả đây là pipeline kết hợp điểm quyết định (late/score fusion), sử dụng mô hình ASR pretrained và các đặc trưng thủ công/TF-IDF. Có thể báo cáo kết quả thực nghiệm và phân tích đóng góp của từng nguồn. Phát biểu về tính mới cần tổng quan tài liệu riêng; việc có một website hoặc có ba nguồn đầu vào không tự chứng minh tính mới khoa học.
