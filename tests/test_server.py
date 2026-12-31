"""Kiểm thử phần dễ sai của server.py: giá, tin tức, ngày nghỉ, đọc GitHub.
Chạy: python3 -m unittest discover -s tests   (không cần mạng)."""
import http.client
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


def vn(*args):
    return datetime(*args, tzinfo=server.VN_TZ)


def rss(*items):
    body = "".join(f"<item><title>{t}</title><link>https://x.vn/{i}</link><pubDate>{d}</pubDate></item>"
                   for i, (t, d) in enumerate(items))
    return f"<rss><channel><title>x</title>{body}</channel></rss>".encode()


class QuotesTest(unittest.TestCase):
    def quote(self, **over):
        item = {"sym": "FPT", "lastPrice": 47.5, "r": 45.5, "c": 48.65, "f": 42.35,
                "highPrice": 47.8, "lowPrice": 45.5, "lot": 1000, **over}
        with mock.patch.object(server, "fetch_url", return_value=json.dumps([item])):
            return server._fetch_quotes_vps(["FPT"])[0]

    def test_gia_tang(self):
        q = self.quote()
        self.assertEqual((q["last"], q["change"], q["changePct"], q["status"]), (47500, 2000, 4.4, "up"))

    def test_chua_khop_lenh_khong_phai_giam_100_phan_tram(self):
        q = self.quote(lastPrice=0)
        self.assertEqual((q["last"], q["change"], q["changePct"], q["status"]), (0, 0, 0, "ref"))

    def test_tran_san(self):
        self.assertEqual(self.quote(lastPrice=48.65)["status"], "ceil")
        self.assertEqual(self.quote(lastPrice=42.35)["status"], "floor")

    def test_hnx_index_ngung_tu_28_12(self):
        names = lambda day: [c["name"] for c in server._active_index_configs(day)]
        self.assertIn("HNX-INDEX", names("2026-12-27"))
        self.assertNotIn("HNX-INDEX", names("2026-12-28"))


class PubDateTest(unittest.TestCase):
    def same_time(self, raw, expected):
        self.assertEqual(server._pub_ts(server._normalize_pub_date(raw)), expected.timestamp())

    def test_cac_kieu_gio_dang(self):
        self.same_time("Fri, 25 Dec 2026 13:30:00 +07", vn(2026, 12, 25, 13, 30))        # Genk
        self.same_time("12/25/2026 7:14:00\u202fAM", vn(2026, 12, 25, 7, 14))             # Tuổi Trẻ
        self.same_time("12/25/2026 1:05:00 PM", vn(2026, 12, 25, 13, 5))
        self.same_time("Fri, 25 Dec 2026 12:52:33 +0700", vn(2026, 12, 25, 12, 52, 33))
        self.same_time("Fri, 25 Dec 2026 04:27:00 GMT", vn(2026, 12, 25, 11, 27))
        self.same_time("Wed, 23 Dec 26 11:45:00 +0700", vn(2026, 12, 23, 11, 45))         # Thanh Niên

    def test_khong_doc_duoc_thi_bo_trong(self):
        for raw in ("", None, "hôm nay", "<b>x</b>"):
            self.assertEqual(server._normalize_pub_date(raw), "")


