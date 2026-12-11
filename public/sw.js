// Service worker cho bản cài trên điện thoại (PWA).
// Chiến lược: luôn lấy mạng trước (giá/tin phải mới), mất mạng mới dùng
// bản đã lưu lần cuối để app vẫn mở được và hiện dữ liệu gần nhất.
const CACHE = "stockpeek-v9"; // v9: bỏ bản lưu /api/quotes theo danh mục tài khoản của v8
const SHELL = ["/", "/style.css", "/app.js", "/manifest.webmanifest", "/icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  // Không đụng tới request ghi dữ liệu, đăng nhập (OAuth redirect) hay domain khác.
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/auth/") || url.pathname.startsWith("/api/auth/") || url.pathname.startsWith("/api/admin/")) return;
  // Kiểm tra phiên bản phải luôn hỏi server thật — trả bản đã lưu có thể gây tải lại vòng lặp khi mất mạng.
  if (url.pathname === "/api/version") return;

  event.respondWith(
    // cache: "no-cache" = luôn hỏi lại server, không lấy bản cũ trong cache HTTP của trình duyệt.
    // Không áp cho điều hướng trang (một số trình duyệt từ chối tuỳ chọn này với
    // request navigate); trang HTML đã có header Cache-Control: no-cache từ server.
    (req.mode === "navigate" ? fetch(req) : fetch(req, { cache: "no-cache" }))
      .then((res) => {
        // Không lưu phản hồi gắn với tài khoản (server đánh dấu X-Personal: 1): cache chỉ
        // khoá theo URL, lưu vào thì người dùng sau trên cùng máy có thể thấy khi mất mạng.
        if (res.ok && res.headers.get("X-Personal") !== "1") {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(req, copy));
        }
        return res;
      })
      .catch(async () => {
        const hit = await caches.match(req);
        if (hit) return hit;
        if (req.mode === "navigate") return caches.match("/");
        return Response.error();
      })
  );
});
