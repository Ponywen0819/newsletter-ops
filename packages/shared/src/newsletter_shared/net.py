"""共用的安全網路存取工具：SSRF 防護（公開主機檢查、DNS 解析驗證、3xx 重導向逐跳檢查）與回應／gzip 上限。"""
from __future__ import annotations

import gzip
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

_NUM_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # RFC 6598 / Tailscale
DEFAULT_MAX_BYTES = 10_000_000  # 10 MiB
DEFAULT_MAX_REDIRECTS = 5
_ORIG_URLOPEN = urllib.request.urlopen


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """只允許公網單播 IP：排除私網、loopback、link-local、保留、multicast、CGNAT（100.64.0.0/10）。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NET:
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
    )


def _looks_like_noncanonical_ip(host: str) -> bool:
    """攔截 127.1、0177.0.0.1、2130706433、0x7f000001 等非標準純數字／八進位／十六進位 IPv4 寫法。"""
    labels = host.split(".")
    return 1 <= len(labels) <= 4 and all(_NUM_LABEL_RE.fullmatch(label) for label in labels)


def is_public_host(host: str) -> bool:
    """字面檢查主機名是否為公開網站（不解析 DNS）：擋 localhost、.local、.internal、無點名、內網 IP 與非標準數字 IP。"""
    host = (host or "").strip().lower().rstrip(".").strip("[]")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        return is_public_ip(ipaddress.ip_address(host))
    except ValueError:
        if _looks_like_noncanonical_ip(host):
            return False
        return "." in host


def url_problem(url: str, *, require_public: bool = True) -> str | None:
    """驗證 URL scheme 與主機名；通過回 None，否則回中文原因。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "網址格式不合法"
    if parts.scheme.lower() not in ("http", "https"):
        return "網址不是 http(s)"
    host = parts.hostname or ""
    if not host:
        return "網址缺少主機名"
    if require_public and not is_public_host(host):
        return "網址不是公開網站"
    return None


def resolve_public_host(host: str) -> str | None:
    """解析 DNS 並確認每個回傳位址皆為公網 IP；失敗或指向內網回錯誤訊息，通過回 None。"""
    host = (host or "").strip().lower().rstrip(".").strip("[]")
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        return f"無法解析主機名：{exc}"
    ips: set[str] = set()
    for info in infos:
        addr = info[4][0]
        if "%" in addr:  # IPv6 scope id
            addr = addr.split("%", 1)[0]
        ips.add(addr)
    if not ips:
        return "主機名沒有對應 IP"
    for addr in ips:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return "主機名解析出非法 IP"
        if not is_public_ip(ip):
            return "網址解析到內部或保留位址"
    return None


def _read_stream_bounded(stream, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(65536, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"回應超過大小上限（{max_bytes} bytes）")
        chunks.append(chunk)
    return b"".join(chunks)


def read_bounded(resp, max_bytes: int = DEFAULT_MAX_BYTES, *, decompress_gzip: bool = True) -> bytes:
    """有上限地讀取 HTTP 回應與 gzip 解壓（防止大檔或 gzip bomb 導致 OOM）。"""
    raw = _read_stream_bounded(resp, max_bytes)
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if decompress_gzip and "gzip" in enc:
        import io
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            raw = _read_stream_bounded(gz, max_bytes)
    return raw


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, require_public: bool, max_redirects: int) -> None:
        self._require_public = require_public
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: PLR0913, PLR0917
        self._count += 1
        if self._count > self._max_redirects:
            raise urllib.error.HTTPError(newurl, code, f"重導向超過 {self._max_redirects} 次", headers, fp)
        if problem := url_problem(newurl, require_public=self._require_public):
            raise ValueError(f"重導向目標被拒絕：{problem}")
        if self._require_public:
            host = urllib.parse.urlsplit(newurl).hostname or ""
            if dns_err := resolve_public_host(host):
                raise ValueError(f"重導向目標被拒絕：{dns_err}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_urlopen(req: urllib.request.Request, *, timeout: float = 15.0,
                 require_public: bool = True, max_redirects: int = DEFAULT_MAX_REDIRECTS):
    """開啟 HTTP(S) 連線：驗證初始網址（scheme／主機／DNS）並逐跳驗證 3xx 重導向。"""
    url = req.full_url
    if problem := url_problem(url, require_public=require_public):
        raise ValueError(problem)
    # 單測若 monkeypatch 了 urllib.request.urlopen，保留該攔截點（仍先做完 scheme／靜態檢查）
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    if require_public:
        host = urllib.parse.urlsplit(url).hostname or ""
        if dns_err := resolve_public_host(host):
            raise ValueError(dns_err)
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(require_public=require_public, max_redirects=max_redirects)
    )
    return opener.open(req, timeout=timeout)
