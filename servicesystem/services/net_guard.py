"""Outbound HTTP guard: public http(s) only, no redirects, DNS pinned to a checked address."""
from __future__ import annotations

import base64
import ipaddress
import socket
import ssl
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from urllib.parse import urlsplit

_MAX_BYTES = 2 * 1024 * 1024
_BLOCKED_HOSTS = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.google",
})


def _is_blocked_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _host_blocked(host: str) -> bool:
    name = host.lower().rstrip(".")
    if name in _BLOCKED_HOSTS or name.endswith(".local") or name.endswith(".internal"):
        return True
    if name.isdigit():
        return True
    return False


def resolve_public_ip(host: str, port: int) -> str:
    if _host_blocked(host):
        raise ValueError("Внутренний адрес запрещён")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked_ip(str(literal)):
            raise ValueError("Запрос к внутренним адресам запрещён")
        return str(literal)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("Адрес не резолвится") from exc
    chosen = None
    for info in infos:
        ip = info[4][0]
        if _is_blocked_ip(ip):
            raise ValueError("Запрос к внутренним адресам запрещён")
        chosen = chosen or ip
    if not chosen:
        raise ValueError("Адрес не резолвится")
    return chosen


class _PinnedHTTPSConnection(HTTPSConnection):
    def __init__(self, host: str, port: int, ip: str, timeout: int, context: ssl.SSLContext):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._pin_ip = ip

    def connect(self):
        sock = socket.create_connection((self._pin_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def assert_public_http_url(url: str) -> None:
    """Reject non-http(s) and private targets. Does not connect."""
    parts = urlsplit((url or "").strip())
    if parts.scheme not in {"http", "https"}:
        raise ValueError("Разрешены только http и https")
    if parts.username or parts.password:
        raise ValueError("URL с паролем в адресе запрещён")
    if not parts.hostname:
        raise ValueError("Некорректный URL")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    resolve_public_ip(parts.hostname, port)


def fetch_public_http(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    auth: tuple[str, str] | None = None,
    timeout: int = 20,
    max_bytes: int = _MAX_BYTES,
    content_type: str | None = None,
) -> bytes:
    """GET/PUT a public URL. Raises ValueError for blocked targets and HTTP errors."""
    method = (method or "GET").upper()
    if method not in {"GET", "PUT", "HEAD"}:
        raise ValueError("Метод не разрешён")
    parts = urlsplit((url or "").strip())
    if parts.scheme not in {"http", "https"}:
        raise ValueError("Разрешены только http и https")
    if parts.username or parts.password:
        raise ValueError("URL с паролем в адресе запрещён")
    host = parts.hostname
    if not host:
        raise ValueError("Некорректный URL")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    ip = resolve_public_ip(host, port)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    host_header = host if port in (80, 443) else f"{host}:{port}"
    headers = {"User-Agent": "ServiceSystem/1.0", "Host": host_header, "Accept": "*/*"}
    if data is not None:
        headers["Content-Type"] = content_type or "application/octet-stream"
    if auth and auth[0]:
        token = base64.b64encode(f"{auth[0]}:{auth[1] or ''}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    if parts.scheme == "https":
        ctx = ssl.create_default_context()
        conn: HTTPConnection = _PinnedHTTPSConnection(host, port, ip, timeout, ctx)
    else:
        conn = HTTPConnection(ip, port=port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        if resp.status in {301, 302, 303, 307, 308}:
            raise ValueError("Перенаправления запрещены")
        if resp.status >= 400:
            raise ValueError(f"Внешний сервис ответил кодом {resp.status}")
        body = resp.read(max_bytes + 1)
    except ValueError:
        raise
    except (HTTPException, OSError, TimeoutError) as exc:
        raise ValueError("Не удалось подключиться к внешнему адресу") from exc
    finally:
        conn.close()
    if len(body) > max_bytes:
        raise ValueError("Ответ внешнего сервиса слишком большой")
    return body