class NewsTest(unittest.TestCase):
    def setUp(self):
        server._news_cache.clear()
        server._news_fetch_locks.clear()
        self.src = [{"name": "Báo A", "url": "https://a.vn/rss"}]

    def item(self, source, title):
        return {"source": source, "title": title, "link": "", "pubDate": "", "summary": ""}

    def test_mot_bao_dang_hai_bai_van_la_mot_nguon(self):
        title = "VN-Index giảm sâu cuối phiên"
        same = server.cluster_news_items([self.item("A", title), self.item("A", title + " chiều")])
        self.assertEqual([(m["sourceCount"], len(m["sources"])) for m in same], [(1, 2)])
        two = server.cluster_news_items([self.item("A", title), self.item("B", title)])
        self.assertEqual(two[0]["sourceCount"], 2)

    def test_nguon_rong_duoc_bao_loi(self):
        with mock.patch.object(server, "fetch_feed_url", return_value=rss()):
            items, err = server._fetch_source_items(self.src[0])
        self.assertEqual((items, err["source"]), ([], "Báo A"))

    def test_het_han_tra_ban_cu_va_tai_nen(self):
        titles = iter(["tin cũ", "tin mới"])
        fetch = lambda src, user_source=False: ([self.item("A", next(titles))], None)
        with mock.patch.object(server, "_fetch_source_items", side_effect=fetch):
            first = lambda: server.get_news(self.src)["items"][0]["title"]
            self.assertEqual(first(), "tin cũ")
            next(iter(server._news_cache.values()))["expires"] = 0
            self.assertEqual(first(), "tin cũ")
            deadline = time.time() + 2
            while first() != "tin mới" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(first(), "tin mới")

    def test_tai_hong_giu_tin_cu(self):
        results = [([self.item("A", "tin cũ")], None), ([], {"source": "A", "error": "hỏng"})]
        with mock.patch.object(server, "_fetch_source_items", side_effect=results):
            server.get_news(self.src)
            key = next(iter(server._news_cache))
            data = server._fetch_news(key, self.src, False)
        self.assertEqual(data["items"][0]["title"], "tin cũ")


class AiNewsTest(unittest.TestCase):
    DEFAULTS = [{"name": "Báo CK", "url": "https://ck.vn/rss"}, {"name": "Báo AI", "url": "https://ai.vn/rss", "category": "ai"}]

    def fetch(self, raw, **src):
        with mock.patch.object(server, "fetch_feed_url", return_value=raw):
            return server._fetch_source_items({"name": "A", "url": "https://a.vn/rss", **src})

    def test_loc_bai_ai(self):
        raw = rss(("Ai sẽ vô địch?", ""), ("Giá xăng tăng", ""), ("Việt Nam đầu tư AI", ""), ("ChatGPT có bản mới", ""))
        self.assertEqual([i["title"] for i in self.fetch(raw, aiFilter=True)[0]], ["Việt Nam đầu tư AI", "ChatGPT có bản mới"])
        self.assertEqual(len(self.fetch(raw)[0]), 4)

    def test_khong_co_bai_ai_khong_phai_nguon_loi(self):
        self.assertEqual(self.fetch(rss(("Giá xăng tăng", "")), aiFilter=True), ([], None))

    def test_doc_duoc_atom(self):
        raw = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Tin A</title><link rel="self" href="https://x/s"/>'
               '<link rel="alternate" href="https://x/a"/><published>2026-12-28T10:00:00-05:00</published>'
               '<summary>Mô tả</summary></entry></feed>').encode()
        item = self.fetch(raw)[0][0]
        self.assertEqual((item["title"], item["link"], item["summary"]), ("Tin A", "https://x/a", "Mô tả"))
        self.assertEqual(server._pub_ts(item["pubDate"]), datetime.fromisoformat("2026-12-28T15:00:00+00:00").timestamp())

    def test_tin_tieng_anh_giu_nguyen_van_kem_ban_dich(self):
        raw = rss(("New chip", ""))
        with mock.patch.object(server, "translate_many", side_effect=lambda ts: [t and "VI " + t for t in ts]):
            merged = server.cluster_news_items(self.fetch(raw, lang="en")[0])[0]
        self.assertEqual((merged["title"], merged["original"]), ("VI New chip", {"title": "New chip", "summary": ""}))
        with mock.patch.object(server, "translate_many", side_effect=lambda ts: [t or None for t in ts]):  # dịch lỗi 1 phần
            merged = server.cluster_news_items(self.fetch(raw, lang="en")[0])[0]
        self.assertEqual((merged["title"], merged["original"], merged["untranslated"]), ("New chip", None, True))

    def test_tai_khoan_cu_muon_nguon_ai_mac_dinh(self):
        with mock.patch.object(server, "load_sources", return_value=(self.DEFAULTS, None)):
            names = lambda src: [s["name"] for s in server._with_default_ai(src)]
            self.assertEqual(names([{"name": "Riêng", "url": "u"}]), ["Riêng", "Báo AI"])
            self.assertEqual(names([{"name": "AI riêng", "url": "u", "category": "ai"}]), ["AI riêng"])


