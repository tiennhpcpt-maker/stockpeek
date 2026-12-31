"""
stockPeek - server nội bộ lấy giá cổ phiếu (VPS data feed) và tin tức (RSS)
Chạy: python3 server.py
Mở trình duyệt: http://127.0.0.1:8787
"""
import base64
import difflib
import functools
import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
import xml.etree.ElementTree as ET
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode, quote

import jwt  # thư viện ngoài duy nhất — cần để ký JWT RS256 cho xác thực GitHub App

PORT = int(os.environ.get("PORT", 8787))
HOST = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

DEFAULT_TICKERS = ["VIC", "VNM", "FPT", "VCB", "HPG"]

DEFAULT_SOURCES = [
    {"name": "24hMoney", "url": "https://24hmoney.vn/rss/chung-khoan.rss"},
    {"name": "VnEconomy", "url": "https://vneconomy.vn/thi-truong-chung-khoan.rss"},
    {"name": "VnExpress Số hóa", "url": "https://vnexpress.net/rss/khoa-hoc-cong-nghe.rss", "category": "tech"},
]

MAX_SOURCES = 15
NEWS_CATEGORIES = ("stock", "tech", "ai")
REQUEST_HEADER_DEADLINE = 15   # giây: hạn tổng đọc dòng lệnh + header
REQUEST_BODY_DEADLINE = 15     # giây: hạn tổng đọc body JSON (≤ 64 KB)
MAX_CONCURRENT_CONNECTIONS = 100  # kết nối xử lý đồng thời tối đa
QUOTES_RATE_LIMIT = 60  # lần /api/quotes mỗi phút mỗi IP
MAX_QUOTE_TICKERS = 60  # 1 lần /api/quotes: đủ cho danh mục (50) + chỉ số
MAX_WATCHLIST = 50          # mã trong danh mục theo dõi của 1 tài khoản
MAX_JSON_BODY = 64 * 1024   # byte; body JSON lớn hơn bị từ chối
MAX_SOURCE_NAME_LEN = 80     # ký tự; tên nguồn tin (khớp giới hạn tên ở /api/auth/register)
MAX_SOURCE_URL_LEN = 2048    # ký tự; URL nguồn RSS
PASSWORD_CHANGE_LIMIT = 5         # lần thử đổi mật khẩu mỗi tài khoản trong 1 cửa sổ
PASSWORD_CHANGE_WINDOW = 15 * 60  # giây
ACCOUNT_WRITE_RATE_LIMIT = 60     # lần ghi users.json mỗi tài khoản trong 1 cửa sổ
ACCOUNT_WRITE_RATE_WINDOW = 60 * 60  # giây
INGEST_FAIL_LIMIT = 20       # lần sai mã /api/ingest/analysis mỗi IP trong 1 cửa sổ
INGEST_FAIL_WINDOW = 60 * 60  # giây
NEWS_CACHE_TTL = 60  # 1 phút - để Tin nóng/Tin trực tiếp cập nhật gần thời gian thực
_news_cache = {}  # key: (category, tuple(sorted urls)) -> {"data", "ts", "expires"}
_news_fetch_locks = {}  # key -> Lock (single-flight theo key, tách khỏi cache)
NEWS_STALE_TTL = 15 * 60  # giây: quá NEWS_CACHE_TTL nhưng chưa tới mốc này thì trả ngay bản cũ, tải bản mới ở nền
NEWS_WARM_INTERVAL = 5 * 60  # giây: làm nóng tin nguồn mặc định (phải nhỏ hơn NEWS_STALE_TTL)
NEWS_ERROR_CACHE_TTL = 15  # giây: kết quả toàn lỗi chỉ cache ngắn
_news_cache_meta_lock = threading.Lock()

# Danh sách nguồn tin được lưu chung trong file sources.json của chính repo GitHub
# (qua GitHub Contents API), để mọi thiết bị (điện thoại, máy tính...) đều thấy
# cùng một danh sách, và không bị mất khi server khởi động lại (đĩa của Render
# free bị xoá mỗi lần restart, nhưng dữ liệu trong git thì không).
# Xác thực bằng GitHub App (thay vì personal access token tĩnh) để không còn
# phải tự tay đổi token khi hết hạn: server tự ký JWT bằng private key của App,
# đổi lấy installation access token ngắn hạn (~1h, tự làm mới), xem _get_installation_token().
GITHUB_APP_ID = os.environ.get("GITHUB_APP_ID", "")
GITHUB_APP_PRIVATE_KEY = os.environ.get("GITHUB_APP_PRIVATE_KEY", "")
GITHUB_APP_INSTALLATION_ID = os.environ.get("GITHUB_APP_INSTALLATION_ID", "")
GITHUB_APP_CONFIGURED = bool(GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY and GITHUB_APP_INSTALLATION_ID)
GITHUB_REPO = os.environ.get("GITHUB_REPO", "tiennhpcpt-maker/stockpeek")
# Repo RIÊNG TƯ khác với repo code công khai ở trên — chỉ dùng để lưu tài khoản
# người dùng (email, mật khẩu đã băm, danh mục/nguồn riêng). Tuyệt đối không
# được lưu các thông tin này trong GITHUB_REPO vì repo đó là Public.
GITHUB_USERS_REPO = os.environ.get("GITHUB_USERS_REPO", "tiennhpcpt-maker/stockpeek-users")
SOURCES_PATH = "sources.json"
USERS_PATH = "users.json"
GITHUB_FILE_CACHE_TTL = 20  # giây

_github_file_cache = {}  # (repo, path) -> {"data":..., "sha":..., "ts": float}

_installation_token_lock = threading.Lock()
_installation_token_cache = {"token": None, "expires_at": 0.0}


def _make_app_jwt():
    now = int(time.time())
    payload = {
        "iat": now - 60,  # trừ hao lệch giờ đồng hồ, GitHub sẽ từ chối JWT có iat ở tương lai
        "exp": now + 540,  # tối đa GitHub cho phép là 10 phút
        "iss": GITHUB_APP_ID,
    }
    return jwt.encode(payload, GITHUB_APP_PRIVATE_KEY, algorithm="RS256")


