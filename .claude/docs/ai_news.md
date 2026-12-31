# Tab AI: tin tức và bài X của lãnh đạo AI

## Thiết kế đã duyệt (29/12/2026)

- **Mục đích**: tin AI từ các trang đứng đầu, kèm phát ngôn trên X của CEO và kỹ sư AI. Mục Công nghệ chỉ có khoảng 20% tin nhắc tới AI nên tách tab riêng.
- **Cách lấy bài X đã cân nhắc**: X API chính thức (tự động, đầy đủ, 0,005 USD/bài đọc) hoặc oEmbed miễn phí với đường dẫn do tác vụ định kỳ tìm. **Chủ web chọn miễn phí**, chấp nhận có thể sót và chậm hơn.

## Nguồn tin

14 nguồn `"category": "ai"` trong `sources.json`, cùng pipeline với các mục khác ([news_pipeline.md](news_pipeline.md)).

- `"aiFilter": true`: nguồn tổng hợp, chỉ giữ bài khớp `_AI_RE` (tiêu đề + mô tả, lọc trước khi dịch). Nguồn đã chuyên về AI và nguồn user tự thêm không có cờ này. Lọc hết bài thì không tính là nguồn lỗi.
- TechCrunch trả 403 cho cả Render (29/12/2026) nên đã thay bằng Hugging Face; feed này không có mô tả, tin chỉ có tiêu đề.
- The Verge dùng Atom, DeepMind luôn trả gzip: `_feed_entries` và `fetch_feed_url` xử lý.
- Danh sách riêng của tài khoản cũ không có nguồn AI: `_with_default_ai` mượn nguồn mặc định khi chưa có nguồn AI nào. Xoá hết nguồn AI riêng thì nguồn mặc định hiện lại.

## Bài X

`ai_x_posts.json` chỉ lưu **đường dẫn**. `load_ai_posts()` đọc nội dung, tác giả từ `publish.x.com/oembed` và trả ở `GET /api/ai-posts`: 10 bài mới nhất trong 30 ngày.

- **Không lưu nội dung bài vào file, không sửa chữ**: `text` là nguyên văn từ oEmbed, bằng chứng bài có thật. `textVi` là bản dịch máy, hiện riêng ở dưới (chủ web yêu cầu 29/12/2026); `null` là máy chủ chưa dịch được, trình duyệt tự dịch. oEmbed bỏ qua tên trong URL nên phải kiểm tra `author_url`.
- X tự cắt bài dài (kết thúc bằng "…"); bản đầy đủ ở link gốc.
- Mỗi bài được đọc lại sau 24 giờ để bài đã xoá trên X cũng biến mất.
- Tài khoản theo dõi và vai trò: `AI_X_ACCOUNTS` trong `server.py`. Vai trò có thể đổi, cần soát lại định kỳ.

Thêm bài: `python3 scripts/add_ai_posts.py <url> ...`, rồi commit **chỉ** `ai_x_posts.json` lên `main`. Không cần Manual Deploy.
