"""Thêm bài X của lãnh đạo, kỹ sư AI vào ai_x_posts.json (khối "Lãnh đạo AI nói gì trên X").

    python3 scripts/add_ai_posts.py https://x.com/sama/status/123... https://x.com/...

Chỉ nhận bài của tài khoản trong AI_X_ACCOUNTS (server.py) và đọc thử từng bài qua oEmbed của X:
bài không tồn tại, không có chữ hoặc sai tác giả thì bỏ qua. File chỉ lưu đường dẫn, không lưu
nội dung. Script không commit/push. Chỉ đổi file dữ liệu nên KHÔNG cần Manual Deploy Render.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server  # noqa: E402

PATH = os.path.join(ROOT, server.AI_X_POSTS_PATH)
KEEP = 60  # số bài giữ lại, mới nhất trước


def main(urls):
    try:
        with open(PATH, encoding="utf-8") as f:
            have = [i["url"] for i in json.load(f)["items"]]
    except FileNotFoundError:
        have = []
    posts = {server.parse_x_url(u)[1]: u for u in have if server.parse_x_url(u)}
    added = 0
    for url in urls:
        ref = server.parse_x_url(url)
        if not ref:
            print(f"BỎ QUA (không phải bài của tài khoản được theo dõi): {url}")
        elif ref[1] in posts:
            print(f"ĐÃ CÓ: {url}")
        else:
            try:
                post = server.fetch_x_post(*ref)
            except Exception as e:
                print(f"BỎ QUA (không đọc được: {e}): {url}")
                continue
            if not post:
                print(f"BỎ QUA (bài không tồn tại, không có chữ hoặc sai tác giả): {url}")
                continue
            posts[ref[1]] = post["url"]
            added += 1
            print(f"THÊM: {post['date'][:10]} @{post['handle']}: {post['text'][:100]!r}")
    if added:
        newest = sorted(posts, key=int, reverse=True)[:KEEP]
        with open(PATH, "w", encoding="utf-8") as f:
            json.dump({"items": [{"url": posts[i]} for i in newest]}, f, ensure_ascii=False, indent=2)
            f.write("\n")
    print(f"Đã thêm {added} bài.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