def _get_installation_token():
    """Đổi JWT của GitHub App lấy installation access token (sống ~1h).
    Cache lại và chỉ đổi mới khi gần hết hạn, tránh gọi API GitHub App mỗi request."""
    with _installation_token_lock:
        if _installation_token_cache["token"] and time.time() < _installation_token_cache["expires_at"] - 60:
            return _installation_token_cache["token"]
        url = f"https://api.github.com/app/installations/{GITHUB_APP_INSTALLATION_ID}/access_tokens"
        req = urllib.request.Request(
            url,
            data=b"",
            headers={
                "User-Agent": "stockPeek",
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {_make_app_jwt()}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp_data = json.loads(resp.read())
        token = resp_data["token"]
        expires_at = datetime.strptime(resp_data["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        ).timestamp()
        _installation_token_cache["token"] = token
        _installation_token_cache["expires_at"] = expires_at
        return token


def _github_request(method, url, body=None, raw=False):
    # raw=True: lấy nội dung file thô (Accept: vnd.github.raw) — dùng cho file > 1 MB,
    # vì Contents API dạng JSON trả "content" rỗng với file lớn hơn 1 MB.
    headers = {"User-Agent": "stockPeek",
               "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json"}
    if GITHUB_APP_CONFIGURED:
        headers["Authorization"] = f"Bearer {_get_installation_token()}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # Đường truyền tới GitHub thỉnh thoảng đứt giữa chừng (IncompleteRead với file ~800 KB, 25/12/2026).
    # Chỉ thử lại lệnh ĐỌC: lệnh ghi có thể đã thành công dù mất phản hồi.
    attempts = 2 if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20 if raw else 10) as resp:
                payload = resp.read()
            break
        except (http.client.HTTPException, OSError) as e:
            permanent = isinstance(e, urllib.error.HTTPError) and e.code < 500
            if permanent or attempt == attempts:
                raise
            time.sleep(0.5)
    return payload.decode("utf-8") if raw else json.loads(payload)


def load_github_file(path, default, force=False, repo=None):
    repo = repo or GITHUB_REPO
    cache_key = (repo, path)
    now = time.time()
    if not force:
        cached = _github_file_cache.get(cache_key)
        if cached and now - cached["ts"] < GITHUB_FILE_CACHE_TTL:
            return cached["data"], cached["sha"]

    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    try:
        resp = _github_request("GET", url)
        if resp.get("content"):
            content = base64.b64decode(resp["content"]).decode("utf-8")
        else:
            # File > 1 MB: Contents API không kèm nội dung (encoding "none") → tải bản thô.
            content = _github_request("GET", url, raw=True)
        data = json.loads(content)
        sha = resp["sha"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            data = default
            sha = None
        else:
            raise

    _github_file_cache[cache_key] = {"data": data, "sha": sha, "ts": now}
    return data, sha


def _put_github_file(path, data, sha, message, repo=None):
    repo = repo or GITHUB_REPO
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    content_b64 = base64.b64encode(
        json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("ascii")
    body = {"message": message, "content": content_b64}
    if sha:
        body["sha"] = sha
    resp = _github_request("PUT", url, body)
    _github_file_cache[(repo, path)] = {"data": data, "sha": resp["content"]["sha"], "ts": time.time()}


def update_github_file(path, default, mutate_fn, message, max_retries=3, repo=None):
    """Đọc file mới nhất, áp dụng mutate_fn(data) -> data_moi, rồi ghi lên GitHub.
    Nếu có ai khác ghi đè đồng thời (409 conflict), tự động đọc lại bản mới nhất
    và thử lại, tránh mất dữ liệu người dùng vừa thêm."""
    if not GITHUB_APP_CONFIGURED:
        raise RuntimeError("Server chưa cấu hình GitHub App (GITHUB_APP_ID/PRIVATE_KEY/INSTALLATION_ID) nên không thể lưu dữ liệu")
    repo = repo or GITHUB_REPO
    last_err = None
    for attempt in range(max_retries):
        data, sha = load_github_file(path, default, force=True, repo=repo)
        new_data = mutate_fn(data)
        try:
            _put_github_file(path, new_data, sha, message, repo=repo)
            return new_data
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 409:
                continue
            raise
    raise RuntimeError(f"Không thể lưu do xung đột ghi liên tục: {last_err}")


def load_sources(force=False):
    data, sha = load_github_file(SOURCES_PATH, [dict(s) for s in DEFAULT_SOURCES], force=force)
    if not isinstance(data, list):
        data = [dict(s) for s in DEFAULT_SOURCES]
    return data, sha


def _source_category(src):
    return src.get("category") or "stock"


def _with_default_ai(sources):
    """Danh sách riêng của tài khoản là bản chụp lúc tạo, nên tài khoản cũ không có nguồn
    "ai" nào. Chưa có thì mượn nguồn AI mặc định để tab AI không trống."""
    sources = list(sources or [])
    if any(_source_category(s) == "ai" for s in sources):
        return sources
    names = {s.get("name", "").lower() for s in sources}
    defaults, _ = load_sources()
    return sources + [dict(s) for s in defaults
                      if _source_category(s) == "ai" and s.get("name", "").lower() not in names]


def add_source_entry(name, url, lang="vi", category="stock"):
    if len(name) > MAX_SOURCE_NAME_LEN or len(url) > MAX_SOURCE_URL_LEN:
        raise ValueError("TOO_LONG")
    def mutate(sources):
        if not isinstance(sources, list):
            sources = [dict(s) for s in DEFAULT_SOURCES]
        if any(s.get("name", "").lower() == name.lower() for s in sources):
            raise ValueError("DUP")
        same_category = [s for s in sources if _source_category(s) == category]
        if len(same_category) >= MAX_SOURCES:
            raise ValueError("MAX")
        entry = {"name": name, "url": url}
        if lang != "vi":
            entry["lang"] = lang
        if category != "stock":
            entry["category"] = category
        return sources + [entry]

    return update_github_file(SOURCES_PATH, [dict(s) for s in DEFAULT_SOURCES], mutate, "Cập nhật nguồn tin (stockPeek)")


def remove_source_entry(name):
    def mutate(sources):
        if not isinstance(sources, list):
            sources = [dict(s) for s in DEFAULT_SOURCES]
        return [s for s in sources if s.get("name") != name]

    return update_github_file(SOURCES_PATH, [dict(s) for s in DEFAULT_SOURCES], mutate, "Cập nhật nguồn tin (stockPeek)")


# ===================== Đăng nhập / tài khoản =====================
# Mật khẩu KHÔNG bao giờ lưu dạng thường — chỉ lưu salt + hash (PBKDF2-SHA256).
# Toàn bộ dữ liệu tài khoản (email, hash mật khẩu, danh mục/nguồn riêng) nằm
# trong GITHUB_USERS_REPO (repo riêng tư), tách biệt hoàn toàn với repo code
# công khai.
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
SESSION_MAX_AGE = 30 * 86400  # 30 ngày

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")

# Các email trong biến môi trường ADMIN_EMAILS luôn được coi là admin, bất kể
# field "role" trong users.json ghi gì — đây là "admin gốc" không thể bị xoá
# quyền qua UI, tránh trường hợp tự khoá mình khỏi trang quản trị.
ADMIN_EMAILS = {
    e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()
}

PBKDF2_ITERATIONS = 200_000

# Chặn brute-force mật khẩu: tối đa LOGIN_RATE_LIMIT lần thử đăng nhập trong
# LOGIN_RATE_WINDOW giây, tính theo IP client (không phân biệt email nhập vào,
# để chặn cả kiểu dò nhiều email từ cùng 1 nguồn).
LOGIN_RATE_LIMIT = 10
LOGIN_RATE_WINDOW = 5 * 60
_login_attempts = {}  # ip -> [timestamps]
_login_attempts_lock = threading.Lock()


_ip_source_logged = set()

# Dải IP công bố của Cloudflare (https://www.cloudflare.com/ips/).
_CLOUDFLARE_NETS = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
)]


def _valid_ip(v):
    try:
        ipaddress.ip_address(v)
        return True
    except ValueError:
        return False


def _is_cloudflare_ip(v):
    try:
        ip = ipaddress.ip_address(v)
    except ValueError:
        return False
    return any(ip in n for n in _CLOUDFLARE_NETS)


def _log_ip_source_once(source, xff_kinds):
    """Ghi 1 lần mỗi kiểu nguồn IP (chỉ tên header + LOẠI từng phần tử XFF, không ghi IP)."""
    key = (source, xff_kinds)
    if key not in _ip_source_logged:
        _ip_source_logged.add(key)
        print(f"[auth] IP cho giới hạn đăng nhập lấy từ {source} (loại phần tử X-Forwarded-For: [{xff_kinds}])", flush=True)


def _ip_kind(v):
    try:
        ip = ipaddress.ip_address(v)
    except ValueError:
        return "invalid"
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return "private"
    return "cloudflare" if any(ip in n for n in _CLOUDFLARE_NETS) else "public"


def _account_write_allowed(user):
    """Giới hạn số lần ghi users.json của 1 tài khoản: mỗi lần ghi là 1 commit GitHub qua token
    chung, không giới hạn thì 1 tài khoản đốt hết quota GitHub và làm hỏng đăng nhập của mọi người."""
    return _check_rate_limit("account_write", user["id"], ACCOUNT_WRITE_RATE_LIMIT, ACCOUNT_WRITE_RATE_WINDOW)


def _rate_limit_exceeded(bucket, ip, limit, window):
    """Chỉ xem (không ghi thêm lần gọi): True nếu (bucket, ip) đã đạt giới hạn trong cửa sổ."""
    now = time.time()
    with _login_attempts_lock:
        return len([t for t in _login_attempts.get((bucket, ip), []) if now - t < window]) >= limit


def _check_rate_limit(bucket, ip, limit, window):
    """Đếm số lần gọi theo (bucket, ip) trong `window` giây; True = còn trong giới hạn."""
    now = time.time()
    key = (bucket, ip)
    with _login_attempts_lock:
        attempts = [t for t in _login_attempts.get(key, []) if now - t < window]
        attempts.append(now)
        _login_attempts[key] = attempts
        if len(_login_attempts) > 5000:
            # Dọn mục đã hết hạn trước; chỉ khi vẫn quá tải mới bỏ mục cũ nhất. Khoá theo
            # email (login_fail) nằm ở dict riêng nên không bị đẩy ra bởi khoá kẻ tấn công tự tạo.
            for k in [k for k, v in _login_attempts.items() if now - v[-1] > 3600]:
                del _login_attempts[k]
            if len(_login_attempts) > 5000:
                oldest = min(_login_attempts, key=lambda k: _login_attempts[k][-1])
                del _login_attempts[oldest]
        return len(attempts) <= limit


def _check_login_rate_limit(ip):
    return _check_rate_limit("login", ip, LOGIN_RATE_LIMIT, LOGIN_RATE_WINDOW)


# Khoá tạm theo lần SAI, 2 tầng (tự hết sau cửa sổ):
# - Theo (email, IP): 8 lần sai từ 1 IP khoá email đó với RIÊNG IP đó. Trước 12/2026 khoá
#   chỉ theo email, nên ai biết email cũng khoá được chủ tài khoản bằng 8 request/15 phút.
# - Theo email (mọi IP): trần cao hơn, chặn dò mật khẩu bằng botnet đổi IP liên tục. Muốn
#   khoá chủ tài khoản ở tầng này kẻ tấn công cần nhiều IP khác nhau.
LOGIN_EMAIL_FAIL_LIMIT = 8          # lần sai / (email, IP) / cửa sổ
LOGIN_EMAIL_GLOBAL_FAIL_LIMIT = 100  # lần sai / email (mọi IP) / cửa sổ
LOGIN_EMAIL_FAIL_WINDOW = 15 * 60


_login_failures = {}  # email hoặc (email, ip) -> [timestamps]; dict RIÊNG, không chung với giới hạn theo IP
_login_failures_lock = threading.Lock()
LOGIN_FAILURES_MAX_KEYS = 20000


def _login_email_locked(email, ip):
    """True nếu email đã sai quá giới hạn từ IP này, hoặc quá trần chung (không ghi thêm lần thử)."""
    now = time.time()
    with _login_failures_lock:
        per_ip = [t for t in _login_failures.get((email, ip), []) if now - t < LOGIN_EMAIL_FAIL_WINDOW]
        total = [t for t in _login_failures.get(email, []) if now - t < LOGIN_EMAIL_FAIL_WINDOW]
        return len(per_ip) >= LOGIN_EMAIL_FAIL_LIMIT or len(total) >= LOGIN_EMAIL_GLOBAL_FAIL_LIMIT


def _record_login_failure(email, ip):
    now = time.time()
    with _login_failures_lock:
        for key in (email, (email, ip)):
            fails = [t for t in _login_failures.get(key, []) if now - t < LOGIN_EMAIL_FAIL_WINDOW]
            fails.append(now)
            _login_failures[key] = fails
        if len(_login_failures) > LOGIN_FAILURES_MAX_KEYS:
            # Chỉ dọn email đã hết cửa sổ; email còn đang bị khoá không bao giờ bị đẩy ra.
            for k in [k for k, v in _login_failures.items() if now - v[-1] >= LOGIN_EMAIL_FAIL_WINDOW]:
                del _login_failures[k]


MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 256


# Mỗi tài khoản mới = 1 commit vào repo private users.json, nên chặn tạo hàng loạt.
REGISTER_RATE_LIMIT = 5
REGISTER_RATE_WINDOW = 60 * 60


def _check_register_rate_limit(ip):
    return _check_rate_limit("register", ip, REGISTER_RATE_LIMIT, REGISTER_RATE_WINDOW)


def hash_password(password, salt_hex=None):
    salt_hex = salt_hex or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ITERATIONS
    )
    return salt_hex, digest.hex()


def verify_password(password, salt_hex, expected_hash_hex):
    _, computed = hash_password(password, salt_hex)
    return hmac.compare_digest(computed, expected_hash_hex)


def _b64url_encode(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("=")


def _b64url_decode(s):
    padded = s + "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def create_session_token(user):
    """Cookie phiên ký HMAC, không lưu phía server. Trường "sv" = session_version của
    tài khoản lúc tạo: đăng xuất (hoặc gắn Google vào tài khoản đăng ký thường) tăng
    session_version, nên mọi phiên cũ trên mọi thiết bị hết hiệu lực ngay, không phải
    chờ 30 ngày. Phiên tạo trước 26/11/2026 không có "sv" -> coi là 0."""
    if not SESSION_SECRET:
        raise RuntimeError("Server chưa cấu hình SESSION_SECRET")
    payload = json.dumps({
        "uid": user["id"], "sv": int(user.get("session_version") or 0),
        "exp": int(time.time()) + SESSION_MAX_AGE,
    })
    payload_b64 = _b64url_encode(payload.encode("utf-8"))
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def verify_session_token(token):
    if not token or "." not in token or not SESSION_SECRET:
        return None
    payload_b64, _, sig = token.rpartition(".")
    expected = hmac.new(SESSION_SECRET.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64url_decode(payload_b64))
    except Exception:
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload


def _is_admin(user):
    if not user:
        return False
    # Đăng ký thường không xác minh email: ai cũng tạo được tài khoản mang email
    # admin nếu email đó chưa có tài khoản. Nên "admin gốc" theo email chỉ tính khi
    # tài khoản đã gắn Google (Google đã xác minh email_verified lúc đăng nhập).
    # Dùng google_email (email đã xác minh ở lần đăng nhập Google GẦN NHẤT), không dùng
    # email lưu lần đầu: tài khoản Google đã bỏ địa chỉ admin thì không giữ quyền mãi.
    if user.get("google_id") and (user.get("google_email") or "").lower() in ADMIN_EMAILS:
        return True
    return user.get("role") == "admin"


def _public_user(user):
    """Trả về thông tin user an toàn để gửi cho client (không có mật khẩu)."""
    if not user:
        return None
    return {
        "id": user.get("id"),
        "email": user.get("email"),
        "name": user.get("name"),
        "provider": user.get("provider"),
        "role": "admin" if _is_admin(user) else "user",
    }


def _admin_user_view(user):
    """Thông tin đầy đủ hơn cho bảng quản trị (vẫn không có mật khẩu)."""
    return {
        "id": user.get("id"),
        "email": user.get("email"),
        "name": user.get("name"),
        "provider": user.get("provider"),
        "role": "admin" if _is_admin(user) else "user",
        "created_at": user.get("created_at"),
        "watchlist": user.get("watchlist") or [],
        "sources": user.get("sources") or [],
    }


def load_users():
    data, _ = load_github_file(USERS_PATH, {"users": []}, repo=GITHUB_USERS_REPO)
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        data = {"users": []}
    return data["users"]


def find_user_by_email(email):
    email = (email or "").lower()
    for u in load_users():
        if (u.get("email") or "").lower() == email:
            return u
    return None


def find_user_by_google_id(google_id):
    for u in load_users():
        if u.get("google_id") == google_id:
            return u
    return None


def find_user_by_id(user_id):
    for u in load_users():
        if u.get("id") == user_id:
            return u
    return None


def create_local_user(email, password, name):
    if find_user_by_email(email):
        raise ValueError("EMAIL_EXISTS")
    if not isinstance(password, str) or not (MIN_PASSWORD_LEN <= len(password) <= MAX_PASSWORD_LEN):
        raise ValueError("WEAK_PASSWORD")

    salt_hex, pwd_hash = hash_password(password)
    result = {}

    def mutate(data):
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            data = {"users": []}
        users = data["users"]
        if any((u.get("email") or "").lower() == email.lower() for u in users):
            raise ValueError("EMAIL_EXISTS")
        new_user = {
            "id": secrets.token_hex(12),
            "email": email,
            "name": name or email.split("@")[0],
            "password_hash": pwd_hash,
            "salt": salt_hex,
            "provider": "local",
            "google_id": None,
            "role": "user",
            "watchlist": list(DEFAULT_TICKERS),
            "sources": [dict(s) for s in DEFAULT_SOURCES],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        users.append(new_user)
        result["user"] = new_user
        return {"users": users}

    update_github_file(USERS_PATH, {"users": []}, mutate, "Tao tai khoan moi", repo=GITHUB_USERS_REPO)
    return result["user"]


def find_or_create_google_user(google_id, email, name):
    existing = find_user_by_google_id(google_id)
    if existing:
        if (existing.get("google_email") or "").lower() != (email or "").lower():
            # Ghi email Google mới nhất (chỉ khi đổi, mỗi lần ghi là 1 commit GitHub).
            existing = update_user_data(existing["id"], lambda u: {**u, "google_email": email})
        return existing
    existing_by_email = find_user_by_email(email)
    if existing_by_email:
        if existing_by_email.get("google_id") and existing_by_email.get("google_id") != google_id:
            # Bản ghi đã gắn với 1 tài khoản Google KHÁC (Google đổi email / email tái sử
            # dụng): không được ghi đè google_id, nếu không chủ cũ mất tài khoản.
            raise ValueError("Email này đã gắn với một tài khoản Google khác")
        # Tài khoản email này đã tồn tại (đăng ký thường) -> liên kết Google và BỎ mật
        # khẩu cũ: đăng ký thường không xác minh email, nên người tạo trước tài khoản
        # mang email của người khác sẽ giữ mật khẩu và vào được tài khoản sau khi chủ
        # thật đăng nhập Google (chiếm tài khoản đặt trước). Từ đó chỉ đăng nhập Google.
        # Tên, danh mục theo dõi và nguồn tin riêng cũng do người tạo tài khoản đặt
        # (chưa từng chứng minh sở hữu email) -> đưa về mặc định như tài khoản Google
        # mới, để kẻ đăng ký trước không cài sẵn nguồn RSS/tên giả vào tài khoản nạn nhân.
        return update_user_data(existing_by_email["id"], lambda u: {
            **u, "google_id": google_id, "google_email": email, "provider": "google", "salt": None, "password_hash": None,
            "name": name or (email.split("@")[0] if email else "Người dùng Google"),
            "watchlist": list(DEFAULT_TICKERS),
            "sources": [dict(s) for s in DEFAULT_SOURCES],
            # Thu hồi luôn các phiên đang mở bằng mật khẩu cũ.
            "session_version": int(u.get("session_version") or 0) + 1,
        })

    result = {}

    def mutate(data):
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            data = {"users": []}
        users = data["users"]
        if any(u.get("google_id") == google_id for u in users):
            result["user"] = next(u for u in users if u.get("google_id") == google_id)
            return data
        if email and any((u.get("email") or "").lower() == email.lower() for u in users):
            # Ai đó vừa đăng ký thường đúng email này (bản đọc trước đó còn cũ): không tạo
            # bản ghi trùng email, để lần đăng nhập Google kế tiếp đi nhánh liên kết ở trên.
            raise ValueError("Email vừa được đăng ký, vui lòng đăng nhập Google lại")
        new_user = {
            "id": secrets.token_hex(12),
            "email": email,
            "name": name or (email.split("@")[0] if email else "Người dùng Google"),
            "password_hash": None,
            "salt": None,
            "provider": "google",
            "google_id": google_id,
            "google_email": email,
            "role": "user",
            "watchlist": list(DEFAULT_TICKERS),
            "sources": [dict(s) for s in DEFAULT_SOURCES],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        users.append(new_user)
        result["user"] = new_user
        return {"users": users}

    update_github_file(USERS_PATH, {"users": []}, mutate, "Dang nhap Google - tao tai khoan", repo=GITHUB_USERS_REPO)
    return result["user"]


def update_user_data(user_id, mutate_user_fn, expected_sv=None):
    """mutate_user_fn(user_dict) -> user_dict_moi. Ghi lại vào users.json, tự
    thử lại nếu xung đột ghi đồng thời.
    expected_sv: session_version của phiên gửi request. Nếu bản ghi đã đổi phiên
    (đăng xuất, liên kết Google) trong lúc request đang chạy thì huỷ ghi, để thao tác
    của phiên cũ không lọt vào tài khoản vừa được reset."""
    result = {}

    def mutate(data):
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            data = {"users": []}
        users = data["users"]
        found = False
        new_users = []
        for u in users:
            if u.get("id") == user_id:
                if expected_sv is not None and int(u.get("session_version") or 0) != int(expected_sv):
                    raise ValueError("SESSION_REVOKED")
                u = mutate_user_fn(dict(u))
                found = True
            new_users.append(u)
        if not found:
            raise ValueError("USER_NOT_FOUND")
        result["user"] = next(u for u in new_users if u.get("id") == user_id)
        return {"users": new_users}

    update_github_file(USERS_PATH, {"users": []}, mutate, "Cap nhat du lieu nguoi dung", repo=GITHUB_USERS_REPO)
    return result["user"]


def change_password(user_id, current, new, expected_sv):
    """Đổi mật khẩu tài khoản đăng ký thường và thu hồi mọi phiên cũ (tăng session_version)."""
    if not isinstance(new, str) or not (MIN_PASSWORD_LEN <= len(new) <= MAX_PASSWORD_LEN):
        raise ValueError("WEAK_PASSWORD")
    if not isinstance(current, str) or len(current) > MAX_PASSWORD_LEN:
        raise ValueError("WRONG_PASSWORD")

    def mutate(user):
        # Kiểm tra trên bản ghi MỚI NHẤT, không phải bản cache của request.
        if user.get("provider") != "local" or not user.get("salt"):
            raise ValueError("NO_PASSWORD")
        if not verify_password(current, user["salt"], user["password_hash"]):
            raise ValueError("WRONG_PASSWORD")
        salt_hex, pwd_hash = hash_password(new)
        return {**user, "salt": salt_hex, "password_hash": pwd_hash,
                "session_version": int(user.get("session_version") or 0) + 1}

    return update_user_data(user_id, mutate, expected_sv=expected_sv)


def list_all_users():
    return load_users()


def set_user_role(user_id, role):
    if role not in ("admin", "user"):
        raise ValueError("BAD_ROLE")

    def mutate(user):
        user["role"] = role
        return user

    return update_user_data(user_id, mutate)


def delete_user_account(user_id):
    def mutate(data):
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            data = {"users": []}
        users = data["users"]
        new_users = [u for u in users if u.get("id") != user_id]
        if len(new_users) == len(users):
            raise ValueError("USER_NOT_FOUND")
        return {"users": new_users}

    update_github_file(USERS_PATH, {"users": []}, mutate, "Xoa tai khoan (admin)", repo=GITHUB_USERS_REPO)


def google_oauth_redirect_uri(handler):
    host = handler.headers.get("Host", "localhost")
    scheme = "https" if os.environ.get("PORT") else "http"
    return f"{scheme}://{host}/auth/google/callback"


# ===================== Danh mục / nguồn tin riêng theo tài khoản =====================

def add_user_source(user_id, name, url, lang="vi", category="stock", expected_sv=None):
    if len(name) > MAX_SOURCE_NAME_LEN or len(url) > MAX_SOURCE_URL_LEN:
        raise ValueError("TOO_LONG")
    def mutate(user):
        sources = _with_default_ai(user.get("sources"))
        if any(s.get("name", "").lower() == name.lower() for s in sources):
            raise ValueError("DUP")
        same_category = [s for s in sources if _source_category(s) == category]
        if len(same_category) >= MAX_SOURCES:
            raise ValueError("MAX")
        entry = {"name": name, "url": url}
        if lang != "vi":
            entry["lang"] = lang
        if category != "stock":
            entry["category"] = category
        user["sources"] = sources + [entry]
        return user

    updated = update_user_data(user_id, mutate, expected_sv=expected_sv)
    return updated["sources"]


def remove_user_source(user_id, name, expected_sv=None):
    def mutate(user):
        user["sources"] = [s for s in _with_default_ai(user.get("sources")) if s.get("name") != name]
        return user

    updated = update_user_data(user_id, mutate, expected_sv=expected_sv)
    return updated["sources"]


def reset_user_sources(user_id, expected_sv=None):
    """Xoá toàn bộ nguồn tin riêng của tài khoản, thay bằng bản sao danh sách
    mặc định (sources.json) tại thời điểm gọi — dùng khi danh sách mặc định
    đã có thêm nguồn mới (vd: category mới) mà tài khoản cũ chưa có, vì danh
    sách riêng chỉ là snapshot lúc tạo tài khoản, không tự đồng bộ theo sau."""
    default_sources, _ = load_sources()

    def mutate(user):
        user["sources"] = [dict(s) for s in default_sources]
        return user

    updated = update_user_data(user_id, mutate, expected_sv=expected_sv)
    return updated["sources"]


def add_user_ticker(user_id, ticker, expected_sv=None):
    def mutate(user):
        watchlist = user.get("watchlist") or []
        if ticker not in watchlist:
            watchlist = watchlist + [ticker]
        user["watchlist"] = watchlist
        return user

    updated = update_user_data(user_id, mutate, expected_sv=expected_sv)
    return updated["watchlist"]


def remove_user_ticker(user_id, ticker, expected_sv=None):
    def mutate(user):
        user["watchlist"] = [t for t in (user.get("watchlist") or []) if t != ticker]
        return user

    updated = update_user_data(user_id, mutate, expected_sv=expected_sv)
    return updated["watchlist"]


def validate_feed(url, user_source=False):
    raw = fetch_feed_url(url, timeout=8, user_source=user_source)
    root = ET.fromstring(raw)
    if not _feed_entries(root):
        raise ValueError("Không tìm thấy bài viết nào — có thể URL không phải định dạng RSS")


def fetch_url(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _is_public_ip(raw_ip):
    try:
        ip = ipaddress.ip_address(str(raw_ip).split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    # Chỉ cho địa chỉ định tuyến công khai (is_global). Danh sách cấm cũ (private/loopback/...)
    # bỏ lọt các dải không công khai như 100.64.0.0/10 (CGNAT) mà Python không coi là private.
    return ip.is_global and not ip.is_multicast


def _is_public_hostname(hostname):
    """Chặn SSRF: nguồn RSS do người dùng (kể cả ẩn danh) nhập vào không được
    trỏ tới địa chỉ nội bộ/loopback/link-local (vd: 127.0.0.1, 169.254.169.254
    - địa chỉ metadata cloud, mạng LAN nội bộ của host chạy server)."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:
        return False
    if not infos:
        return False
    return all(_is_public_ip(info[4][0]) for info in infos)


def fetch_feed_url(url, timeout=8, user_source=False):
    """Fetch URL do người dùng nhập (thêm nguồn RSS) - áp thêm kiểm tra
    ngăn SSRF so với fetch_url() dùng cho các URL cố định (VPS, 24hMoney...)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Chỉ hỗ trợ URL http/https")
    if not parsed.hostname or not _is_public_hostname(parsed.hostname):
        raise ValueError("URL không hợp lệ hoặc trỏ tới địa chỉ nội bộ")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    # Không dùng fetch_url(): urlopen mặc định tự đi theo chuyển hướng 3xx tới BẤT KỲ địa
    # chỉ nào, nên URL công khai chỉ cần trả 302 → 127.0.0.1/169.254.169.254 là lách
    # được kiểm tra ở trên. _SafeRedirectHandler kiểm tra lại từng bước chuyển hướng.
    # Giới hạn số lượt tải feed đồng thời toàn server + hạn chót TỔNG cho mỗi lượt
    # (timeout của urllib chỉ tính cho từng thao tác socket, server nhỏ giọt vẫn giữ
    # luồng rất lâu). Hết suất thì từ chối ngay thay vì xếp hàng làm cạn RAM/luồng.
    # Nguồn do user tự thêm dùng nhóm suất RIÊNG: nguồn nhỏ giọt của 1 tài khoản không
    # thể chiếm hết suất làm trống tin của khách ẩn danh (nguồn mặc định/admin).
    slots = _USER_FEED_SLOTS if user_source else _FEED_FETCH_SLOTS
    if not slots.acquire(timeout=10):
        raise ValueError("Máy chủ đang bận tải nguồn tin, thử lại sau")
    socks = []
    timed_out = threading.Event()

    def _kill():
        # Hạn chót TỔNG: timeout của socket chỉ tính cho từng lần recv, server gửi nhỏ
        # giọt từng byte (lúc kết nối/chuyển hướng/đọc header hay trong 1 lần read 64KB)
        # vẫn giữ luồng vô hạn. Hết hạn thì đóng hẳn mọi socket của lượt tải này.
        timed_out.set()
        for s in list(socks):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    watchdog = threading.Timer(FEED_TOTAL_DEADLINE, _kill)
    watchdog.daemon = True
    _feed_tls.socks = socks
    watchdog.start()
    try:
        with _SAFE_FEED_OPENER.open(req, timeout=timeout) as resp:
            chunks, total = [], 0
            while total < MAX_FEED_BYTES:
                chunk = resp.read(min(64 * 1024, MAX_FEED_BYTES - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if timed_out.is_set():
                raise ValueError("Nguồn RSS phản hồi quá chậm")
            raw = b"".join(chunks)
            if raw[:2] == b"\x1f\x8b":  # DeepMind luôn trả gzip dù không được yêu cầu
                raw = zlib.decompressobj(31).decompress(raw, MAX_FEED_BYTES)
            return raw
    except Exception:
        if timed_out.is_set():
            raise ValueError("Nguồn RSS phản hồi quá chậm")
        raise
    finally:
        watchdog.cancel()
        _feed_tls.socks = None
        slots.release()


MAX_FEED_BYTES = 5 * 1024 * 1024  # RSS thật chỉ vài trăm KB; chặn URL trả file khổng lồ
FEED_TOTAL_DEADLINE = 20  # giây cho cả 1 lượt tải feed
_FEED_FETCH_SLOTS = threading.BoundedSemaphore(8)   # nguồn mặc định/admin (tin cho mọi người)
_USER_FEED_SLOTS = threading.BoundedSemaphore(8)    # nguồn do user tự thêm + kiểm tra nguồn mới
_feed_tls = threading.local()  # socket của lượt tải feed hiện tại (để watchdog đóng)


def _register_feed_sock(sock):
    socks = getattr(_feed_tls, "socks", None)
    if socks is not None:
        socks.append(sock)


def _check_peer_public(sock):
    """Chống DNS rebinding: _is_public_hostname() phân giải tên miền 1 lần, nhưng urllib
    phân giải LẠI khi kết nối - tên miền TTL 0 có thể trả IP công khai lúc kiểm rồi
    127.0.0.1/169.254.169.254 lúc kết nối. Kiểm tra IP thật của socket đã kết nối."""
    peer = sock.getpeername()[0]
    if not _is_public_ip(peer):
        sock.close()
        raise ValueError("URL trỏ tới địa chỉ nội bộ")


class _SafeHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _check_peer_public(self.sock)
        _register_feed_sock(self.sock)


class _SafeHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        # Mở TCP rồi kiểm IP TRƯỚC khi bắt tay TLS, sau đó mới bọc TLS với SNI = tên miền.
        http.client.HTTPConnection.connect(self)
        _check_peer_public(self.sock)
        # Bọc TLS nhưng chưa bắt tay, đăng ký socket TLS cho watchdog rồi mới bắt tay, để
        # watchdog cắt được cả pha bắt tay chậm.
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host,
                                              do_handshake_on_connect=False)
        _register_feed_sock(self.sock)
        self.sock.do_handshake()


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_SafeHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_SafeHTTPSConnection, req, context=ssl.create_default_context())


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlparse(newurl)
        if p.scheme not in ("http", "https") or not p.hostname or not _is_public_hostname(p.hostname):
            raise urllib.error.HTTPError(newurl, code, "Chuyển hướng tới địa chỉ nội bộ bị chặn", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_SAFE_FEED_OPENER = urllib.request.build_opener(_SafeRedirectHandler, _SafeHTTPHandler, _SafeHTTPSHandler)


QUOTES_FRESH_TTL = 10   # giây: dưới ngưỡng này trả cache, không gọi VPS
QUOTES_STALE_TTL = 120  # giây: tới ngưỡng này vẫn trả cache ngay + làm mới ngầm
_quotes_cache = {}      # ticker -> (dict giá, thời điểm lấy) — chỉ mã VPS có trả giá
# Mã VPS không trả (sai mã/huỷ niêm yết) để ở cache RIÊNG có giới hạn: trước đây mỗi mã lạ
# nằm vĩnh viễn trong _quotes_cache, khách ẩn danh gửi mã ngẫu nhiên làm RAM tăng mãi.
_quotes_unknown = OrderedDict()  # ticker -> thời điểm ghi nhận là mã không có
QUOTES_UNKNOWN_MAX = 2000
QUOTES_UNKNOWN_TTL = 3600  # giây
_quotes_lock = threading.Lock()
_quotes_refreshing = set()  # các mã đang được luồng nền làm mới


def get_quotes(tickers):
    """Giá cổ phiếu có cache theo từng mã (stale-while-revalidate).
    VPS getliststockdata mất ~9s khi gọi từ IP Render (local chỉ ~0,06s), nên
    không thể để mỗi request người dùng chờ trọn lần gọi đó: mã nào còn mới thì
    trả luôn; mã đã cũ nhưng chưa quá QUOTES_STALE_TTL thì trả bản cũ ngay và
    làm mới ở luồng nền; chỉ mã chưa có/quá cũ mới phải chờ gọi VPS."""
    now = time.time()
    missing, stale = [], []
    with _quotes_lock:
        for t in tickers:
            unknown_ts = _quotes_unknown.get(t)
            if unknown_ts is not None and now - unknown_ts < QUOTES_UNKNOWN_TTL:
                continue  # đã biết là mã không có, không gọi lại VPS
            entry = _quotes_cache.get(t)
            age = now - entry[1] if entry else None
            if entry is None or age >= QUOTES_STALE_TTL:
                missing.append(t)
            elif age >= QUOTES_FRESH_TTL and t not in _quotes_refreshing:
                stale.append(t)
        _quotes_refreshing.update(stale)

    if stale:
        def _bg(ts=stale):
            try:
                _fetch_and_cache_quotes(ts)
            except Exception:
                pass
            finally:
                with _quotes_lock:
                    _quotes_refreshing.difference_update(ts)
        threading.Thread(target=_bg, daemon=True).start()

    if missing:
        try:
            _fetch_and_cache_quotes(missing)
        except Exception:
            # VPS lỗi: còn giá cũ (quá QUOTES_STALE_TTL) của mã nào thì trả giá đó,
            # chỉ báo lỗi khi không có gì trong cache cho toàn bộ các mã được hỏi.
            with _quotes_lock:
                if not any(_quotes_cache.get(t, (None,))[0] for t in tickers):
                    raise

    with _quotes_lock:
        return [_quotes_cache[t][0] for t in tickers
                if t in _quotes_cache and _quotes_cache[t][0] is not None]


def _fetch_and_cache_quotes(tickers):
    data = _fetch_quotes_vps(tickers)
    ts = time.time()
    with _quotes_lock:
        for q in data:
            if q.get("ticker"):
                _quotes_cache[q["ticker"]] = (q, ts)
                _quotes_unknown.pop(q["ticker"], None)
        # Mã VPS không trả về (sai mã/huỷ niêm yết) ghi vào cache riêng có giới hạn để
        # không gọi lại VPS (~9s trên Render) ở mọi lượt làm mới của người dùng đó.
        returned = {q.get("ticker") for q in data}
        for t in tickers:
            if t not in returned:
                _quotes_unknown.pop(t, None)
                _quotes_unknown[t] = ts
                while len(_quotes_unknown) > QUOTES_UNKNOWN_MAX:
                    _quotes_unknown.popitem(last=False)
    return data


def _fetch_quotes_vps(tickers):
    key = ",".join(tickers)
    url = f"https://bgapidatafeed.vps.com.vn/getliststockdata/{key}"
    raw = fetch_url(url, timeout=15)
    data = json.loads(raw)
    out = []
    for item in data:
        sym = item.get("sym")
        try:
            last = float(item.get("lastPrice") or 0)
            ref = float(item.get("r") or 0)
            ceil_ = float(item.get("c") or 0)
            floor_ = float(item.get("f") or 0)
            high = float(item.get("highPrice") or 0)
            low = float(item.get("lowPrice") or 0)
            vol = int(float(item.get("lot") or 0))
        except (TypeError, ValueError):
            continue

        change = last - ref
        change_pct = (change / ref * 100) if ref else 0
        if last <= 0:
            # Chưa khớp lệnh (trước giờ mở cửa hoặc mã tạm ngừng giao dịch): VPS trả
            # lastPrice = 0, không phải giảm 100%. Giữ last = 0 để tab Ngành/báo cáo lọc bỏ.
            change, change_pct, status = 0, 0, "ref"
        elif ceil_ > 0 and last >= ceil_:
            status = "ceil"
        elif floor_ > 0 and last <= floor_:
            status = "floor"
        elif last > ref:
            status = "up"
        elif last < ref:
            status = "down"
        else:
            status = "ref"

        out.append({
            "ticker": sym,
            "last": round(last * 1000),
            "ref": round(ref * 1000),
            "change": round(change * 1000),
            "changePct": round(change_pct, 2),
            "high": round(high * 1000),
            "low": round(low * 1000),
            "volume": vol,
            "foreignBuyVol": item.get("fBVol"),
            "foreignSellVol": item.get("fSVolume"),
            "status": status,
        })
    return out


INDEX_CONFIGS = [
    {"name": "VN-INDEX", "slug": "vn-index", "chartSymbol": "VNINDEX", "vpsCode": "10"},
    {"name": "VN30-INDEX", "slug": "vn30-index", "chartSymbol": "VN30", "vpsCode": "11"},
    # HNX ngừng tính HNX-Index từ 28/12/2026: toàn bộ cổ phiếu niêm yết HNX chuyển sang
    # HOSE và vào rổ VN-Index. UPCOM vẫn được duy trì.
    {"name": "HNX-INDEX", "slug": "hnx-index", "chartSymbol": "HNX", "vpsCode": "02", "endDate": "2026-12-28"},
    {"name": "UPCOM", "slug": "upcom-index", "chartSymbol": "UPCOM", "vpsCode": "03"},
]


def _active_index_configs(today=None):
    """Bỏ các chỉ số đã ngừng tính (từ endDate trở đi, theo ngày giờ VN)."""
    today = today or datetime.now(VN_TZ).strftime("%Y-%m-%d")
    return [c for c in INDEX_CONFIGS if today < c.get("endDate", "9999-12-31")]


INDICES_CACHE_TTL = 30  # giây
_indices_cache = {"data": None, "ts": 0}


def _extract_num(pattern, text):
    m = re.search(pattern, text)
    return float(m.group(1)) if m else None


def _fetch_index_summary(slug, timeout=10):
    raw = fetch_url(f"https://24hmoney.vn/indices/{slug}", timeout=timeout)
    text = raw.decode("utf-8", errors="ignore")
    idx = text.find("indicesDetail:{")
    segment = text[idx : idx + 1500] if idx != -1 else text

    prior = _extract_num(r"prior_market_index:([\d.]+)", segment)
    change = _extract_num(r"\bchange:(-?[\d.]+)", segment)
    change_pct = _extract_num(r"change_percent:(-?[\d.]+)", segment)
    acc_val = _extract_num(r"accumulated_val:([\d.]+)", segment)
    fbuy = _extract_num(r"foreign_today_buy_value:([\d.]+)", segment)
    fsell = _extract_num(r"foreign_today_sell_value:([\d.]+)", segment)

    if prior is None or change is None:
        raise ValueError("Không đọc được dữ liệu chỉ số")

    return {
        "value": round(prior + change, 2),
        "change": change,
        "changePct": change_pct,
        "tradingValue": acc_val,
        "foreignNet": round((fbuy or 0) - (fsell or 0), 2),
    }


def _fetch_index_summary_vps(vps_code):
    """Nguồn chính: VPS data feed (cùng nguồn với get_quotes, chạy ổn từ Render).
    24hMoney trả 403 cho IP của Render nên không dùng làm nguồn chính nữa.
    Trường ot = "thay đổi|%|GTGD (triệu đồng)|mã tăng|mã giảm|mã đứng giá";
    dấu của thay đổi lấy từ cIndex - oIndex vì ot không mang dấu."""
    raw = fetch_url(f"https://bgapidatafeed.vps.com.vn/getlistindexdetail/{vps_code}", timeout=8)
    rows = json.loads(raw)
    d = rows[0] if rows else None
    if not d or d.get("cIndex") is None or d.get("oIndex") is None:
        raise ValueError("VPS không trả dữ liệu chỉ số")
    cur = float(d["cIndex"])
    prior = float(d["oIndex"])
    change = round(cur - prior, 2)
    change_pct = round(change / prior * 100, 2) if prior else 0.0
    try:
        trading_value = round(float(d.get("value") or 0) / 1000, 2)  # triệu đồng -> tỷ đồng
    except (TypeError, ValueError):
        trading_value = None
    return {
        "value": round(cur, 2),
        "change": change,
        "changePct": change_pct,
        "tradingValue": trading_value,
        "foreignNet": None,  # VPS không có; bổ sung từ 24hMoney nếu truy cập được
    }


def _fetch_index_series(chart_symbol):
    to_ts = int(time.time())
    from_ts = to_ts - 86400
    url = (
        f"https://dchart-api.vndirect.com.vn/dchart/history"
        f"?symbol={chart_symbol}&resolution=15&from={from_ts}&to={to_ts}"
    )
    raw = fetch_url(url, timeout=10)
    data = json.loads(raw)
    closes = data.get("c") or []
    # Giới hạn số điểm để đồ thị nhẹ và mượt
    if len(closes) > 60:
        step = len(closes) // 60
        closes = closes[::step]
    return closes


def _fetch_one_index(cfg):
    try:
        try:
            summary = _fetch_index_summary_vps(cfg["vpsCode"])
            try:  # bổ sung GT ròng NĐTNN nếu 24hMoney không chặn; timeout ngắn vì
                  # đang biết 24hMoney chặn IP Render/GitHub Actions, không để nó
                  # kéo dài cả request chỉ vì 1 trường phụ.
                extra = _fetch_index_summary(cfg["slug"], timeout=4)
                summary["foreignNet"] = extra.get("foreignNet")
            except Exception:
                pass
        except Exception:
            summary = _fetch_index_summary(cfg["slug"])  # dự phòng
        try:
            summary["series"] = _fetch_index_series(cfg["chartSymbol"])
        except Exception:
            summary["series"] = []
        summary["name"] = cfg["name"]
        return summary
    except Exception as e:
        return {"name": cfg["name"], "error": str(e)}


def get_market_indices():
    now = time.time()
    if _indices_cache["data"] is not None and now - _indices_cache["ts"] < INDICES_CACHE_TTL:
        return _indices_cache["data"]

    # Các chỉ số tải song song (giống ThreadPoolExecutor trong get_news()) — tải
    # tuần tự từng khiến /api/indices mất ~40s trên Render vì mỗi chỉ số tự nó
    # đã gọi 3 API ngoài (VPS, 24hMoney, vndirect) nối tiếp nhau.
    configs = _active_index_configs()
    with ThreadPoolExecutor(max_workers=len(configs)) as pool:
        result = list(pool.map(_fetch_one_index, configs))

    _indices_cache["data"] = result
    _indices_cache["ts"] = now
    return result


# ===================== Nhóm ngành (số liệu giá thật, không AI) =====================
# Một hàm thống kê ngành dùng chung cho tab "Ngành" (trực tiếp, get_live_sectors)
# và báo cáo cuối phiên (_report_market_block) — để 2 nơi không bao giờ lệch số.
# Trước đây tab Ngành đọc sector_analysis.json, tab Thị trường đọc
# market_overview.json (2 workflow GitHub Actions ghi 2 lần/ngày) — trùng nội dung
# với báo cáo ngày và lệch giờ nhau, đã bỏ (xem .claude/docs/architecture.md).
VN_TZ = timezone(timedelta(hours=7))

SECTOR_ANALYSIS_DISCLAIMER = (
    "Đây là tổng hợp thông tin tham khảo từ tin tức và báo cáo phân tích thị trường, "
    "không phải khuyến nghị đầu tư. Nhà đầu tư cần tự nghiên cứu thêm và cân nhắc kỹ "
    "trước khi ra quyết định."
)

SECTOR_TICKERS = [
    ("Ngân hàng", ["VCB", "BID", "CTG", "TCB", "MBB", "ACB", "VPB", "STB"]),
    ("Bất động sản", ["VIC", "VHM", "VRE", "NVL", "PDR", "DXG"]),
    ("Chứng khoán", ["SSI", "VND", "VCI", "HCM", "VIX", "MBS"]),
    ("Thép", ["HPG", "HSG", "NKG"]),
    ("Bán lẻ", ["MWG", "PNJ", "FRT", "DGW"]),
    ("Bất động sản khu công nghiệp", ["IDC", "KBC", "BCM", "SZC"]),
    ("Dầu khí", ["GAS", "PLX", "PVD", "PVS"]),
    ("Thực phẩm - Đồ uống", ["VNM", "MSN", "SAB"]),
]


def _fmt_vn_num(n, decimals=2):
    s = f"{abs(n):,.{decimals}f}"
    s = s.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"-{s}" if n < 0 else s


def _sector_stats(by_ticker, with_tickers=False):
    """Thống kê từng nhóm ngành từ dict ticker -> quote, sắp theo % bình quân giảm dần."""
    out = []
    for name, tickers in SECTOR_TICKERS:
        rows = [by_ticker[t] for t in tickers if t in by_ticker]
        if not rows:
            continue
        best = max(rows, key=lambda q: q["changePct"])
        item = {
            "name": name,
            "avgChangePct": round(sum(q["changePct"] for q in rows) / len(rows), 2),
            "up": sum(1 for q in rows if q["changePct"] > 0),
            "down": sum(1 for q in rows if q["changePct"] < 0),
            "total": len(rows),
            "leader": {"ticker": best["ticker"], "changePct": best["changePct"]},
        }
        if with_tickers:
            item["tickers"] = [
                {"ticker": q["ticker"], "last": q["last"], "changePct": q["changePct"], "volume": q["volume"]}
                for q in sorted(rows, key=lambda q: -q["changePct"])
            ]
        out.append(item)
    out.sort(key=lambda x: x["avgChangePct"], reverse=True)
    return out


# Ngày thường sàn nghỉ lễ (HOSE công bố mỗi năm vào tháng 12) — BỔ SUNG HẰNG NĂM. Ngày nghỉ
# chưa kịp thêm vẫn được _ensure_new_session() chặn khi tạo báo cáo cuối phiên.
MARKET_HOLIDAYS = {
    "2026-11-24",                                                          # Ngày Văn hóa Việt Nam
    "2027-01-01",                                                          # Tết Dương lịch
    "2027-02-04", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10",  # Tết Đinh Mùi
    "2027-04-16",                                                          # Giỗ Tổ Hùng Vương
    "2027-04-30", "2027-05-03",                                            # 30/4, 1/5 (nghỉ bù)
    "2027-07-27",                                                          # Ngày Thương binh - Liệt sĩ
    "2027-09-02", "2027-09-03",                                            # Quốc khánh
    "2027-11-24",                                                          # Ngày Văn hóa Việt Nam
}


def _is_market_holiday(now_vn):
    return now_vn.strftime("%Y-%m-%d") in MARKET_HOLIDAYS


def _trading_status(now_vn):
    if now_vn.weekday() >= 5:
        return "closed", "Nghỉ cuối tuần"
    if _is_market_holiday(now_vn):
        return "closed", "Nghỉ lễ"
    hm = now_vn.hour * 60 + now_vn.minute
    if hm < 9 * 60:
        return "pre", "Chưa mở cửa"
    if hm < 15 * 60:
        return "open", "Trong phiên"
    return "closed", "Đã đóng cửa"


LIVE_SECTORS_CACHE_TTL = 30  # giây; giá bên dưới đã có cache riêng trong get_quotes()
_live_sectors_cache = {"data": None, "ts": 0}


_live_sectors_last_good = {}


def _legacy_sector_snapshot():
    """Dự phòng cuối cùng: sector_analysis.json cũ đi kèm bản deploy (workflow tạo
    file này đã tắt từ 11/2026). Chỉ có câu mô tả, không có số liệu % theo ngành."""
    try:
        with open(os.path.join(BASE_DIR, "sector_analysis.json"), encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        return None
    sectors = [{"name": x.get("name"), "outlook": x.get("outlook", "")} for x in old.get("sectors", []) if x.get("name")]
    if not sectors:
        return None
    return {"live": False, "asOf": str(old.get("generated_at", ""))[:10], "sectors": sectors, "legacy": True}


def get_live_sectors():
    """Tab "Ngành": tính trực tiếp từ giá khớp lệnh (dùng chung cache của get_quotes).
    Trước giờ mở cửa VPS chưa có giá khớp (last = 0) → lấy bảng ngành của báo cáo
    cuối phiên gần nhất. Kèm nhận định ngành của bản tin Claude mới nhất nếu có."""
    now = time.time()
    if _live_sectors_cache["data"] is not None and now - _live_sectors_cache["ts"] < LIVE_SECTORS_CACHE_TTL:
        return _live_sectors_cache["data"]

    now_vn = datetime.now(VN_TZ)
    status, status_label = _trading_status(now_vn)
    all_tickers = sorted({t for _, tickers in SECTOR_TICKERS for t in tickers})
    try:
        quotes = [q for q in get_quotes(all_tickers) if q["last"] > 0 and q["ref"] > 0]
    except Exception:
        quotes = []

    result = {
        "generated_at": now_vn.strftime("%Y-%m-%dT%H:%M:%S+07:00"),
        "status": status,
        "statusLabel": status_label,
        "disclaimer": SECTOR_ANALYSIS_DISCLAIMER,
    }
    if len(quotes) >= len(all_tickers) // 2:
        result["live"] = True
        result["sectors"] = _sector_stats({q["ticker"]: q for q in quotes}, with_tickers=True)
    else:
        reports = _load_report_list(DAILY_REPORTS_PATH)
        prev = (next((r for r in reports if r.get("session") == "afternoon" and (r.get("market") or {}).get("sectors")), None)
                or next((r for r in reports if (r.get("market") or {}).get("sectors")), None))
        today = now_vn.strftime("%Y-%m-%d")
        last_good_today = (_live_sectors_last_good.get("sectors")
                           and _live_sectors_last_good.get("generated_at", "")[:10] == today)
        if last_good_today:
            # Trong ngày đã có kết quả trực tiếp (VPS chập chờn / thiếu giá giữa phiên):
            # số liệu vài phút trước sát hơn báo cáo cuối phiên hôm trước.
            result["live"] = False
            result["asOf"] = today
            result["lastLiveAt"] = _live_sectors_last_good["generated_at"]
            result["sectors"] = _live_sectors_last_good["sectors"]
        elif prev:
            result["live"] = False
            result["asOf"] = prev.get("market_from") or prev["date"]
            result["sectors"] = prev["market"]["sectors"]
        elif _live_sectors_last_good.get("sectors"):
            result["live"] = False
            result["asOf"] = _live_sectors_last_good["generated_at"][:10]
            result["sectors"] = _live_sectors_last_good["sectors"]
        else:
            legacy = _legacy_sector_snapshot()
            if not legacy:
                raise RuntimeError("Chưa có giá khớp lệnh và chưa có dữ liệu ngành dự phòng nào")
            result.update(legacy)

    analysis = _latest_analysis()
    if analysis:
        # Bản tin thường không có nhận định theo ngành mà có "mã đáng chú ý" kèm
        # ghi chú — gắn ghi chú đó vào đúng thẻ ngành chứa mã trên frontend.
        notes = {t.get("ticker"): t.get("note", "") for t in analysis.get("tickers") or [] if t.get("ticker")}
        if analysis.get("sectors") or notes:
            result["views"] = {
                "date": analysis.get("date"),
                "title": analysis.get("title"),
                "items": analysis.get("sectors") or [],
                "tickerNotes": notes,
                "stale": is_stale_analysis(analysis),
            }
    result["dataSource"] = _data_source(DAILY_REPORTS_PATH, DAILY_ANALYSIS_PATH)
    if result.get("live"):
        _live_sectors_last_good.update(generated_at=result["generated_at"], sectors=result["sectors"])
    _live_sectors_cache.update(data=result, ts=now)
    return result


# ===================== Báo cáo hàng ngày (tự động, không AI) =====================
# Server tự tạo báo cáo 2 lần/ngày giao dịch (8:30 trước phiên, 16:00 sau đóng cửa)
# bằng 1 luồng nền trong chính server.py — KHÔNG dùng GitHub Actions vì GitHub App
# không có quyền `workflow` để thêm file workflow mới (xem CLAUDE.md mục 5).
# keep-alive.yml ping mỗi 10 phút nên server luôn thức đúng giờ; nếu lỡ giờ do
# restart, luồng nền tự bù khi chạy lại (vẫn trong khung giờ của phiên đó).
#
# Bài phân tích do Claude viết (scheduled task trên máy cá nhân) nằm ở file riêng
# DAILY_ANALYSIS_PATH, được push bằng git — server chỉ đọc, không ghi file đó.
DAILY_REPORTS_PATH = "daily_reports.json"
DAILY_ANALYSIS_PATH = "daily_analysis.json"
DAILY_REPORTS_KEEP = 60          # số bản báo cáo tự động lưu lại
DAILY_ANALYSIS_KEEP = 150  # khớp KEEP trong scripts/add_daily_analysis.py

# ===================== Nhận bài phân tích trực tiếp từ routine cloud =====================
# Routine "Digest chứng khoán trưa và chiều" (Claude cloud) viết bản tin xong thì POST
# thẳng bài lên /api/ingest/analysis — không còn phải qua Gmail → máy Mac → git push
# (máy ngủ/mất mạng là bài trễ). Xác thực bằng mã bí mật INGEST_TOKEN (env Render,
# KHÔNG bao giờ đưa vào repo). Kiểm tra dữ liệu giống scripts/add_daily_analysis.py.
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
ANALYSIS_SECTOR_NAMES = [name for name, _ in SECTOR_TICKERS]
_ANALYSIS_LIST_KEYS = ("key_findings", "action_items", "sources", "sectors", "tickers", "sections")
_ANALYSIS_ALLOWED_KEYS = {
    "date", "session", "kind", "origin", "generated_at", "title", "summary", "disclaimer",
} | set(_ANALYSIS_LIST_KEYS)
# Web để công khai: chặn các dấu hiệu nội dung riêng tư lọt vào (xem SKILL.md tác vụ Mac).
_ANALYSIS_FORBIDDEN = ("[DATA]", "[PICKS]", "[STREAK]", "drive.google.com", "docs.google.com",
                       "mail.google.com", "số tài khoản", "sao kê")
ANALYSIS_DISCLAIMER = (
    "Bài phân tích do Claude tổng hợp từ tin tức công khai, chỉ mang tính tham khảo, "
    "không phải khuyến nghị đầu tư."
)


def validate_analysis_entry(entry):
    """Trả về bản đã làm sạch của 1 bài phân tích, sai thì raise ValueError(lý do)."""
    if not isinstance(entry, dict):
        raise ValueError("Bài phải là 1 object JSON")
    unknown = set(entry) - _ANALYSIS_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Trường không hỗ trợ: {', '.join(sorted(unknown))}")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(entry.get("date", ""))):
        raise ValueError("Thiếu hoặc sai 'date' (YYYY-MM-DD)")
    if entry.get("session") not in (None, "morning", "midday", "afternoon"):
        raise ValueError("'session' chỉ nhận morning, midday hoặc afternoon")
    if entry.get("kind") not in (None, "bulletin", "weekly", "monthly", "company"):
        raise ValueError("'kind' chỉ nhận bulletin, weekly, monthly hoặc company")
    for key in ("title", "summary"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise ValueError(f"Thiếu '{key}'")
    for key in _ANALYSIS_LIST_KEYS:
        if key in entry and not isinstance(entry[key], list):
            raise ValueError(f"'{key}' phải là danh sách")
    for sec in entry.get("sections", []):
        if not isinstance(sec, dict) or not isinstance(sec.get("items", []), list):
            raise ValueError("'sections' phải là danh sách {title, items[]}")
    for sec in entry.get("sectors", []):
        if not isinstance(sec, dict) or not str(sec.get("view", "")).strip():
            raise ValueError("'sectors' phải là danh sách {name, view} và view không rỗng")
        if sec.get("name") not in ANALYSIS_SECTOR_NAMES:
            raise ValueError(f"Tên ngành không hợp lệ: {sec.get('name')!r}. Chỉ dùng: {', '.join(ANALYSIS_SECTOR_NAMES)}")
    for t in entry.get("tickers", []):
        if not isinstance(t, dict) or not re.fullmatch(r"[A-Z0-9]{2,10}", str(t.get("ticker", ""))):
            raise ValueError("'tickers' phải là danh sách {ticker, note} với mã chữ hoa")
    text = json.dumps(entry, ensure_ascii=False)
    lowered = text.lower()
    for bad in _ANALYSIS_FORBIDDEN:
        if bad.lower() in lowered:
            raise ValueError(f"Bài có nội dung không được đăng công khai: {bad!r}")
    if len(text) > 40_000:
        raise ValueError("Bài quá dài (tối đa ~40 KB)")
    clean = dict(entry)
    clean.setdefault("generated_at", datetime.now(VN_TZ).strftime("%Y-%m-%dT%H:%M:%S+07:00"))
    clean.setdefault("disclaimer", ANALYSIS_DISCLAIMER)
    return clean


def add_analysis_entry(entry):
    """Ghi 1 bài đã kiểm tra vào daily_analysis.json qua GitHub (thay bài trùng date+session+kind)."""
    key = (entry["date"], entry.get("session"), entry.get("kind"))
    result = {}

    def mutate(data):
        items = [a for a in _items_of(data)
                 if (a.get("date"), a.get("session"), a.get("kind")) != key]
        result["replaced"] = len(_items_of(data)) - len(items)
        items.append(entry)
        items.sort(key=lambda a: a.get("generated_at", ""), reverse=True)
        items = items[:DAILY_ANALYSIS_KEEP]
        result["total"] = len(items)
        return {"items": items}

    label = f"{entry['date']} ({entry.get('kind') or ''} {entry.get('session') or ''})".replace("  ", " ")
    update_github_file(DAILY_ANALYSIS_PATH, {"items": []}, mutate, f"Bản tin từ routine cloud {label}")
    _report_last_good.pop(DAILY_ANALYSIS_PATH, None)
    return result
# Báo cáo tuần (đã tổng hợp sẵn, đẩy bằng git như daily_analysis.json) — server chỉ đọc.
WEEKLY_REPORTS_PATH = "weekly_reports.json"
WEEKLY_REPORTS_API_LIMIT = 26
DAILY_REPORTS_API_LIMIT = 20     # số bản báo cáo tự động trả về cho web
DAILY_ANALYSIS_API_LIMIT = 60    # số bài phân tích trả về cho web
DAILY_REPORT_SLOTS = [           # (phiên, giờ, phút, hết khung giờ bù — giờ VN)
    ("morning", 8, 30, 16),
    ("afternoon", 16, 0, 24),
]
DAILY_REPORT_RETRY_SECONDS = 10 * 60
DAILY_REPORT_SCHEDULER_ENABLED = os.environ.get("DAILY_REPORT_SCHEDULER", "1") != "0"
_daily_report_last_attempt = {}
_daily_report_lock = threading.Lock()
_TICKER_WORD_RE = re.compile(r"\b[A-Z][A-Z0-9]{2}\b")


def _report_hot_news(limit=8):
    """Lấy tin được nhiều nguồn cùng đưa nhất trong 24h qua (cùng thuật toán Tin nóng)."""
    try:
        items = get_news(category="stock").get("items", [])
    except Exception:
        return []
    cutoff = time.time() - 24 * 3600
    recent = [it for it in items if _pub_ts(it["pubDate"]) >= cutoff] or items
    recent = sorted(recent, key=lambda it: (it["sourceCount"], _pub_ts(it["pubDate"])), reverse=True)
    out = []
    for it in recent[:limit]:
        srcs = it.get("sources") or [{}]
        first = next((s for s in srcs if s.get("title") == it["title"]), srcs[0])
        out.append({
            "title": it["title"],
            "link": first.get("link", ""),
            "pubDate": it["pubDate"],
            "sourceCount": it["sourceCount"],
            "sources": sorted({s["source"] for s in it.get("sources", [])}),
        })
    return out


def _mentioned_tickers(news, known):
    counts = {}
    for it in news:
        for w in set(_TICKER_WORD_RE.findall(it["title"])):
            if w in known:
                counts[w] = counts.get(w, 0) + 1
    return [{"ticker": t, "count": c} for t, c in sorted(counts.items(), key=lambda x: -x[1])[:8]]


def _report_market_block(date_label):
    """Chỉ số + nhóm ngành + top mã tăng/giảm/khối lượng từ giá khớp lệnh thật."""
    indices = []
    for idx in get_market_indices():
        if idx.get("error"):
            continue
        indices.append({k: idx.get(k) for k in ("name", "value", "change", "changePct", "tradingValue", "foreignNet")})

    all_tickers = sorted({t for _, tickers in SECTOR_TICKERS for t in tickers})
    try:
        quotes = [q for q in get_quotes(all_tickers) if q["last"] > 0 and q["ref"] > 0]
    except Exception:
        quotes = []
    by_ticker = {q["ticker"]: q for q in quotes}

    sectors = _sector_stats(by_ticker)

    def slim(q):
        return {"ticker": q["ticker"], "last": q["last"], "changePct": q["changePct"], "volume": q["volume"]}

    movers = {
        "gainers": [slim(q) for q in sorted(quotes, key=lambda q: -q["changePct"]) if q["changePct"] > 0][:5],
        "losers": [slim(q) for q in sorted(quotes, key=lambda q: q["changePct"]) if q["changePct"] < 0][:5],
        "volume": [slim(q) for q in sorted(quotes, key=lambda q: -q["volume"])][:5],
    }

    lines = []
    vni = next((i for i in indices if i["name"] == "VN-INDEX"), None)
    if vni and vni.get("value"):
        verb = "tăng" if vni["change"] > 0 else ("giảm" if vni["change"] < 0 else "đứng giá")
        s = (f"VN-Index {verb} {_fmt_vn_num(abs(vni['change']))} điểm ({_fmt_vn_num(vni['changePct'])}%) "
             f"phiên {date_label}, đạt {_fmt_vn_num(vni['value'])} điểm")
        if vni.get("tradingValue"):
            s += f", giá trị giao dịch {_fmt_vn_num(vni['tradingValue'])} tỷ đồng"
        lines.append(s + ".")
    if len(sectors) >= 2:
        top, bottom = sectors[0], sectors[-1]
        lines.append(
            f"Nhóm ngành mạnh nhất: {top['name']} (bình quân {_fmt_vn_num(top['avgChangePct'])}%, "
            f"{top['up']}/{top['total']} mã tăng); yếu nhất: {bottom['name']} "
            f"({_fmt_vn_num(bottom['avgChangePct'])}%)."
        )
    if movers["gainers"]:
        lines.append("Tăng mạnh: " + ", ".join(f"{q['ticker']} (+{_fmt_vn_num(q['changePct'])}%)" for q in movers["gainers"][:3]) + ".")
    if movers["losers"]:
        lines.append("Giảm mạnh: " + ", ".join(f"{q['ticker']} ({_fmt_vn_num(q['changePct'])}%)" for q in movers["losers"][:3]) + ".")
    return {"indices": indices, "sectors": sectors, "movers": movers, "summary": " ".join(lines)}


class NoNewSession(Exception):
    """Số liệu cuối phiên y hệt phiên trước: hôm nay sàn không giao dịch."""


def _ensure_new_session(report, previous_reports):
    """VPS vẫn trả số của phiên gần nhất trong ngày nghỉ. VN-Index lẫn giá trị giao dịch
    trùng khít báo cáo cuối phiên của ngày trước thì đó không phải phiên mới (đã xảy ra 24/11/2026)."""
    def vnindex(r):
        idx = next((i for i in (r.get("market") or {}).get("indices") or [] if i.get("name") == "VN-INDEX"), {})
        return idx.get("value"), idx.get("tradingValue")

    current = vnindex(report)
    prev = next((r for r in (previous_reports or [])
                 if r.get("session") == "afternoon" and r.get("date", "") < report["date"]), None)
    if prev and all(current) and current == vnindex(prev):
        raise NoNewSession(f"Số liệu trùng khít phiên {prev['date']} — hôm nay không có phiên giao dịch mới")


def compute_daily_report(session, previous_reports=None):
    now_vn = datetime.now(VN_TZ)
    date_label = now_vn.strftime("%d/%m")
    known = {t for _, tickers in SECTOR_TICKERS for t in tickers}
    news = _report_hot_news()
    report = {
        "date": now_vn.strftime("%Y-%m-%d"),
        "session": session,
        "generated_at": now_vn.strftime("%Y-%m-%dT%H:%M:%S+07:00"),
        "disclaimer": SECTOR_ANALYSIS_DISCLAIMER,
        "hot_news": news,
        "mentioned_tickers": _mentioned_tickers(news, known),
    }
    if session == "afternoon":
        report["title"] = f"Báo cáo cuối phiên {date_label}"
        report["market"] = _report_market_block(date_label)
        _ensure_new_session(report, previous_reports)
    else:
        # 8:30 chưa mở cửa — giá VPS lúc này chưa khớp lệnh, nên lấy lại số liệu
        # cuối phiên gần nhất đã lưu thay vì tính từ giá chưa có ý nghĩa.
        report["title"] = f"Bản tin sáng {date_label}"
        prev = next((r for r in (previous_reports or []) if r.get("session") == "afternoon" and r.get("market")), None)
        if prev:
            report["market"] = prev["market"]
            report["market_from"] = prev["date"]
    headline = ""
    if news and news[0]["sourceCount"] < 2:
        headline = f"Tin mới nhất: \"{news[0]['title']}\"."
    elif news:
        headline = f"Tin được nhiều nguồn đưa nhất: \"{news[0]['title']}\" ({news[0]['sourceCount']} nguồn)."
    market_summary = (report.get("market") or {}).get("summary", "")
    if session == "morning" and market_summary:
        market_summary = "Phiên trước: " + market_summary
    report["summary"] = " ".join(x for x in (market_summary, headline) if x) or "Chưa đủ dữ liệu để tóm tắt."
    return report


# Nguồn dữ liệu của lần đọc gần nhất: "github" | "memory" | "bundled" — web dùng để
# báo "đang hiện dữ liệu dự phòng" thay vì để trống khi GitHub API lỗi.
_report_last_good = {}
_report_source = {}


def _items_of(data):
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


def _load_report_list(path):
    """Chỉ dùng để ĐỌC (ghi luôn đi qua update_github_file với force=True, không
    bao giờ dùng bản dự phòng). Thứ tự dự phòng khi GitHub API lỗi (mạng, rate
    limit, token GitHub App): bản đọc thành công gần nhất trong RAM → bản file đi
    kèm code lúc deploy (repo public chứa sẵn daily_reports/daily_analysis.json)."""
    try:
        data, _ = load_github_file(path, {"items": []})
        items = _items_of(data)
        if items:
            _report_last_good[path] = items
            _report_source[path] = "github"
            return items
        # Rỗng/404 (repo đổi tên, cấu hình sai...) — 2 file này thực tế không bao giờ rỗng.
        print(f"[report] {path} trên GitHub rỗng hoặc không tồn tại — thử dữ liệu dự phòng")
    except Exception as e:
        print(f"[report] Không đọc được {path} từ GitHub ({e}) — dùng dữ liệu dự phòng")
    if path in _report_last_good:
        _report_source[path] = "memory"
        return _report_last_good[path]
    try:
        with open(os.path.join(BASE_DIR, path), encoding="utf-8") as f:
            items = _items_of(json.load(f))
        _report_source[path] = "bundled"
        return items
    except Exception:
        _report_source[path] = "none"
        return []


def _data_source(*paths):
    """'github' nếu mọi file đều đọc được từ GitHub, ngược lại trả nguồn dự phòng kém nhất."""
    order = ["github", "memory", "bundled", "none"]
    return max((_report_source.get(p, "github") for p in paths), key=order.index)


def generate_daily_report(session):
    previous = _load_report_list(DAILY_REPORTS_PATH)
    report = compute_daily_report(session, previous)

    def mutate(current):
        items = current.get("items") if isinstance(current, dict) else None
        items = [r for r in (items or []) if not (r.get("date") == report["date"] and r.get("session") == session)]
        items.insert(0, report)
        items.sort(key=lambda r: r.get("generated_at", ""), reverse=True)
        return {"items": items[:DAILY_REPORTS_KEEP]}

    update_github_file(DAILY_REPORTS_PATH, {"items": []}, mutate, f"Báo cáo hàng ngày {report['date']} ({session}) — tự động, không AI")
    return report


def _daily_report_tick():
    now_vn = datetime.now(VN_TZ)
    if now_vn.weekday() >= 5 or _is_market_holiday(now_vn):
        return
    today = now_vn.strftime("%Y-%m-%d")
    for session, hh, mm, until_h in DAILY_REPORT_SLOTS:
        start = now_vn.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if not (start <= now_vn and now_vn.hour < until_h):
            continue
        key = (today, session)
        if time.time() - _daily_report_last_attempt.get(key, 0) < DAILY_REPORT_RETRY_SECONDS:
            continue
        if any(r.get("date") == today and r.get("session") == session for r in _load_report_list(DAILY_REPORTS_PATH)):
            _daily_report_last_attempt[key] = time.time()
            continue
        _daily_report_last_attempt[key] = time.time()
        try:
            with _daily_report_lock:
                generate_daily_report(session)
        except NoNewSession as e:
            # Vẫn thử lại theo DAILY_REPORT_RETRY_SECONDS (phòng khi VPS chỉ cập nhật chậm).
            print(f"[daily-report] Bỏ qua {today} ({session}): {e}")
            continue
        print(f"[daily-report] Đã tạo báo cáo {today} ({session})")


def _daily_report_loop():
    time.sleep(30)  # để server khởi động xong rồi mới gọi API ngoài
    while True:
        try:
            _daily_report_tick()
        except Exception as e:
            print(f"[daily-report] Lỗi: {e}")
        time.sleep(60)


MARKET_WARM_INTERVAL = 30  # giây


def _market_warm_loop():
    """Giữ sẵn giá các mã ngành/mặc định và chỉ số trong cache. VPS mất ~9s/lần từ
    IP Render; không có luồng này thì người xem đầu tiên sau mỗi lần restart hoặc
    sau > QUOTES_STALE_TTL không ai xem phải chờ trọn lần gọi đó (đo được 16s)."""
    tickers = sorted({t for _, ts in SECTOR_TICKERS for t in ts} | set(DEFAULT_TICKERS))
    while True:
        try:
            _fetch_and_cache_quotes(tickers)
        except Exception as e:
            print(f"[market-warm] Lỗi giá: {e}")
        try:
            get_market_indices()
        except Exception as e:
            print(f"[market-warm] Lỗi chỉ số: {e}")
        time.sleep(MARKET_WARM_INTERVAL)


def start_market_warmer():
    if os.environ.get("MARKET_WARMER", "1") == "0":
        return
    threading.Thread(target=_market_warm_loop, name="market-warm", daemon=True).start()


def _news_warm_loop():
    """Giữ sẵn tin của nguồn mặc định: lượt tải nguội mất 14-20s trên Render, không có luồng
    này thì người mở trang đầu tiên sau một lúc vắng khách phải chờ trọn lượt đó."""
    while True:
        for category in NEWS_CATEGORIES:
            try:
                get_news(category=category)
            except Exception as e:
                print(f"[news-warm] Lỗi {category}: {e}")
        time.sleep(NEWS_WARM_INTERVAL)


def start_news_warmer():
    if os.environ.get("NEWS_WARMER", "1") == "0":
        return
    threading.Thread(target=_news_warm_loop, name="news-warm", daemon=True).start()


def start_daily_report_scheduler():
    if not (DAILY_REPORT_SCHEDULER_ENABLED and GITHUB_APP_CONFIGURED):
        return
    threading.Thread(target=_daily_report_loop, name="daily-report", daemon=True).start()


def load_daily_reports():
    reports = _load_report_list(DAILY_REPORTS_PATH)[:DAILY_REPORTS_API_LIMIT]
    analyses = _load_report_list(DAILY_ANALYSIS_PATH)[:DAILY_ANALYSIS_API_LIMIT]
    return {"reports": reports, "analyses": analyses,
            "dataSource": _data_source(DAILY_REPORTS_PATH, DAILY_ANALYSIS_PATH)}


def load_weekly_reports():
    items = _load_report_list(WEEKLY_REPORTS_PATH)[:WEEKLY_REPORTS_API_LIMIT]
    return {"weeks": items, "dataSource": _data_source(WEEKLY_REPORTS_PATH)}


MARKET_VIEW_MAX_AGE_DAYS = 4  # bản tin cũ hơn thế thì không coi là "nhận định hiện tại"


def _latest_analysis():
    """Bản tin Claude mới nhất, ưu tiên bản tin (sáng/trưa/chiều)/báo cáo tuần (phân tích doanh
    nghiệp hay tổng kết tháng không phải nhận định thị trường chung); không có thì
    lấy bài mới nhất loại bất kỳ. Không lọc theo tuổi — việc bài cũ được báo bằng
    is_stale_analysis() để web cảnh báo, chứ không để trống."""
    items = sorted(_load_report_list(DAILY_ANALYSIS_PATH),
                   key=lambda a: (a.get("date", ""), a.get("generated_at", "")), reverse=True)
    preferred = [a for a in items if a.get("kind") in (None, "bulletin", "weekly")]
    return (preferred or items or [None])[0]


def is_stale_analysis(a):
    cutoff = (datetime.now(VN_TZ) - timedelta(days=MARKET_VIEW_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    return bool(a) and a.get("date", "") < cutoff


def get_market_view():
    """Tab "Thị trường": nhận định lấy từ bản tin Claude mới nhất (tổng hợp báo cáo
    các CTCK). Không có bản tin gần đây thì dùng tóm tắt báo cáo tự động gần nhất."""
    out = {"analysis": None, "auto": None, "stale": False}
    a = _latest_analysis()
    if a:
        out["analysis"] = {k: a.get(k) for k in (
            "date", "session", "kind", "generated_at", "title", "summary", "key_findings",
            "sections", "action_items", "sources", "origin", "disclaimer")}
        out["stale"] = is_stale_analysis(a)
    r = next(iter(_load_report_list(DAILY_REPORTS_PATH)), None)
    if r:
        out["auto"] = {k: r.get(k) for k in ("date", "session", "generated_at", "title", "summary", "disclaimer")}
    out["dataSource"] = _data_source(DAILY_REPORTS_PATH, DAILY_ANALYSIS_PATH)
    return out


def strip_html(s):
    text = re.sub("<[^<]+?>", "", s or "")
    return html.unescape(text).strip()


_translate_cache = {}  # văn bản gốc -> bản dịch; tin cũ lặp lại mỗi lượt tải nên khỏi dịch lại
TRANSLATE_CACHE_MAX = 2000
TRANSLATE_BATCH = 40           # số đoạn gộp trong 1 lượt gọi
TRANSLATE_BACKOFF = 10 * 60    # giây: nghỉ sau khi lỗi, vì gọi dồn chỉ làm Google chặn IP lâu hơn
_translate_blocked_until = 0
_translate_failing = False
_translate_lock = threading.Lock()  # các nguồn tải song song nhưng gọi dịch lần lượt


def _google_translate(texts):
    """1 lượt gọi endpoint dịch miễn phí của Google cho nhiều đoạn. Ném lỗi nếu không dịch được."""
    req = urllib.request.Request(
        "https://translate.googleapis.com/translate_a/t?client=gtx&sl=auto&tl=vi",
        data=urlencode([("q", t) for t in texts]).encode("utf-8"), headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out = [d[0] if isinstance(d, list) else d for d in data]  # mỗi phần tử: "bản dịch" hoặc ["bản dịch", "en"]
    if len(out) != len(texts) or not all(isinstance(t, str) and t for t in out):
        raise ValueError("Phản hồi dịch không đúng định dạng")
    return out


def translate_many(texts):
    """Dịch danh sách văn bản sang tiếng Việt, đúng thứ tự. Đoạn chưa dịch được là None
    (trình duyệt sẽ tự dịch, xem translateNews trong app.js)."""
    global _translate_blocked_until, _translate_failing
    done = {t: t for t in texts if not t.strip()}
    with _translate_lock:
        done.update((t, _translate_cache[t]) for t in texts if t in _translate_cache)
        todo = [t for t in dict.fromkeys(texts) if t not in done]
        for i in range(0, len(todo), TRANSLATE_BATCH):
            if time.time() < _translate_blocked_until:
                break
            batch = todo[i:i + TRANSLATE_BATCH]
            try:
                translated = dict(zip(batch, _google_translate(batch)))
            except Exception as e:
                _translate_blocked_until = time.time() + TRANSLATE_BACKOFF
                if not _translate_failing:
                    print(f"[translate] Google từ chối hoặc lỗi, trình duyệt sẽ tự dịch: {e!r}", flush=True)
                _translate_failing = True
                break
            if _translate_failing:
                print("[translate] Đã dịch lại được", flush=True)
            _translate_failing = False
            done.update(translated)
            _translate_cache.update(translated)
            while len(_translate_cache) > TRANSLATE_CACHE_MAX:
                del _translate_cache[next(iter(_translate_cache))]
    return [done.get(t) for t in texts]


def _pub_ts(pub_date):
    try:
        return parsedate_to_datetime(pub_date).timestamp()
    except Exception:
        return 0


def _normalize_pub_date(raw):
    """Đưa pubDate của mọi báo về đúng RFC 2822 để server và trình duyệt đọc giống nhau.
    Hai kiểu sai chuẩn đang gặp: Genk ghi múi giờ "+07" (Python hiểu thành 7 PHÚT, tin bị đẩy
    lên sớm ~7 tiếng); Tuổi Trẻ ghi "12/25/2026 7:14:00 AM" theo giờ VN. Không đọc được thì trả ""."""
    text = re.sub(r"\s+", " ", raw or "").strip()
    text = re.sub(r"(:\d{2} [+-]\d{2})$", r"\g<1>00", text)
    try:
        return format_datetime(parsedate_to_datetime(text))
    except Exception:
        pass
    try:  # Atom (The Verge) ghi giờ ISO 8601
        iso = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if iso.tzinfo:
            return format_datetime(iso)
    except ValueError:
        pass
    try:
        return format_datetime(datetime.strptime(text, "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=VN_TZ))
    except ValueError:
        return ""


def _normalize_title(title):
    t = title.lower()
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    t = re.sub(r"\s+", " ", t).strip()
    return t


SAME_STORY_RATIO = 0.55


@functools.lru_cache(maxsize=40_000)
def _title_ratio(a, b):
    """Tốn CPU (hàng nghìn cặp mỗi lượt tải) mà phần lớn tiêu đề lặp lại ở lượt sau, nên nhớ kết quả."""
    return difflib.SequenceMatcher(None, a, b).ratio()


def cluster_news_items(items):
    """Gộp các tin có tiêu đề giống nhau (khả năng cùng 1 sự kiện do nhiều
    nguồn đưa tin) thành 1 nhóm, để hiển thị 1 thẻ kèm trích dẫn từng nguồn."""
    clusters = []  # [{"norm": str, "items": [...]}]
    for it in items:
        norm = _normalize_title(it["title"])
        best_cluster = None
        best_ratio = 0
        for c in clusters:
            ratio = _title_ratio(norm, c["norm"])
            if ratio > best_ratio:
                best_ratio = ratio
                best_cluster = c
        if best_cluster and best_ratio >= SAME_STORY_RATIO:
            best_cluster["items"].append(it)
        else:
            clusters.append({"norm": norm, "items": [it]})

    merged = []
    for c in clusters:
        group = sorted(c["items"], key=lambda x: _pub_ts(x["pubDate"]), reverse=True)
        primary = max(group, key=lambda x: len(x.get("summary", "")))
        merged.append({
            "title": primary["title"],
            "summary": primary["summary"],
            "original": primary.get("original"),  # nguyên văn tiếng nước ngoài, None nếu là tin tiếng Việt
            "untranslated": bool(primary.get("untranslated")),  # máy chủ chưa dịch được
            "pubDate": group[0]["pubDate"],
            # Đếm số BÁO khác nhau, không đếm số bài: 1 báo đăng 2 bài gần giống vẫn là 1 nguồn.
            "sourceCount": len({g["source"] for g in group}),
            "sources": [
                {"source": g["source"], "title": g["title"], "link": g["link"], "pubDate": g["pubDate"]}
                for g in group
            ],
        })
    merged.sort(key=lambda m: _pub_ts(m["pubDate"]), reverse=True)
    return merged


_ATOM = "{http://www.w3.org/2005/Atom}"


def _feed_entries(root):
    """Bài trong feed RSS hoặc Atom → [(tiêu đề, link, ngày thô, mô tả)]."""
    out = [(i.findtext("title"), i.findtext("link"), i.findtext("pubDate"), i.findtext("description"))
           for i in root.findall(".//item")]
    for e in root.findall(f".//{_ATOM}entry"):
        links = e.findall(f"{_ATOM}link")
        link = next((x for x in links if x.get("rel", "alternate") == "alternate"), None)
        out.append((e.findtext(f"{_ATOM}title"), link.get("href") if link is not None else "",
                    e.findtext(f"{_ATOM}published") or e.findtext(f"{_ATOM}updated"),
                    e.findtext(f"{_ATOM}summary") or e.findtext(f"{_ATOM}content")))
    return out


# Nguồn tổng hợp có "aiFilter": true trong sources.json chỉ giữ bài nhắc tới AI. "AI" phải viết hoa
# vì "ai" thường là đại từ tiếng Việt.
_AI_RE = re.compile(
    r"\bA\.?I\b|(?i:trí tuệ nhân tạo|học máy|artificial intelligence|machine learning|\bLLMs?\b|chatbot"
    r"|OpenAI|ChatGPT|\bGPT-?\d|Anthropic|\bClaude\b|\bGemini\b|DeepMind|DeepSeek|\bCopilot\b|\bGrok\b|Nvidia)")


def _fetch_source_items(src, user_source=False):
    """Lấy tin từ 1 nguồn RSS. Chạy trong thread pool của get_news() nên các
    nguồn được tải song song thay vì tuần tự - quan trọng vì với 10+ nguồn,
    tải tuần tự (mỗi nguồn timeout tối đa 8s) có thể cộng dồn tới cả phút,
    dễ vượt quá thời gian chờ của trình duyệt/Render khi cache hết hạn."""
    source = src.get("name", "")
    url = src.get("url", "")
    is_foreign = src.get("lang", "vi") != "vi"
    # Nguồn tiếng nước ngoài cần dịch từng bài -> giới hạn số bài để tránh
    # quá nhiều lượt gọi API dịch miễn phí, làm chậm lần làm mới tin tức.
    limit = 6 if is_foreign else 12
    items = []
    try:
        raw = fetch_feed_url(url, timeout=8, user_source=user_source)
        root = ET.fromstring(raw)
        parsed = []
        entries = _feed_entries(root)
        for raw_title, raw_link, raw_pub, raw_desc in entries:
            if len(parsed) >= limit:
                break
            title = html.unescape((raw_title or "").strip())
            link = (raw_link or "").strip()
            pub = _normalize_pub_date(raw_pub)
            desc = strip_html(raw_desc or "")[:220]
            if src.get("aiFilter") and not _AI_RE.search(f"{title} {desc}"):
                continue
            if title:
                parsed.append({"source": source, "title": title, "link": link, "pubDate": pub, "summary": desc})

        if not parsed and entries and src.get("aiFilter"):
            return items, None  # nguồn vẫn sống, chỉ là chưa có bài nào về AI

        if not parsed:
            # 24hMoney trả RSS hợp lệ nhưng rỗng (25/12/2026) mà không ai biết — báo ra như nguồn lỗi.
            return items, {"source": source, "error": "Nguồn không trả về bài nào"}

        if is_foreign and parsed:
            translated = translate_many([p["title"] for p in parsed] + [p["summary"] for p in parsed])
            for p, title, summary in zip(parsed, translated, translated[len(parsed):]):
                if title is None or summary is None:
                    p["untranslated"] = True  # giữ nguyên văn, trình duyệt tự dịch
                    continue
                if title != p["title"]:
                    p["original"] = {"title": p["title"], "summary": p["summary"]}
                p["title"], p["summary"] = title, summary

        items = parsed
        return items, None
    except Exception as e:
        return items, {"source": source, "error": str(e)}


def get_news(sources=None, category="stock", user_source=False):
    if sources is None:
        sources, _ = load_sources()
    sources = [s for s in sources if _source_category(s) == category]
    # Khoá gồm cả tên và ngôn ngữ: chỉ theo URL thì nguồn riêng trùng URL mặc định nhưng
    # đặt tên/ngôn ngữ khác sẽ ghi vào mục cache chung của khách và báo cáo ngày.
    key = (category, tuple(sorted(
        (s["url"], s.get("name", ""), s.get("lang", "vi"), bool(s.get("aiFilter"))) for s in sources)))

    cached = _news_cache.get(key)
    if cached and time.time() < cached["expires"]:
        return cached["data"]

    # refreshHotNews() và refreshLiveNews() ở client cùng gọi /api/news cho
    # cùng category gần như đồng thời - khoá theo key để mỗi lúc chỉ có 1 lượt
    # tải + dịch cho 1 tập nguồn. Khoá nằm ở bảng RIÊNG (_news_fetch_locks),
    # không nằm trong mục cache: xoá/đẩy mục cache ra không làm mất khoá của lượt đang
    # tải, nên không thể ép nhiều lượt tải + dịch lại cùng lúc cho 1 key.
    with _news_cache_meta_lock:
        fetch_lock = _news_fetch_locks.setdefault(key, threading.Lock())

    # Hết hạn chưa lâu: trả ngay bản đang có, tải bản mới ở nền. Đang có lượt tải
    # khác (không lấy được khoá) thì chỉ cần trả bản cũ.
    if cached and time.time() - cached["ts"] < NEWS_STALE_TTL:
        if fetch_lock.acquire(blocking=False):
            def refresh():
                try:
                    _fetch_news(key, sources, user_source)
                except Exception as e:
                    print(f"[news] Lỗi tải nền: {e}")
                finally:
                    fetch_lock.release()
            try:
                threading.Thread(target=refresh, name="news-refresh", daemon=True).start()
            except Exception:
                fetch_lock.release()
        return cached["data"]

    with fetch_lock:
        cached = _news_cache.get(key)
        if cached and time.time() < cached["expires"]:
            return cached["data"]
        return _fetch_news(key, sources, user_source)


_news_failed_sources = {}  # category -> {tên nguồn: lỗi} của lượt tải nguồn mặc định gần nhất


def _fetch_news(key, sources, user_source):
    """Tải + gộp tin rồi ghi cache. Nơi gọi phải đang giữ khoá của key."""
    items = []
    errors = []
    if sources:
        fetch_one = lambda src: _fetch_source_items(src, user_source=user_source)
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            for src_items, err in pool.map(fetch_one, sources):
                items.extend(src_items)
                if err:
                    errors.append(err)

    # Chỉ ghi nhật ký khi danh sách nguồn lỗi thay đổi, tránh lặp lại mỗi phút.
    failed = {e["source"]: e["error"] for e in errors}
    if not user_source and failed != _news_failed_sources.get(key[0], {}):
        print(f"[news] Nguồn lỗi ({key[0]}): {failed or 'đã hết'}", flush=True)
        _news_failed_sources[key[0]] = failed

    merged = cluster_news_items(items)
    data = {"items": merged, "errors": errors}
    ts = now = time.time()
    ttl = NEWS_CACHE_TTL
    if errors and not merged:
        # Lượt tải hỏng toàn bộ chỉ cache ngắn, và giữ lại tin cũ còn dùng được (ts cũ, để
        # vẫn hết hạn đúng NEWS_STALE_TTL) thay vì làm trống tin của mọi người.
        ttl = NEWS_ERROR_CACHE_TTL
        old = _news_cache.get(key)
        if old and old["data"]["items"] and now - old["ts"] < NEWS_STALE_TTL:
            data, ts = old["data"], old["ts"]
    with _news_cache_meta_lock:
        _news_cache[key] = {"data": data, "ts": ts, "expires": now + ttl}
        if len(_news_cache) > 30:
            oldest = min((k for k in _news_cache if k != key), key=lambda k: _news_cache[k]["ts"])
            del _news_cache[oldest]
            lock = _news_fetch_locks.get(oldest)
            if lock is not None and not lock.locked():
                del _news_fetch_locks[oldest]
    return data


# ===================== Bài X của lãnh đạo, kỹ sư AI =====================
# Không dùng X API (tính phí). Tác vụ định kỳ chỉ ghi ĐƯỜNG DẪN bài vào ai_x_posts.json
# (scripts/add_ai_posts.py); nội dung và tác giả luôn lấy từ oEmbed miễn phí của X, nên
# file dữ liệu không thể gán lời cho người không nói. Xem .claude/docs/ai_news.md.
AI_X_POSTS_PATH = "ai_x_posts.json"
AI_X_POSTS_SHOWN = 10
AI_X_POSTS_MAX_AGE_DAYS = 30
AI_X_TTL = 15 * 60       # giây: danh sách hiển thị
AI_X_EMBED_TTL = 86400   # giây: đọc lại mỗi bài, để bài đã bị xoá trên X cũng biến mất ở đây
AI_X_ACCOUNTS = {        # tên tài khoản viết thường -> vai trò hiển thị
    "sama": "CEO OpenAI",
    "gdb": "Đồng sáng lập OpenAI",
    "darioamodei": "CEO Anthropic",
    "demishassabis": "Chủ tịch Google DeepMind",
    "satyanadella": "CEO Microsoft",
    "sundarpichai": "CEO Google",
    "mustafasuleyman": "CEO Microsoft AI",
    "elonmusk": "Nhà sáng lập xAI",
    "karpathy": "Nhà nghiên cứu, Anthropic",
    "ylecun": "Chủ tịch AMI Labs",
    "jeffdean": "Nhà khoa học máy tính, DiscoLoop",
    "andrewyng": "Nhà sáng lập DeepLearning.AI",
}
_X_URL_RE = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/(\w{1,15})/status/(\d{15,20})(?:[/?#].*)?")
_ai_x_embeds = {}  # id bài -> (dữ liệu | None nếu không dùng được, thời điểm đọc)
_ai_x_cache = {"data": [], "expires": 0}
_ai_x_lock = threading.Lock()


def parse_x_url(url):
    """(tên tài khoản, id bài) nếu là bài của tài khoản được theo dõi, ngược lại None."""
    m = _X_URL_RE.fullmatch(str(url or "").strip())
    return (m[1], m[2]) if m and m[1].lower() in AI_X_ACCOUNTS else None


def x_post_time(post_id):
    """Thời điểm đăng nằm sẵn trong id bài (snowflake)."""
    return datetime.fromtimestamp(((int(post_id) >> 22) + 1288834974657) / 1000, timezone.utc)


def fetch_x_post(handle, post_id):
    """Đọc 1 bài qua oEmbed. None nếu bài không còn, không có chữ, hoặc không phải của tài
    khoản được theo dõi (oEmbed bỏ qua tên trong URL nên phải kiểm tra author_url)."""
    params = urlencode({"url": f"https://x.com/{handle}/status/{post_id}", "omit_script": 1, "dnt": 1})
    try:
        data = json.loads(fetch_url(f"https://publish.x.com/oembed?{params}", timeout=6))
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise
    author = urlparse(data.get("author_url") or "").path.strip("/")
    if author.lower() not in AI_X_ACCOUNTS:
        return None
    body = re.search(r"<p[^>]*>(.*?)</p>", data.get("html") or "", re.S)
    text = re.sub(r"<br\s*/?>", "\n", body[1] if body else "")
    text = re.sub(r"(https://t\.co/|pic\.twitter\.com/)\w+", "", strip_html(text)).strip()
    if not text:
        return None
    return {"handle": author, "name": data.get("author_name") or author, "role": AI_X_ACCOUNTS[author.lower()],
            "text": text, "url": f"https://x.com/{author}/status/{post_id}",
            "date": x_post_time(post_id).isoformat()}


def _x_post_cached(ref):
    handle, post_id = ref
    cached = _ai_x_embeds.get(post_id)
    if cached and time.time() - cached[1] < AI_X_EMBED_TTL:
        return cached[0]
    try:
        post = fetch_x_post(handle, post_id)
    except Exception as e:
        print(f"[ai-x] Không đọc được bài {post_id}: {e}")
        return cached[0] if cached else None
    _ai_x_embeds[post_id] = (post, time.time())
    return post


def load_ai_posts():
    if time.time() < _ai_x_cache["expires"]:
        return _ai_x_cache["data"]
    with _ai_x_lock:
        if time.time() < _ai_x_cache["expires"]:
            return _ai_x_cache["data"]
        cutoff = datetime.now(timezone.utc) - timedelta(days=AI_X_POSTS_MAX_AGE_DAYS)
        refs = {}
        for item in _load_report_list(AI_X_POSTS_PATH):
            ref = parse_x_url(item.get("url") if isinstance(item, dict) else None)
            if ref and x_post_time(ref[1]) >= cutoff:
                refs[ref[1]] = ref
        newest = sorted(refs.values(), key=lambda r: int(r[1]), reverse=True)[:AI_X_POSTS_SHOWN + 5]
        with ThreadPoolExecutor(max_workers=5) as pool:
            posts = [p for p in pool.map(_x_post_cached, newest) if p][:AI_X_POSTS_SHOWN]
        # Nguyên văn giữ ở "text"; bản dịch máy để riêng. None: chưa dịch được, trình duyệt tự dịch.
        translated = translate_many([p["text"] for p in posts])
        posts = [{**p, "textVi": "" if vi == p["text"] else vi} for p, vi in zip(posts, translated)]
        for old in set(_ai_x_embeds) - {r[1] for r in newest}:
            del _ai_x_embeds[old]
        # Có bài mà không đọc được bài nào (X lỗi): thử lại sớm, giữ bản đang có.
        failed = bool(newest) and not posts
        untranslated = any(p["textVi"] is None for p in posts)  # thử lại sớm
        if not failed:
            _ai_x_cache["data"] = posts
        _ai_x_cache["expires"] = time.time() + (60 if failed or untranslated else AI_X_TTL)
        return _ai_x_cache["data"]


def _compute_app_version():
    """Mã phiên bản giao diện = băm nội dung public/ lúc server khởi động. Đổi bất
    kỳ file giao diện nào rồi deploy là mã đổi → app trên điện thoại (PWA) tự
    nhận ra qua /api/version và tải lại, không cần cài lại app. Sửa riêng
    server.py thì mã không đổi, không bắt người dùng tải lại vô ích."""
    h = hashlib.sha1()
    for root, dirs, files in os.walk(PUBLIC_DIR):
        dirs.sort()
        for name in sorted(files):
            fp = os.path.join(root, name)
            h.update(os.path.relpath(fp, PUBLIC_DIR).encode())
            with open(fp, "rb") as f:
                h.update(f.read())
    return h.hexdigest()[:12]


APP_VERSION = _compute_app_version()

# HTML/JS/CSS/manifest/sw.js: luôn hỏi lại server (no-cache) để không kẹt bản cũ
# trong cache HTTP của trình duyệt điện thoại; ảnh icon thì cho cache 1 ngày.
NO_CACHE_EXTS = {".html", ".css", ".js", ".webmanifest"}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".png": "image/png",
}


CSP_HEADER = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self' https://translate.googleapis.com; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)


class Handler(BaseHTTPRequestHandler):
    # Kết nối gửi request quá chậm/treo bị cắt sau 30 giây, không giữ luồng mãi.
    timeout = 30

    # timeout ở trên chỉ tính cho TỪNG lần nhận dữ liệu: client gửi nhỏ giọt 1 byte/20s
    # (slowloris) vẫn giữ luồng vô hạn. Thêm hạn chót TỔNG cho phần đọc dòng lệnh + header
    # (watchdog đóng kết nối) và cho phần đọc body (_read_json_body).
    def setup(self):
        super().setup()
        self._header_watchdog = threading.Timer(REQUEST_HEADER_DEADLINE, self._abort_connection)
        self._header_watchdog.daemon = True
        self._header_watchdog.start()

    def _abort_connection(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def parse_request(self):
        ok = super().parse_request()
        self._header_watchdog.cancel()  # đã đọc xong header, phần xử lý không bị cắt
        return ok

    def finish(self):
        self._header_watchdog.cancel()
        super().finish()

    def end_headers(self):
        # Header bảo mật cho MỌI phản hồi (JSON, file tĩnh, redirect):
        # - chống nhúng trang vào iframe của site khác (clickjacking — lừa bấm nút xoá
        #   tài khoản trong trang quản trị). CSP chỉ đặt frame-ancestors để không chặn
        #   script/style hiện có.
        # - nosniff: trình duyệt không đoán lại kiểu file.
        # - CSP đầy đủ (từ 28/11/2026): chỉ chạy script từ chính web, không script nội
        #   dòng, không tải gì từ site khác -> lỡ có lỗi XSS thì mã chèn vào cũng không
        #   chạy/không gửi dữ liệu ra ngoài được. Web không dùng CDN, font hay ảnh ngoài;
        #   thêm nguồn ngoài nào thì phải mở thêm ở đây. style 'unsafe-inline' vì app.js
        #   có vài thuộc tính style="" trong HTML sinh ra.
        # - HSTS (chỉ trên Render): luôn dùng HTTPS.
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        if os.environ.get("PORT"):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()

    def _send_json(self, obj, status=200, set_cookie=None, personal=False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        if personal:
            # Báo service worker không lưu offline phản hồi gắn với tài khoản (public/sw.js).
            self.send_header("X-Personal", "1")
            self.send_header("Vary", "Cookie")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def _send_server_error(self, e, status=502):
        """Lỗi nội bộ (GitHub API, VPS, mạng...): ghi chi tiết vào log Render, trình
        duyệt chỉ nhận câu chung — không lộ tên repo, đường dẫn, thông báo của API."""
        if isinstance(e, ValueError) and str(e) == "SESSION_REVOKED":
            # Phiên bị thu hồi (đăng xuất / liên kết Google) trong lúc request đang chạy.
            self._send_json({"ok": False, "error": "Phiên đăng nhập đã hết hiệu lực, vui lòng đăng nhập lại"},
                            401, set_cookie=self._clear_cookie_header())
            return
        print(f"[lỗi] {self.command} {urlparse(self.path).path}: {type(e).__name__}: {e}", flush=True)
        self._send_json({"ok": False, "error": "Máy chủ đang gặp lỗi, vui lòng thử lại sau"}, status)

    def _session_cookie_header(self, token, max_age=SESSION_MAX_AGE):
        secure = " Secure;" if os.environ.get("PORT") else ""
        return f"session={token}; Path=/; HttpOnly;{secure} Max-Age={max_age}; SameSite=Lax"

    def _clear_cookie_header(self):
        return "session=; Path=/; HttpOnly; Max-Age=0; SameSite=Lax"

    def _client_ip(self):
        # KHÔNG lấy phần tử đầu của X-Forwarded-For: người gửi tự điền được, đổi mỗi
        # lần là lách giới hạn đăng nhập sai (đã thử trên Render 11/2026). Ưu tiên
        # header do proxy (Cloudflare trước Render) tự ghi đè; không có thì lấy phần tử
        # proxy gần nhất nối vào cuối X-Forwarded-For.
        # CF-Connecting-IP chỉ đáng tin khi request thật sự đi qua Cloudflare, tức hop do
        # Render nối vào cuối X-Forwarded-For là IP thuộc dải Cloudflare. Nếu không, header
        # này là do client tự gửi (lách giới hạn theo IP) -> bỏ qua. True-Client-IP không dùng.
        # Đọc X-Forwarded-For từ PHẢI sang trái (phần proxy tin cậy nối vào), bỏ qua IP nội
        # bộ của Render; IP công khai đầu tiên gặp được là hop ngay trước hạ tầng Render.
        xff = [p.strip() for p in (self.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
        kinds = ",".join(_ip_kind(x) for x in xff)
        cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
        for hop in reversed(xff):
            if _ip_kind(hop) == "private":
                continue
            if _is_cloudflare_ip(hop) and _valid_ip(cf_ip):
                _log_ip_source_once("CF-Connecting-IP", kinds)
                return cf_ip
            if _valid_ip(hop):
                _log_ip_source_once("X-Forwarded-For (hop công khai gần nhất)", kinds)
                return hop
            break
        if xff:
            _log_ip_source_once("X-Forwarded-For[-1]", kinds)
            return xff[-1]
        _log_ip_source_once("socket", "")
        return self.client_address[0]

    def _current_user(self):
        cookie_header = self.headers.get("Cookie")
        if not cookie_header:
            return None
        c = SimpleCookie()
        try:
            c.load(cookie_header)
        except Exception:
            return None
        if "session" not in c:
            return None
        payload = verify_session_token(c["session"].value)
        if not payload or not payload.get("uid"):
            return None
        try:
            user = find_user_by_id(payload["uid"])
        except Exception:
            return None
        if not user or int(payload.get("sv") or 0) != int(user.get("session_version") or 0):
            return None  # phiên đã bị thu hồi (đăng xuất ở thiết bị khác)
        return user

    def _require_admin(self):
        """Trả về user hiện tại nếu là admin, ngược lại tự gửi lỗi 401/403 và
        trả về None — caller chỉ cần `if not user: return`."""
        user = self._current_user()
        if not user:
            self._send_json({"ok": False, "error": "Cần đăng nhập"}, 401)
            return None
        if not _is_admin(user):
            self._send_json({"ok": False, "error": "Yêu cầu quyền admin"}, 403)
            return None
        return user

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/version":
            self._send_json({"ok": True, "version": APP_VERSION})
            return

        if parsed.path == "/api/quotes":
            # Route ẩn danh, mỗi mã chưa có trong cache là 1 lần gọi VPS ~9s: giới hạn theo IP.
            # Client tự làm mới vài lần/phút nên 60 lần/phút vẫn dư cho nhiều tab.
            if not _check_rate_limit("quotes", self._client_ip(), QUOTES_RATE_LIMIT, 60):
                self._send_json({"ok": False, "error": "Quá nhiều yêu cầu, thử lại sau"}, 429)
                return
            qs = parse_qs(parsed.query)
            raw_tickers = qs.get("tickers", [",".join(DEFAULT_TICKERS)])[0]
            # Lọc mã hợp lệ và giới hạn số lượng: mỗi mã lạ là 1 lần gọi VPS + 1 mục cache
            # trong RAM, không chặn thì 1 request dài là đủ làm chậm/đầy bộ nhớ server.
            tickers = list(dict.fromkeys(
                t for t in (x.strip().upper() for x in raw_tickers.split(","))
                if re.fullmatch(r"[A-Z0-9]{2,10}", t)
            ))[:MAX_QUOTE_TICKERS]
            if not tickers:
                tickers = DEFAULT_TICKERS
            try:
                data = get_quotes(tickers)
                # Có phiên đăng nhập thì URL chứa danh mục của tài khoản: X-Personal để
                # service worker không lưu vào cache (người sau trên cùng máy đọc được).
                has_session = "session=" in (self.headers.get("Cookie") or "")
                self._send_json({"ok": True, "data": data, "ts": time.time()}, personal=has_session)
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/indices":
            try:
                data = get_market_indices()
                self._send_json({"ok": True, "data": data, "ts": time.time()})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/news":
            try:
                qs = parse_qs(parsed.query)
                category = qs.get("category", ["stock"])[0]
                if category not in NEWS_CATEGORIES:
                    category = "stock"
                user = self._current_user()
                sources = _with_default_ai(user["sources"]) if user else None
                # Chỉ dùng nhóm suất "nguồn của user" khi tập nguồn khác danh sách mặc định;
                # user giữ nguồn mặc định dùng chung key (và nhóm suất) với khách ẩn danh.
                user_source = False
                if user:
                    default_sources, _ = load_sources()
                    urls = lambda items: sorted(s.get("url", "") for s in items if _source_category(s) == category)
                    user_source = urls(sources) != urls(default_sources)
                data = get_news(sources, category, user_source=user_source)
                self._send_json({"ok": True, "data": data["items"], "errors": data["errors"]}, personal=bool(user))
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/sources":
            try:
                user = self._current_user()
                if user:
                    self._send_json({"ok": True, "data": _with_default_ai(user.get("sources")), "personal": True}, personal=True)
                else:
                    data, _ = load_sources()
                    self._send_json({"ok": True, "data": data, "personal": False})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/watchlist":
            try:
                user = self._current_user()
                if user:
                    self._send_json({"ok": True, "data": user.get("watchlist") or [], "personal": True}, personal=True)
                else:
                    self._send_json({"ok": True, "data": None, "personal": False})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/auth/me":
            try:
                user = self._current_user()
                self._send_json({"ok": True, "data": _public_user(user)})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/auth/google/login":
            if not GOOGLE_CLIENT_ID:
                self._send_json({"ok": False, "error": "Server chưa cấu hình đăng nhập Google"}, 500)
                return
            redirect_uri = google_oauth_redirect_uri(self)
            state = secrets.token_urlsafe(16)
            params = urlencode({
                "client_id": GOOGLE_CLIENT_ID,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "prompt": "select_account",
            })
            self.send_response(302)
            self.send_header("Location", f"https://accounts.google.com/o/oauth2/v2/auth?{params}")
            self.send_header(
                "Set-Cookie", f"oauth_state={state}; Path=/; HttpOnly; Max-Age=600; SameSite=Lax"
            )
            self.end_headers()
            return

        if parsed.path == "/auth/google/callback":
            self._handle_google_callback(parsed)
            return

        if parsed.path == "/api/sector-analysis":
            try:
                self._send_json({"ok": True, "data": get_live_sectors()})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/daily-reports":
            try:
                self._send_json({"ok": True, "data": load_daily_reports()})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/weekly-reports":
            try:
                self._send_json({"ok": True, "data": load_weekly_reports()})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/ai-posts":
            try:
                self._send_json({"ok": True, "data": load_ai_posts()})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/market-overview":
            try:
                self._send_json({"ok": True, "data": get_market_view()})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/admin/users":
            if not self._require_admin():
                return
            try:
                users = [_admin_user_view(u) for u in list_all_users()]
                self._send_json({"ok": True, "data": users})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/admin/sources":
            if not self._require_admin():
                return
            try:
                data, _ = load_sources(force=True)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_server_error(e)
            return

        self.serve_static(parsed.path)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length < 0 or length > MAX_JSON_BODY:
            # Mọi API chỉ nhận JSON vài trăm byte; không đọc cả body khổng lồ vào RAM.
            raise ValueError("Dữ liệu gửi lên quá lớn")
        # Đọc từng phần với hạn chót tổng, thay vì rfile.read(length) chờ đủ byte vô hạn.
        deadline = time.monotonic() + REQUEST_BODY_DEADLINE
        parts, got = [], 0
        while got < length:
            if time.monotonic() > deadline:
                raise ValueError("Gửi dữ liệu quá chậm")
            chunk = self.rfile.read1(length - got)
            if not chunk:
                break
            parts.append(chunk)
            got += len(chunk)
        raw = b"".join(parts)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            # Mọi API nhận object; gửi [] hay "x" trước đây làm body.get() văng lỗi.
            raise ValueError("Body phải là JSON object")
        return data

    def _reject_cross_site(self, require_json=False):
        """Chống CSRF (kể cả login CSRF): từ chối request ghi do trang web KHÁC gửi tới.
        Trình duyệt hiện đại gửi Sec-Fetch-Site; form chéo trang có giá trị "cross-site".
        require_json: thêm điều kiện Content-Type application/json — form HTML chéo trang
        không đặt được kiểu này nếu không qua preflight CORS (server không cho phép)."""
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            self._send_json({"ok": False, "error": "Yêu cầu từ trang khác bị từ chối"}, 403)
            return True
        if require_json:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"ok": False, "error": "Cần gửi dữ liệu dạng JSON"}, 415)
                return True
        return False

    def do_POST(self):
        parsed = urlparse(self.path)
        # /api/ingest/analysis là máy gọi máy (có mã Bearer), không đi qua trình duyệt.
        if parsed.path != "/api/ingest/analysis" and self._reject_cross_site(
                require_json=parsed.path in ("/api/auth/login", "/api/auth/register", "/api/auth/password")):
            return

        if parsed.path == "/api/sources":
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            name = (body.get("name") or "").strip()
            url = (body.get("url") or "").strip()
            lang = "en" if body.get("foreign") else "vi"
            category = body.get("category") if body.get("category") in NEWS_CATEGORIES else "stock"
            if not name or not url:
                self._send_json({"ok": False, "error": "Cần nhập cả tên nguồn và URL"}, 400)
                return
            if len(name) > MAX_SOURCE_NAME_LEN or len(url) > MAX_SOURCE_URL_LEN:
                self._send_json({"ok": False, "error": f"Tên nguồn tối đa {MAX_SOURCE_NAME_LEN} ký tự, URL tối đa {MAX_SOURCE_URL_LEN} ký tự"}, 400)
                return
            # Khách chưa đăng nhập KHÔNG được sửa sources.json (danh sách mặc định của cả web):
            # trước 11/2026 route này cho khách thêm/xoá nguồn chung — ai cũng chèn được nguồn
            # rác hoặc xoá hết tin của mọi khách. Danh sách chung chỉ sửa qua /api/admin/sources.
            user = self._current_user()
            if not user:
                self._send_json({"ok": False, "error": "Cần đăng nhập để thêm nguồn tin riêng"}, 401)
                return
            # Kiểm tra giới hạn TRƯỚC khi tải feed (tải + parse tới 5 MB là việc nặng).
            if not _check_rate_limit("add_source", user["id"], 20, 3600):
                self._send_json({"ok": False, "error": "Thêm nguồn quá nhiều lần, thử lại sau"}, 429)
                return
            existing = _with_default_ai(user.get("sources"))
            if any(s.get("name", "").lower() == name.lower() for s in existing):
                self._send_json({"ok": False, "error": "Tên nguồn này đã tồn tại"}, 400)
                return
            if len([s for s in existing if _source_category(s) == category]) >= MAX_SOURCES:
                self._send_json({"ok": False, "error": f"Chỉ cho phép tối đa {MAX_SOURCES} nguồn"}, 400)
                return
            try:
                validate_feed(url, user_source=True)
            except Exception as e:
                self._send_json({"ok": False, "error": f"Không lấy được RSS từ URL này: {e}"}, 400)
                return
            try:
                new_sources = add_user_source(user["id"], name, url, lang, category, expected_sv=int(user.get("session_version") or 0))
                # Không xoá cache tin: key cache = tập URL nguồn, đổi nguồn thì tự ra key mới.
                # Trước đây clear() toàn bộ cho phép mọi user xoá cache tin của cả web.
                self._send_json({"ok": True, "data": new_sources})
            except ValueError as e:
                if str(e) == "DUP":
                    self._send_json({"ok": False, "error": "Tên nguồn này đã tồn tại"}, 400)
                elif str(e) == "MAX":
                    self._send_json({"ok": False, "error": f"Chỉ cho phép tối đa {MAX_SOURCES} nguồn"}, 400)
                else:
                    self._send_server_error(e, 400)
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/sources/reset":
            user = self._current_user()
            if not user:
                self._send_json({"ok": False, "error": "Cần đăng nhập"}, 401)
                return
            if not _account_write_allowed(user):
                self._send_json({"ok": False, "error": "Thao tác quá nhiều lần, thử lại sau"}, 429)
                return
            try:
                new_sources = reset_user_sources(user["id"], expected_sv=int(user.get("session_version") or 0))
                # Không xoá cache tin: key cache = tập URL nguồn, đổi nguồn thì tự ra key mới.
                # Trước đây clear() toàn bộ cho phép mọi user xoá cache tin của cả web.
                self._send_json({"ok": True, "data": new_sources})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/admin/sources":
            if not self._require_admin():
                return
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            name = (body.get("name") or "").strip()
            url = (body.get("url") or "").strip()
            lang = "en" if body.get("foreign") else "vi"
            category = body.get("category") if body.get("category") in NEWS_CATEGORIES else "stock"
            if not name or not url:
                self._send_json({"ok": False, "error": "Cần nhập cả tên nguồn và URL"}, 400)
                return
            if len(name) > MAX_SOURCE_NAME_LEN or len(url) > MAX_SOURCE_URL_LEN:
                self._send_json({"ok": False, "error": f"Tên nguồn tối đa {MAX_SOURCE_NAME_LEN} ký tự, URL tối đa {MAX_SOURCE_URL_LEN} ký tự"}, 400)
                return
            try:
                validate_feed(url)
            except Exception as e:
                self._send_json({"ok": False, "error": f"Không lấy được RSS từ URL này: {e}"}, 400)
                return
            try:
                new_sources = add_source_entry(name, url, lang, category)
                _news_cache.clear()
                self._send_json({"ok": True, "data": new_sources})
            except ValueError as e:
                if str(e) == "DUP":
                    self._send_json({"ok": False, "error": "Tên nguồn này đã tồn tại"}, 400)
                elif str(e) == "MAX":
                    self._send_json({"ok": False, "error": f"Chỉ cho phép tối đa {MAX_SOURCES} nguồn"}, 400)
                else:
                    self._send_server_error(e, 400)
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/ingest/analysis":
            # Xem chú thích ở INGEST_TOKEN. Sai mã quá nhiều lần thì chặn theo IP.
            if not INGEST_TOKEN:
                self._send_json({"ok": False, "error": "Server chưa cấu hình INGEST_TOKEN"}, 503)
                return
            # Proxy "Thông tin bí mật cho mạng" của môi trường cloud gắn header Authorization,
            # nhưng không chắc đúng dạng "Bearer <mã>" (đã gặp 11/2026) — nhận cả "bearer <mã>",
            # "Bearer<mã>" hoặc chỉ "<mã>".
            # Chặn TRƯỚC khi so mã: trước 12/2026 giới hạn chỉ đổi 401 thành 429 sau khi đã so,
            # nên lần đoán đúng vẫn lọt dù IP đã vượt giới hạn.
            if _rate_limit_exceeded("ingest", self._client_ip(), INGEST_FAIL_LIMIT, INGEST_FAIL_WINDOW):
                self._send_json({"ok": False, "error": "Sai mã quá nhiều lần"}, 429)
                return
            auth = (self.headers.get("Authorization") or "").strip()
            m = re.match(r"(?i)bearer\s*", auth)
            given = (auth[m.end():] if m else auth).strip()
            expected = INGEST_TOKEN.strip()
            if not given or not hmac.compare_digest(given.encode(), expected.encode()):
                # Chẩn đoán (không ghi giá trị mã): dạng header và độ dài.
                print(f"[ingest] 401: Authorization={'có' if auth else 'không'}, "
                      f"tiền tố bearer={'có' if m else 'không'}, dài header={len(auth)}, "
                      f"dài mã gửi={len(given)}, dài mã server={len(expected)}", flush=True)
                if not _check_rate_limit("ingest", self._client_ip(), INGEST_FAIL_LIMIT, INGEST_FAIL_WINDOW):
                    self._send_json({"ok": False, "error": "Sai mã quá nhiều lần"}, 429)
                    return
                self._send_json({"ok": False, "error": "Sai hoặc thiếu mã xác thực"}, 401)
                return
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            dry_run = bool(body.pop("dry_run", False)) if isinstance(body, dict) else False
            try:
                entry = validate_analysis_entry(body)
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
                return
            if dry_run:
                self._send_json({"ok": True, "dry_run": True, "date": entry["date"],
                                 "session": entry.get("session"), "kind": entry.get("kind")})
                return
            try:
                result = add_analysis_entry(entry)
                print(f"[ingest] Đã ghi bài {entry['date']} {entry.get('kind')} {entry.get('session')}", flush=True)
                self._send_json({"ok": True, "date": entry["date"], "session": entry.get("session"),
                                 "kind": entry.get("kind"), **result})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/admin/daily-report/generate":
            if not self._require_admin():
                return
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            session = body.get("session")
            if session not in ("morning", "afternoon"):
                session = "afternoon" if datetime.now(VN_TZ).hour >= 16 else "morning"
            try:
                with _daily_report_lock:
                    report = generate_daily_report(session)
                self._send_json({"ok": True, "data": report})
            except NoNewSession as e:
                self._send_json({"ok": False, "error": str(e)}, 409)
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/watchlist":
            user = self._current_user()
            if not user:
                self._send_json({"ok": False, "error": "Cần đăng nhập để lưu danh mục riêng"}, 401)
                return
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            ticker = (body.get("ticker") or "").strip().upper()
            if not ticker:
                self._send_json({"ok": False, "error": "Thiếu mã cổ phiếu"}, 400)
                return
            if not re.fullmatch(r"[A-Z0-9]{2,10}", ticker):
                self._send_json({"ok": False, "error": "Mã cổ phiếu không hợp lệ"}, 400)
                return
            if ticker in (user.get("watchlist") or []):
                # Đã có: không ghi (mỗi lần ghi là 1 commit GitHub).
                self._send_json({"ok": True, "data": user.get("watchlist") or []})
                return
            if len(user.get("watchlist") or []) >= MAX_WATCHLIST:
                self._send_json({"ok": False, "error": f"Danh mục tối đa {MAX_WATCHLIST} mã"}, 400)
                return
            if not _account_write_allowed(user):
                self._send_json({"ok": False, "error": "Thao tác quá nhiều lần, thử lại sau"}, 429)
                return
            try:
                new_list = add_user_ticker(user["id"], ticker, expected_sv=int(user.get("session_version") or 0))
                self._send_json({"ok": True, "data": new_list})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/auth/register":
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            if not _check_register_rate_limit(self._client_ip()):
                self._send_json({"ok": False, "error": "Tạo quá nhiều tài khoản, vui lòng thử lại sau"}, 429)
                return
            email = (body.get("email") or "").strip().lower()
            password = body.get("password") or ""
            name = (body.get("name") or "").strip()[:80]
            if not email or "@" not in email or len(email) > 254:
                self._send_json({"ok": False, "error": "Email không hợp lệ"}, 400)
                return
            try:
                user = create_local_user(email, password, name)
                token = create_session_token(user)
                self._send_json(
                    {"ok": True, "data": _public_user(user)},
                    set_cookie=self._session_cookie_header(token),
                )
            except ValueError as e:
                if str(e) == "EMAIL_EXISTS":
                    self._send_json({"ok": False, "error": "Email này đã được đăng ký"}, 400)
                elif str(e) == "WEAK_PASSWORD":
                    self._send_json({"ok": False, "error": f"Mật khẩu cần từ {MIN_PASSWORD_LEN} đến {MAX_PASSWORD_LEN} ký tự"}, 400)
                else:
                    self._send_server_error(e, 400)
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/auth/login":
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            if not _check_login_rate_limit(self._client_ip()):
                self._send_json(
                    {"ok": False, "error": "Quá nhiều lần thử đăng nhập, vui lòng thử lại sau vài phút"}, 429
                )
                return
            email = (body.get("email") or "").strip().lower()[:254]
            password = body.get("password") or ""
            if not isinstance(password, str) or len(password) > MAX_PASSWORD_LEN:
                self._send_json({"ok": False, "error": "Email hoặc mật khẩu không đúng"}, 401)
                return
            if _login_email_locked(email, self._client_ip()):
                self._send_json(
                    {"ok": False, "error": "Tài khoản này bị tạm khoá do nhập sai nhiều lần, thử lại sau 15 phút"}, 429
                )
                return
            try:
                user = find_user_by_email(email)
                if not user or user.get("provider") != "local" or not user.get("salt"):
                    _record_login_failure(email, self._client_ip())
                    self._send_json({"ok": False, "error": "Email hoặc mật khẩu không đúng"}, 401)
                    return
                if not verify_password(password, user["salt"], user["password_hash"]):
                    _record_login_failure(email, self._client_ip())
                    self._send_json({"ok": False, "error": "Email hoặc mật khẩu không đúng"}, 401)
                    return
                token = create_session_token(user)
                self._send_json(
                    {"ok": True, "data": _public_user(user)},
                    set_cookie=self._session_cookie_header(token),
                )
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/auth/password":
            user = self._current_user()
            if not user:
                self._send_json({"ok": False, "error": "Cần đăng nhập để đổi mật khẩu"}, 401)
                return
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            # Chặn kẻ cầm phiên đánh cắp dò mật khẩu hiện tại.
            if not _check_rate_limit("password", user["id"], PASSWORD_CHANGE_LIMIT, PASSWORD_CHANGE_WINDOW):
                self._send_json({"ok": False, "error": "Thử quá nhiều lần, vui lòng thử lại sau 15 phút"}, 429)
                return
            if not _account_write_allowed(user):
                self._send_json({"ok": False, "error": "Bạn thao tác quá nhiều, vui lòng thử lại sau"}, 429)
                return
            try:
                updated = change_password(user["id"], body.get("current"), body.get("new"),
                                          expected_sv=int(user.get("session_version") or 0))
                # Phiên cũ đã bị thu hồi: cấp phiên mới cho riêng thiết bị này.
                self._send_json({"ok": True}, set_cookie=self._session_cookie_header(create_session_token(updated)))
            except ValueError as e:
                messages = {
                    "WEAK_PASSWORD": f"Mật khẩu mới cần từ {MIN_PASSWORD_LEN} đến {MAX_PASSWORD_LEN} ký tự",
                    "WRONG_PASSWORD": "Mật khẩu hiện tại không đúng",
                    "NO_PASSWORD": "Tài khoản này đăng nhập bằng Google, không có mật khẩu riêng",
                }
                if str(e) in messages:
                    self._send_json({"ok": False, "error": messages[str(e)]}, 400)
                else:
                    self._send_server_error(e)
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/auth/logout":
            # Đăng xuất = thu hồi mọi phiên của tài khoản (mọi thiết bị): cookie ký HMAC
            # không lưu phía server, nên chỉ xoá cookie thì ai đã chép được cookie vẫn
            # dùng tiếp tới 30 ngày. Tốn 1 lần ghi users.json; lỗi ghi vẫn xoá cookie.
            user = self._current_user()
            revoked = False
            # Không áp _account_write_allowed: kẻ cầm cookie đánh cắp có thể làm đầy hạn mức
            # ghi để chặn chủ tài khoản thu hồi phiên. Lần đăng xuất đầu đã thu hồi cả cookie
            # của kẻ đó (session_version tăng), nên không spam được route này để đốt quota.
            if user:
                try:
                    update_user_data(user["id"], lambda u: {
                        **u, "session_version": int(u.get("session_version") or 0) + 1})
                    revoked = True
                except Exception as e:
                    print(f"[logout] không thu hồi được phiên: {e!r}", flush=True)
            self._send_json({"ok": True, "revoked": revoked}, set_cookie=self._clear_cookie_header())
            return

        if parsed.path == "/api/admin/users/role":
            admin = self._require_admin()
            if not admin:
                return
            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ"}, 400)
                return
            target_id = (body.get("id") or "").strip()
            role = (body.get("role") or "").strip()
            if target_id == admin["id"]:
                self._send_json({"ok": False, "error": "Không thể tự đổi quyền của chính mình"}, 400)
                return
            try:
                updated = set_user_role(target_id, role)
                self._send_json({"ok": True, "data": _admin_user_view(updated)})
            except ValueError as e:
                if str(e) == "BAD_ROLE":
                    self._send_json({"ok": False, "error": "Quyền không hợp lệ"}, 400)
                elif str(e) == "USER_NOT_FOUND":
                    self._send_json({"ok": False, "error": "Không tìm thấy tài khoản"}, 404)
                else:
                    self._send_server_error(e, 400)
            except Exception as e:
                self._send_server_error(e)
            return

        self.send_error(404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if self._reject_cross_site():
            return

        if parsed.path == "/api/sources":
            qs = parse_qs(parsed.query)
            name = qs.get("name", [""])[0]
            user = self._current_user()
            if not user:
                # Xem chú thích ở POST /api/sources: khách không được xoá nguồn chung.
                self._send_json({"ok": False, "error": "Cần đăng nhập để xoá nguồn tin riêng"}, 401)
                return
            if user.get("sources") is not None and not any(
                    s.get("name") == name for s in user["sources"]):
                # Không có nguồn này: không ghi.
                self._send_json({"ok": True, "data": user["sources"]})
                return
            if not _account_write_allowed(user):
                self._send_json({"ok": False, "error": "Thao tác quá nhiều lần, thử lại sau"}, 429)
                return
            try:
                new_sources = remove_user_source(user["id"], name, expected_sv=int(user.get("session_version") or 0))
                # Không xoá cache tin: key cache = tập URL nguồn, đổi nguồn thì tự ra key mới.
                # Trước đây clear() toàn bộ cho phép mọi user xoá cache tin của cả web.
                self._send_json({"ok": True, "data": new_sources})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/admin/sources":
            if not self._require_admin():
                return
            qs = parse_qs(parsed.query)
            name = qs.get("name", [""])[0]
            try:
                new_sources = remove_source_entry(name)
                _news_cache.clear()
                self._send_json({"ok": True, "data": new_sources})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/watchlist":
            user = self._current_user()
            if not user:
                self._send_json({"ok": False, "error": "Cần đăng nhập để lưu danh mục riêng"}, 401)
                return
            qs = parse_qs(parsed.query)
            ticker = qs.get("ticker", [""])[0].strip().upper()
            if ticker not in (user.get("watchlist") or []):
                # Không có mã này: không ghi.
                self._send_json({"ok": True, "data": user.get("watchlist") or []})
                return
            if not _account_write_allowed(user):
                self._send_json({"ok": False, "error": "Thao tác quá nhiều lần, thử lại sau"}, 429)
                return
            try:
                new_list = remove_user_ticker(user["id"], ticker, expected_sv=int(user.get("session_version") or 0))
                self._send_json({"ok": True, "data": new_list})
            except Exception as e:
                self._send_server_error(e)
            return

        if parsed.path == "/api/admin/users":
            admin = self._require_admin()
            if not admin:
                return
            qs = parse_qs(parsed.query)
            target_id = qs.get("id", [""])[0]
            if target_id == admin["id"]:
                self._send_json({"ok": False, "error": "Không thể tự xoá tài khoản của chính mình"}, 400)
                return
            try:
                delete_user_account(target_id)
                self._send_json({"ok": True})
            except ValueError as e:
                if str(e) == "USER_NOT_FOUND":
                    self._send_json({"ok": False, "error": "Không tìm thấy tài khoản"}, 404)
                else:
                    self._send_server_error(e, 400)
            except Exception as e:
                self._send_server_error(e)
            return

        self.send_error(404)

    def _handle_google_callback(self, parsed):
        qs = parse_qs(parsed.query)
        code = qs.get("code", [""])[0]
        error = qs.get("error", [""])[0]
        state = qs.get("state", [""])[0]
        if error or not code:
            self._redirect_login_error(error or "missing_code")
            return
        cookie_state = ""
        cookie_header = self.headers.get("Cookie")
        if cookie_header:
            c = SimpleCookie()
            try:
                c.load(cookie_header)
                if "oauth_state" in c:
                    cookie_state = c["oauth_state"].value
            except Exception:
                pass
        if not state or not cookie_state or not hmac.compare_digest(state, cookie_state):
            self._redirect_login_error("state_mismatch")
            return
        try:
            redirect_uri = google_oauth_redirect_uri(self)
            token_body = urlencode({
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://oauth2.googleapis.com/token", data=token_body, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    token_resp = json.loads(resp.read())
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")
                print(f"[google-oauth] token exchange failed: {e.code} {err_body}")
                try:
                    err_json = json.loads(err_body)
                    err_code = err_json.get("error", "unknown")
                except Exception:
                    err_code = "unknown"
                self._redirect_login_error(f"token_{e.code}_{err_code}")
                return

            id_token = token_resp.get("id_token", "")
            if not id_token:
                print(f"[google-oauth] no id_token in response (keys: {sorted(token_resp)})")
                self._redirect_login_error("no_id_token")
                return
            payload_b64 = id_token.split(".")[1]
            payload = json.loads(_b64url_decode(payload_b64))
            google_id = payload.get("sub")
            email = payload.get("email", "")
            name = payload.get("name", "")

            if not google_id:
                self._redirect_login_error("no_sub")
                return
            if payload.get("email_verified") not in (True, "true"):
                # Email chưa xác minh thì không được dùng để khớp tài khoản / quyền admin.
                self._redirect_login_error("email_not_verified")
                return

            user = find_or_create_google_user(google_id, email, name)
            session_token = create_session_token(user)
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", self._session_cookie_header(session_token))
            self.send_header("Set-Cookie", "oauth_state=; Path=/; HttpOnly; Max-Age=0; SameSite=Lax")
            self.end_headers()
        except Exception as e:
            print(f"[google-oauth] unexpected error: {e!r}")
            self._redirect_login_error(f"exception_{type(e).__name__}")

    def _redirect_login_error(self, reason):
        self.send_response(302)
        self.send_header("Location", f"/?login_error=google&reason={quote(reason)}")
        self.send_header("Set-Cookie", "oauth_state=; Path=/; HttpOnly; Max-Age=0; SameSite=Lax")
        self.end_headers()

    def serve_static(self, path):
        if path == "/":
            path = "/index.html"
        safe_path = os.path.normpath(path).lstrip("/")
        file_path = os.path.join(PUBLIC_DIR, safe_path)
        if not os.path.abspath(file_path).startswith(os.path.abspath(PUBLIC_DIR) + os.sep):
            self.send_error(403)
            return
        if not os.path.isfile(file_path):
            self.send_error(404)
            return
        ext = os.path.splitext(file_path)[1]
        with open(file_path, "rb") as f:
            body = f.read()
        if ext == ".html":
            body = body.replace(b"__APP_VERSION__", APP_VERSION.encode())
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache" if ext in NO_CACHE_EXTS else "public, max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class LimitedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer mặc định mở 1 luồng cho MỖI kết nối, không giới hạn: nhiều kết
    nối treo đủ làm cạn luồng/fd/RAM của instance Render free duy nhất. Quá giới hạn thì
    đóng ngay kết nối mới thay vì mở thêm luồng."""
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._conn_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._conn_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_slots.release()


if __name__ == "__main__":
    server = LimitedThreadingHTTPServer((HOST, PORT), Handler)
    start_daily_report_scheduler()
    start_market_warmer()
    start_news_warmer()
    print(f"stockPeek đang chạy tại http://{HOST}:{PORT}  (Ctrl+C để dừng)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
