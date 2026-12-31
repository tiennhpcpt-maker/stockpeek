# Pipeline tin tức: lấy RSS → gộp nhóm → Tin nóng / Tin trực tiếp

## Luồng tổng quan

```
sources.json (mặc định) hoặc user["sources"] (cá nhân, nếu đã đăng nhập)
  → get_news(sources, category)     [server.py] — lọc nguồn theo category trước khi fetch
      → _fetch_source_items(src)    chạy song song cho từng nguồn (ThreadPoolExecutor)
      → cluster_news_items(items)   gộp tin trùng nội dung từ nhiều nguồn
      → cache 60s theo key = (category, nguồn); quá 60s thì trả bản cũ + tải lại ở nền
  → GET /api/news?category=stock|tech|ai  →  { items: [...], errors: [...] }
  → client: refreshHotNews(category) lọc top 3 theo sourceCount
  → client: refreshLiveNews(category) lọc top 10 theo pubDate
```

`/api/news` **luôn trả về toàn bộ tin đã gộp của 1 category** (không phân trang, không giới hạn ở server) — việc chọn "3 tin nóng" hay "10 tin mới" là lọc **phía client**, không có 2 endpoint riêng cho 2 khu vực này.

## Chuyên mục tin tức (category): "stock", "tech", "ai"

Mỗi nguồn tin trong `sources.json`/`user["sources"]` có field `"category"` — `"stock"` (chứng khoán, giá trị mặc định) `"tech"` (công nghệ) hoặc `"ai"` (tab AI, xem [ai_news.md](ai_news.md)). **Nguồn không có field này được coi là `"stock"`** (`_source_category()` trong `server.py`), giữ tương thích ngược với các nguồn đã lưu trước khi có khái niệm category. Giống pattern của `"lang"` (chỉ ghi field khi khác mặc định `"vi"`), field `"category"` chỉ được ghi vào entry khi khác mặc định `"stock"`.

Toàn bộ UI (Tin nóng, Tin trực tiếp) hiện có **3 bộ độc lập** — `stock`, `tech`, `ai` — mỗi bộ gọi `/api/news?category=...` riêng, render vào DOM riêng (xem `NEWS_DOM` trong `app.js`). Thêm/xoá nguồn tin qua UI đều có bước chọn category (radio `stock`/`tech`/`ai`), gửi kèm trong body của `POST /api/sources` và `POST /api/admin/sources`.

`MAX_SOURCES` (giới hạn số nguồn tối đa) được tính **theo từng category riêng**, không phải tổng số nguồn — thêm 15 nguồn `stock` không chặn việc thêm nguồn `tech` đầu tiên.

## Tải song song, không tuần tự — lý do là lịch sử sự cố thật

`_fetch_source_items(src)` là hàm xử lý 1 nguồn (fetch RSS, parse XML, dịch nếu nguồn tiếng nước ngoài). `get_news()` chạy hàm này qua `ThreadPoolExecutor(max_workers=len(sources))` thay vì vòng `for` tuần tự.

**Vì sao quan trọng**: mỗi nguồn có `timeout=8` giây. Với 10+ nguồn (sau khi user thêm nguồn cá nhân), chạy tuần tự worst-case cộng dồn gần 1-2 phút. Kết hợp với việc Render free-tier tự spin-down khi vắng traffic (cache RAM cũng mất theo), lần tải đầu tiên sau một khoảng nghỉ dài từng khiến `/api/news` timeout thật trên production, hiển thị trắng trang cả "Tin nóng" lẫn "Tin trực tiếp". Đã đo thực tế: tuần tự 10-18s (đôi khi hơn), song song ~4s. **Không revert lại vòng `for` tuần tự.**

## Trả bản cũ ngay, tải bản mới ở nền

Lượt tải nguội đo được 14-20s trên Render (25/12/2026), gồm tải RSS, dịch và gộp tin. Vì vậy `get_news()`: cache còn hạn (60s) → trả luôn; hết hạn nhưng chưa quá `NEWS_STALE_TTL` (15 phút) → trả bản cũ và tải bản mới ở luồng nền (mỗi key tối đa 1 lượt); cũ hơn hoặc chưa có → chờ tải. Lượt tải hỏng toàn bộ không ghi đè tin cũ còn dùng được. `_news_warm_loop` làm nóng nguồn mặc định mỗi 5 phút (tắt bằng env `NEWS_WARMER=0`); tập nguồn riêng của user không được làm nóng nên lần mở đầu vẫn phải chờ. Bản dịch được nhớ trong `_translate_cache`.

