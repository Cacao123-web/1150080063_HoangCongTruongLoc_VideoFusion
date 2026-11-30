# Nguồn mô hình và thư viện AI

- SmolVLM2-500M-Video-Instruct, Hugging Face: https://huggingface.co/HuggingFaceTB/SmolVLM2-500M-Video-Instruct . Model card: Apache-2.0, tiếng Anh. Dùng pretrained, lấy mẫu khung hình; không fine-tune.
- Qwen2.5 3B: https://ollama.com/library/qwen2.5:3b . Mã nguồn gia đình mô hình: https://github.com/QwenLM/Qwen2.5 . Kiểm tra giấy phép cụ thể của checkpoint 3B trước khi phân phối thương mại; không mặc định tất cả bản Qwen cùng giấy phép.
- Ollama local API: https://docs.ollama.com/api/generate . Chỉ gọi loopback 127.0.0.1:11434; không dùng cloud model.
- Faster-Whisper: https://github.com/SYSTRAN/faster-whisper . ASR CPU INT8.
- Piper engine: https://github.com/OHF-Voice/piper1-gpl . GPL-3.0-or-later; cài như phụ thuộc, không đóng gói binary vào ZIP này.
- Giọng Việt: https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vais1000/medium . Dataset VAIS-1000, model card ghi CC-BY-4.0 cho dataset. Ghi công nguồn khi dùng.
- Giọng Anh: https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/lessac/medium . Xem MODEL_CARD được tải cùng giọng.

ZIP chứa mã tích hợp và trình tải, không chứa trọng số. Model cards của giọng đọc được giữ trong models/voices sau bước tải. Đây là sử dụng mô hình có sẵn, không nhận là tự huấn luyện hay nghiên cứu kiến trúc mới.
