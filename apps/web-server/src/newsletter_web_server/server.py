"""HTTP 層：路由、提供 apps/web-ui/dist。讀寫都交給 Site 底下的各模組。

不做身分驗證：誰能連進來由前面的入口閘門決定（約定見 deploy/README.md「入口閘門的約定」）；這個服務只能放在它後面或本機。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import traceback
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from newsletter_shared import ROOT, auth_health

from .asks import MAX_ASK_BODY, Asks
from .errors import ApiError, NotFound
from .kg import DEFAULT_DAYS as DEFAULT_KG_DAYS
from .kg import Graph
from .ops import Ops
from .reports import Reports

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
MAX_BODY = 4096
# 與 apps/web-ui/src/App.tsx 的路由同步
SPA_ROUTES = re.compile(r"/|/reports|/reports/\d{4}-\d{2}-\d{2}|/feedback/[0-9a-f]{16}(?:,[0-9a-f]{16})*|/stats"
                        r"|/ops|/ops/metrics|/ops/config"
                        r"|/kg|/kg/item/[0-9a-f]{16}(?:,[0-9a-f]{16})*|/kg/entity/[^/]+")
# 離線副本同步的對象：回 ETag，If-None-Match 相符回 304（前端自己帶，所以照舊 no-store）
ETAG_PATHS = re.compile(r"/api/today|/api/reports|/api/reports/\d{4}-\d{2}-\d{2}")


def etag_matches(header: str, etag: str) -> bool:
    """If-None-Match 可能是逗號分隔的清單、*、或被代理（Cloudflare）改成弱 ETag 的 W/"..."。"""
    tags = {t.strip().removeprefix("W/") for t in header.split(",")}
    return "*" in tags or etag in tags
BUILD_COMMAND = "cd apps/web-ui && npm install && npm run build"
STATIC_TYPES = {  # 副檔名白名單
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
IMMUTABLE = "public, max-age=31536000, immutable"
CSP = "default-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
STALE_AFTER = timedelta(hours=26)  # worker 每天探測一次 LLM 端點；超過這麼久沒更新＝worker 可能停了，不能再說「正常」


class Site:
    """Handler 用到的全部狀態。root 可換掉，測試用暫存目錄。"""

    def __init__(self, root: Path = ROOT, today: Callable[[], str] | None = None,
                 worker_url: str | None = None):
        self.reports = Reports(root, today)
        self.kg = Graph(root, self.reports.today, self.reports.uid_dates, self.reports.flags)
        self.ops = Ops(root, self.reports.today, worker_url)
        self.asks = Asks(root, worker_url)
        self.dist = root / "apps" / "web-ui" / "dist"
        self.health_path = auth_health.health_path(root)

    def llm_health(self) -> dict:
        """LLM 端點健康（後端中立）：worker 每天探測一次、結果寫在 state/auth_health.json；
        這裡唯讀轉出粗略狀態給前端，不含探測細節與任何憑證。"""
        last = auth_health.read(self.health_path)
        if last is None:
            return {"state": "unknown", "kind": "unchecked", "checked_at": None}
        checked_at = last["at"].isoformat(timespec="seconds")
        if datetime.now(timezone.utc) - last["at"] > STALE_AFTER:
            return {"state": "unknown", "kind": "stale", "checked_at": checked_at}
        if last["ok"]:
            state = "ok"
        else:
            state = "invalid" if last["kind"] == "auth" else "unknown"
        return {"state": state, "kind": last["kind"], "checked_at": checked_at}

    def index_html(self) -> bytes | None:
        try:
            return (self.dist / "index.html").read_bytes()
        except OSError:
            return None

    def static_file(self, url_path: str) -> tuple[bytes, str, str] | None:
        """dist 裡的檔案 → (內容, Content-Type, Cache-Control)，否則 None。resolve 後確認仍在 dist 底下。"""
        dist = self.dist.resolve()
        try:
            target = (dist / url_path.lstrip("/")).resolve()
            ctype = STATIC_TYPES.get(target.suffix.lower())
            if ctype is None or not target.is_relative_to(dist) or not target.is_file():
                return None
            cache = IMMUTABLE if target.relative_to(dist).parts[0] == "assets" else "no-cache"
            return target.read_bytes(), ctype, cache
        except (OSError, ValueError):
            return None


Query = dict[str, list[str]]


def _param(query: Query, name: str, default: str = "") -> str:
    return query.get(name, [default])[0]


def _record_uid(data: object, field: str, save: Callable[[str, str], dict]) -> dict:
    if not (isinstance(data, dict) and isinstance(data.get("uid"), str) and isinstance(data.get(field), str)):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"需要字串欄位 uid、{field}")
    row = save(data["uid"], data[field])
    return {"uid": row["uid"], field: row[field]}


GET_ROUTES: dict[str, Callable[[Site, Query], dict]] = {
    "/api/session": lambda _site, _q: {"local": True},  # 閘門在對外那一側改回 false（前端據此隱藏只限本機的連結）
    "/api/heartbeat": lambda _site, _q: {"ok": True},
    "/api/today": lambda site, _q: site.reports.today_payload(),
    "/api/reports": lambda site, _q: site.reports.list_payload(),
    "/api/auth-health": lambda site, _q: site.llm_health(),  # LLM 端點健康：所有人都讀得到
    "/api/feedback-stats": lambda site, _q: site.reports.feedback_stats(),
    "/api/asks": lambda site, q: site.asks.history(_param(q, "date")),
    # 維運（只限本機，由閘門擋）
    "/api/ops": lambda site, _q: site.ops.status(),
    "/api/ops/config": lambda site, _q: site.ops.config(),
    "/api/ops/metrics": lambda site, q: site.ops.metrics(_param(q, "days", "14"), _param(q, "all", "0")),
    "/api/ops/source-health": lambda site, q: site.reports.source_health_payload(_param(q, "days", "30")),
    "/api/search": lambda site, q: site.reports.search(_param(q, "q")),
    # 知識圖譜（唯讀）
    "/api/kg/entities": lambda site, q: site.kg.entities(_param(q, "q")),
}

GET_REGEX_ROUTES: list[tuple[re.Pattern[str], Callable[[Site, re.Match[str], Query], dict]]] = [
    (re.compile(r"/api/reports/(\d{4}-\d{2}-\d{2})"), lambda site, m, _q: site.reports.report_payload(m[1])),
    (re.compile(r"/api/feedback/([0-9a-f]{16})"), lambda site, m, _q: site.reports.feedback_target(m[1])),
    (re.compile(r"/api/kg/item/([0-9a-f]{16}(?:,[0-9a-f]{16})*)"),
     lambda site, m, q: site.kg.item(m[1].split(","), _param(q, "depth", "1"))),
    # 實體的 key 是 Unicode，網址裡是百分比編碼
    (re.compile(r"/api/kg/entity/([^/]+)"),
     lambda site, m, q: site.kg.entity(unquote(m[1]), _param(q, "days", str(DEFAULT_KG_DAYS)))),
]

POST_HANDLERS: dict[str, Callable[[Site, object], dict]] = {
    "/api/feedback": lambda site, data: _record_uid(data, "mark", site.reports.record),
    "/api/kg-flag": lambda site, data: _record_uid(data, "flag", site.reports.record_flag),
    "/api/ops/request": lambda site, data: site.ops.request(data),
    "/api/ops/schedule": lambda site, data: site.ops.schedule(data),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "newsletter-web"
    timeout = 30  # 秒；送一半就不動的連線不能一直佔著 thread
    head_only = False  # HEAD：同 GET，但不送 body（監控服務常用 HEAD）

    @property
    def site(self) -> Site:
        return self.server.site  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        if not getattr(self.server, "quiet", False):
            super().log_message(format, *args)

    def _send(self, status: int, body: str | bytes, ctype: str = "text/plain; charset=utf-8",
              cache: str = "no-store", headers: Mapping[str, str] | None = None) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")  # 點報告裡的外部連結不帶出報告網址
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if not self.head_only:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                self.wfile.write(data)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")

    def _send_shell(self, status: int = 200) -> None:
        """前端的 index.html。沒建置過就說明怎麼建置（API 不受影響）。"""
        index = self.site.index_html()
        if index is None:
            hint = (f"<!DOCTYPE html><meta charset=\"utf-8\"><title>前端尚未建置</title>"
                    f"<p>找不到 <code>apps/web-ui/dist</code>。先建置前端：<code>{BUILD_COMMAND}</code></p>")
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, hint, "text/html; charset=utf-8")
            return
        self._send(status, index, "text/html; charset=utf-8", "no-cache", {"Content-Security-Policy": CSP})

    def do_HEAD(self) -> None:
        self.head_only = True
        self.do_GET()

    def do_GET(self) -> None:
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path.startswith("/api/"):
            self._get_api(path)
        elif SPA_ROUTES.fullmatch(path):
            self._send_shell()
        elif (found := self.site.static_file(path)) is not None:
            body, ctype, cache = found
            extra = {"Content-Security-Policy": CSP} if ctype.startswith(("text/html", "image/svg+xml")) else None
            self._send(200, body, ctype, cache, extra)
        elif "." in path.rsplit("/", 1)[-1]:  # 像檔案的路徑不回 HTML
            self._send(404, "not found")
        else:
            self._send_shell(404)

    def _api_payload(self, path: str) -> dict:
        query = parse_qs(urlsplit(self.path).query)
        if (handler := GET_ROUTES.get(path)) is not None:
            return handler(self.site, query)
        for pattern, regex_handler in GET_REGEX_ROUTES:
            if m := pattern.fullmatch(path):
                return regex_handler(self.site, m, query)
        raise NotFound(path)

    def _get_api(self, path: str) -> None:
        try:
            payload = self._api_payload(path)
            if not ETAG_PATHS.fullmatch(path):
                self._send_json(200, payload)
                return
            # 晨報內容＋標記都在 payload 裡，對最後的 JSON 取雜湊才不會漏掉標記變動
            body = json.dumps(payload, ensure_ascii=False)
            etag = '"' + hashlib.sha256(body.encode("utf-8")).hexdigest()[:32] + '"'
            if etag_matches(self.headers.get("If-None-Match", ""), etag):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                return
            self._send(200, body, "application/json; charset=utf-8", headers={"ETag": etag})
        except NotFound:
            self._send_json(404, {"error": "not found"})
        except ApiError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except Exception:
            traceback.print_exc()
            self._send_json(500, {"error": "server error"})

    def _read_json(self):
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type 必須是 application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(HTTPStatus.LENGTH_REQUIRED, "缺 Content-Length") from None
        if not 0 < length <= MAX_BODY:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"body 需在 1~{MAX_BODY} bytes")
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(HTTPStatus.BAD_REQUEST, "body 不是合法的 JSON") from None

    def _read_ask_body(self) -> bytes:
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Content-Type 必須是 application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if length <= 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "缺 Content-Length 或 body 為空")
        if length > MAX_ASK_BODY:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"body 需在 1~{MAX_ASK_BODY} bytes")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(HTTPStatus.BAD_REQUEST, "body 不是合法的 JSON") from None
        if not (isinstance(data, dict) and isinstance(data.get("question"), str)):
            raise ApiError(HTTPStatus.BAD_REQUEST, "需要包含字串欄位 question 的 JSON 物件")
        return raw

    def _post_ask(self) -> None:
        try:
            raw = self._read_ask_body()
            resp = self.site.asks.open_stream(raw)
        except ApiError as exc:
            self._send_json(exc.status, {"error": str(exc)})
            return
        except Exception:
            traceback.print_exc()
            self._send_json(500, {"error": "server error"})
            return
        with resp:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Connection", "close")
            self.end_headers()
            saw_final = False
            try:
                for line in resp:
                    text = line.strip()
                    if not text:
                        continue
                    with contextlib.suppress(ValueError):
                        ev = json.loads(text)
                        if isinstance(ev, dict) and ev.get("type") in ("done", "error"):
                            saw_final = True
                    self.wfile.write(b"data: " + text + b"\n\n")
                    self.wfile.flush()
                if not saw_final:
                    err = json.dumps({"type": "error", "kind": "failed", "message": "追問串流意外中斷"}, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"data: " + err + b"\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def do_POST(self) -> None:
        path = urlsplit(self.path).path.rstrip("/")
        if path == "/api/ask":
            self._post_ask()
            return
        try:
            if (handler := POST_HANDLERS.get(path)) is None:
                raise NotFound(path)  # 在讀 body 之前：未知路徑一律 404（不會因為少了 Content-Type 變 415）
            self._send_json(200, handler(self.site, self._read_json()))
        except NotFound:
            self._send_json(404, {"error": "not found"})
        except ApiError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except Exception:
            traceback.print_exc()
            self._send_json(500, {"error": "server error"})


class WebHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def make_server(site: Site, host: str, port: int, quiet: bool = False) -> ThreadingHTTPServer:
    server = WebHTTPServer((host, port), Handler)
    server.site = site  # type: ignore[attr-defined]
    server.quiet = quiet  # type: ignore[attr-defined]
    return server