class TranslateTest(unittest.TestCase):
    def setUp(self):
        for name, value in (("_translate_cache", {}), ("_translate_blocked_until", 0), ("_translate_failing", False)):
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_gop_lo_giu_thu_tu_va_nho_ket_qua(self):
        with mock.patch.object(server, "_google_translate", side_effect=lambda ts: ["VI " + t for t in ts]) as call:
            texts = [f"t{i}" for i in range(server.TRANSLATE_BATCH)] + ["", "t0", "cuối"]
            for _ in range(2):
                self.assertEqual(server.translate_many(texts), [t and "VI " + t for t in texts])
            self.assertEqual(call.call_count, 2)

    def test_bi_chan_thi_nghi_roi_moi_goi_lai(self):
        with mock.patch.object(server, "_google_translate", side_effect=OSError("429")) as call, mock.patch("builtins.print"):
            self.assertEqual(server.translate_many(["a", ""]), [None, ""])
            self.assertEqual(server.translate_many(["b"]), [None])
            self.assertEqual(call.call_count, 1)
            server._translate_blocked_until = 0
            call.side_effect = lambda ts: ["VI"] * len(ts)
            self.assertEqual(server.translate_many(["a"]), ["VI"])


class AiPostsTest(unittest.TestCase):
    ID = "2131470545187221862"

    def embed(self, author, body):
        return json.dumps({"author_url": f"https://x.com/{author}", "author_name": "Tên",
                           "html": f"<blockquote><p lang='en'>{body}</p>&mdash; Tên</blockquote>"}).encode()

    def test_chi_nhan_bai_cua_tai_khoan_theo_doi(self):
        self.assertEqual(server.parse_x_url(f"https://x.com/sama/status/{self.ID}?s=20"), ("sama", self.ID))
        for bad in (f"https://x.com/ke_la/status/{self.ID}", f"https://x.com.xau.vn/sama/status/{self.ID}", "javascript:1", None):
            self.assertIsNone(server.parse_x_url(bad))

    def test_giu_nguyen_van_va_ngay_dang(self):
        raw = self.embed("sama", 'A &amp; B<br>dòng 2 <a href="https://t.co/x1">https://t.co/x1</a>')
        with mock.patch.object(server, "fetch_url", return_value=raw):
            post = server.fetch_x_post("sama", self.ID)
        self.assertEqual((post["text"], post["date"][:10]), ("A & B\ndòng 2", "2026-12-11"))

    def test_ban_dich_tach_rieng_khoi_nguyen_van(self):
        refs = [{"url": f"https://x.com/sama/status/{self.ID}"}]
        for translate, vi in ((lambda ts: ["Xin chào"], "Xin chào"), (lambda ts: ts, ""), (lambda ts: [None], None)):
            server._ai_x_cache["expires"] = 0
            with mock.patch.object(server, "_load_report_list", return_value=refs), \
                    mock.patch.object(server, "x_post_time", return_value=datetime.now(timezone.utc)), \
                    mock.patch.object(server, "_x_post_cached", return_value={"text": "Hello"}), \
                    mock.patch.object(server, "translate_many", side_effect=translate):
                self.assertEqual(server.load_ai_posts(), [{"text": "Hello", "textVi": vi}])
            self.assertEqual(server._ai_x_cache["expires"] > time.time() + 61, vi is not None)

    def test_bo_bai_mao_danh_va_bai_chi_co_link(self):
        for raw in (self.embed("ke_la", "Mua coin"), self.embed("sama", "https://t.co/x1")):
            with mock.patch.object(server, "fetch_url", return_value=raw):
                self.assertIsNone(server.fetch_x_post("sama", self.ID))

    def test_nguon_mac_dinh_hop_le(self):
        with open(os.path.join(server.BASE_DIR, "sources.json"), encoding="utf-8") as f:
            sources = json.load(f)
        names = [s["name"].lower() for s in sources]
        self.assertEqual(len(names), len(set(names)))
        for category in server.NEWS_CATEGORIES:
            count = sum(server._source_category(s) == category for s in sources)
            self.assertTrue(0 < count <= server.MAX_SOURCES, category)