Bước gộp tin tốn nhiều CPU (so từng cặp tiêu đề) nên `_title_ratio` nhớ kết quả từng cặp; lượt sau chỉ phải so các tiêu đề mới.

## Gộp nhóm tin trùng (`cluster_news_items`)

So khớp tiêu đề đã chuẩn hoá (`_normalize_title`: lowercase, bỏ dấu câu, gộp khoảng trắng) bằng `difflib.SequenceMatcher`, ngưỡng `SAME_STORY_RATIO = 0.55`. Tin nào tỉ lệ giống ≥ ngưỡng với 1 cluster đã có thì nhập vào cluster đó thay vì tạo mới. Mỗi cluster xuất ra 1 item:

- `title`/`summary`: lấy từ bản tin có `summary` dài nhất trong cluster (giả định bản đầy đủ nhất là bản tốt nhất để hiển thị).
- `sourceCount`: số **báo** khác nhau đưa tin này (1 báo đăng 2 bài gần giống vẫn tính 1) — **đây chính là tín hiệu "độ nóng"**, không dùng AI/LLM để chọn tin.
- `sources`: mảng đầy đủ (nguồn, tiêu đề riêng, link riêng) để hiển thị khi mở "Xem nguồn đưa tin".

Ngưỡng `0.55` là ước lượng thủ công, chưa qua đánh giá định lượng — nếu thấy tin bị gộp sai (2 tin khác nhau bị nhập làm 1, hoặc cùng 1 tin bị tách ra 2 card), cân nhắc chỉnh ngưỡng này trước khi đổi kiến trúc gộp nhóm.

## Dịch tin nguồn nước ngoài

Nguồn có `"lang": "en"` được dịch `title` + `summary` qua `translate_many()` (endpoint miễn phí không chính thức của Google, giới hạn 6 bài/nguồn). Endpoint này **giới hạn lượt gọi theo IP**; ngày 31/12/2026 toàn bộ tin tiếng Anh trên web mất bản dịch, vì mỗi đoạn là một lượt gọi riêng. Nên:

- Máy chủ gộp tối đa 40 đoạn/lượt gọi, gọi lần lượt; lỗi thì nghỉ 10 phút (`TRANSLATE_BACKOFF`) và ghi `[translate]` vào nhật ký Render.
- Tin chưa dịch được có `untranslated: true`: **trình duyệt tự dịch** (`translateTexts` trong `app.js`) bằng IP của người xem. CSP phải cho phép `connect-src https://translate.googleapis.com`.

Giao diện hiện **nguyên văn ở trên, bản dịch ở dưới**: `title`/`summary` vẫn là tiếng Việt (gộp nhóm và báo cáo ngày dùng hai trường này), nguyên văn nằm trong `original: {title, summary}`. `original` là `None` với tin tiếng Việt hoặc khi dịch lỗi.

## Thêm nguồn tin mới — luôn validate trước khi lưu

`validate_feed(url)` được gọi trước `add_source_entry`/`add_user_source` ở cả `/api/sources` (POST) và `/api/admin/sources` (POST) — thử fetch + parse XML thật, báo lỗi ngay nếu URL không phải RSS hợp lệ. Không bỏ qua bước này khi thêm route mới liên quan đến thêm nguồn tin.

## Chặn SSRF khi thêm nguồn

`fetch_feed_url` kiểm tra host (`_is_public_hostname`) rồi mở URL qua `_SAFE_FEED_OPENER`: mỗi bước chuyển hướng 3xx được kiểm tra lại (`_SafeRedirectHandler`, tối đa 5 bước), vì `urlopen` mặc định đi theo chuyển hướng tới bất kỳ địa chỉ nào — URL công khai trả 302 → 127.0.0.1 / 169.254.169.254 từng lách được kiểm tra. Đọc tối đa 5 MB (`MAX_FEED_BYTES`).