class HolidayTest(unittest.TestCase):
    def test_trang_thai_phien(self):
        for when, label in ((vn(2027, 1, 1, 10), "Nghỉ lễ"), (vn(2027, 1, 2, 10), "Nghỉ cuối tuần"),
                            (vn(2027, 1, 4, 8), "Chưa mở cửa"), (vn(2027, 1, 4, 10), "Trong phiên"),
                            (vn(2027, 1, 4, 15), "Đã đóng cửa")):
            self.assertEqual(server._trading_status(when)[1], label)

    def test_ngay_nghi_la_ngay_thuong(self):
        for day in server.MARKET_HOLIDAYS:
            self.assertLess(datetime.strptime(day, "%Y-%m-%d").weekday(), 5, day)

    def test_so_lieu_trung_phien_truoc_khong_phai_phien_moi(self):
        def report(date, value):
            return {"date": date, "session": "afternoon",
                    "market": {"indices": [{"name": "VN-INDEX", "value": value, "tradingValue": 12690.88}]}}
        prev = [report("2026-11-23", 1697.14)]
        with self.assertRaises(server.NoNewSession):
            server._ensure_new_session(report("2026-11-24", 1697.14), prev)
        server._ensure_new_session(report("2026-11-24", 1690.0), prev)
        server._ensure_new_session(report("2026-11-23", 1697.14), prev)  # tạo lại báo cáo cùng ngày


class ChangePasswordTest(unittest.TestCase):
    def setUp(self):
        salt, pwd = server.hash_password("mat-khau-cu")
        self.users = [{"id": "u1", "provider": "local", "salt": salt, "password_hash": pwd, "watchlist": ["FPT"]},
                      {"id": "g1", "provider": "google", "salt": None, "password_hash": None}]

        def fake_update(path, default, mutate, message, **kw):
            self.users = mutate({"users": self.users})["users"]
        patcher = mock.patch.object(server, "update_github_file", side_effect=fake_update)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fails(self, code, *args, sv=0):
        before = [dict(u) for u in self.users]
        with self.assertRaises(ValueError) as cm:
            server.change_password(*args, expected_sv=sv)
        self.assertEqual(str(cm.exception), code)
        self.assertEqual(self.users, before)

    def test_doi_thanh_cong_va_thu_hoi_phien_cu(self):
        u = server.change_password("u1", "mat-khau-cu", "mat-khau-moi", expected_sv=0)
        self.assertTrue(server.verify_password("mat-khau-moi", u["salt"], u["password_hash"]))
        self.assertFalse(server.verify_password("mat-khau-cu", u["salt"], u["password_hash"]))
        self.assertEqual((u["session_version"], u["watchlist"]), (1, ["FPT"]))

    def test_tu_choi(self):
        self.fails("WRONG_PASSWORD", "u1", "sai", "mat-khau-moi")
        self.fails("WRONG_PASSWORD", "u1", None, "mat-khau-moi")
        self.fails("WEAK_PASSWORD", "u1", "mat-khau-cu", "ngan")
        self.fails("NO_PASSWORD", "g1", "x", "mat-khau-moi")
        self.fails("SESSION_REVOKED", "u1", "mat-khau-cu", "mat-khau-moi", sv=5)


class GithubReadTest(unittest.TestCase):
    def call(self, method, *results):
        with mock.patch.object(server.urllib.request, "urlopen", side_effect=results) as m, \
                mock.patch.object(server, "GITHUB_APP_CONFIGURED", False), mock.patch.object(server.time, "sleep"):
            try:
                return server._github_request(method, "https://api.github.com/x"), m.call_count
            except Exception as e:
                return type(e), m.call_count

    def test_thu_lai_khi_dut_giua_chung(self):
        ok = io.BytesIO(b'{"a": 1}')
        self.assertEqual(self.call("GET", http.client.IncompleteRead(b""), ok), ({"a": 1}, 2))

    def test_khong_thu_lai_lenh_ghi_va_loi_4xx(self):
        cut = http.client.IncompleteRead(b"")
        self.assertEqual(self.call("PUT", cut, cut), (http.client.IncompleteRead, 1))
        missing = urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO())
        self.assertEqual(self.call("GET", missing, missing), (urllib.error.HTTPError, 1))


if __name__ == "__main__":
    unittest.main()
