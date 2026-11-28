"""Serial, permission-checked transport for explicitly approved catalog sources."""

from __future__ import annotations

import http.client
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from queue import Empty, Queue
from urllib.parse import unquote, urlsplit

USER_AGENT = "AgroDetail3D-CatalogBot/1.0"
_PRODUCT = USER_AGENT.split("/", 1)[0].lower()
_MAX_URL = 500
_MAX_HTML = 2 * 1024 * 1024
_MAX_ASSET = 10 * 1024 * 1024
_MAX_ROBOTS = 512 * 1024
_MAX_REDIRECTS = 3
_REDIRECTS = {301, 302, 303, 307, 308}
_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_DNS_SLOTS = threading.BoundedSemaphore(4)
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_UNSAFE_URL = re.compile(r'[^\x21-\x7e]|[<>"`{}|\\^]')
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")
_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_SECRET_KEYS = re.compile(
    r"token|password|passphrase|credential|secret|session|signature|authorization|"
    r"(?:^|[^a-z0-9])(?:auth|key|jwt|sig|code|pwd|sid|user|username)(?:$|[^a-z0-9])|"
    r"api[-_]?key|access[-_]?key|x[-_]amz[-_]|x[-_]goog[-_]"
)
_PUBLIC_IPV6 = ipaddress.IPv6Network("2000::/3")
_NON_NATIVE_IPV6 = (ipaddress.IPv6Network("2002::/16"), ipaddress.IPv6Network("2001::/32"))
ASSET_TYPES = {
    "application/pdf": ("pdf", b"%PDF-"),
    "image/png": ("png", b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": ("jpg", b"\xff\xd8\xff"),
}


class IngestionError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _invalid_url() -> IngestionError:
    return IngestionError("url_invalid", "Недопустимый URL источника.")


def _validate_hostname(host: str) -> None:
    labels = host.split(".")
    if (
        len(host) > 253
        or len(labels) < 2
        or not labels[-1][0:1].isalpha()
        or any(not _HOST_LABEL.fullmatch(label) for label in labels)
        or host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".onion"))
    ):
        raise _invalid_url()


def _decodings(value: str, encoding: str = "utf-8") -> Iterator[str]:
    """Inspect nested encodings without rewriting the outgoing target."""
    yield value
    while _ESCAPE.search(value):
        value = unquote(value, encoding=encoding, errors="strict")
        yield value


def _validate_path(path: str) -> None:
    if _BAD_ESCAPE.search(path):
        raise _invalid_url()
    for segment in path.split("/"):
        for decoded in _decodings(segment):
            normalized = unicodedata.normalize("NFKC", decoded)
            if normalized.split(";", 1)[0] in {".", ".."} or any(
                char in "/\\?#" or unicodedata.category(char) in {"Cc", "Cf"} for char in normalized
            ):
                raise _invalid_url()


def _validate_query(query: str) -> None:
    if _BAD_ESCAPE.search(query):
        raise _invalid_url()
    for decoded in _decodings(query, encoding="latin-1"):
        if any(ch == "\\" or ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
            raise _invalid_url()
        if any(
            _SECRET_KEYS.search(key.split("=", 1)[0].lower()) for key in re.split(r"[&;]", decoded)
        ):
            raise IngestionError("url_secret", "URL содержит недопустимый параметр запроса.")


def canonicalize_url(url: str, base: str | None = None) -> str:
    if not isinstance(url, str) or not url or len(url) > _MAX_URL or _UNSAFE_URL.search(url):
        raise _invalid_url()
    try:
        reference = url.split("#", 1)[0]
        parts = urlsplit(reference)
        _validate_path(parts.path)
        if reference.startswith("//") and not parts.netloc:
            raise _invalid_url()
        if parts.scheme and (parts.scheme != "https" or not parts.netloc):
            raise _invalid_url()
        has_query = "?" in reference
        query, path = parts.query, parts.path
        if base is not None and not parts.scheme and not parts.netloc:
            origin = urlsplit(canonicalize_url(base))
            if path and not path.startswith("/"):
                path = origin.path.rpartition("/")[0] + "/" + path
            if not path:
                path = origin.path
                if not has_query:
                    query, has_query = origin.query, "?" in base.split("#", 1)[0]
            parts = origin
        elif base is not None and parts.netloc and not parts.scheme:
            parts = parts._replace(scheme="https")

        host = parts.hostname
        if (
            host is None
            or parts.scheme != "https"
            or parts.netloc.lower() not in {host, f"{host}:443"}
        ):
            raise _invalid_url()
        _validate_hostname(host)
        path = path or "/"
        _validate_path(path)
        _validate_query(query)
    except (UnicodeError, ValueError):
        raise _invalid_url() from None

    result = f"https://{host}{path}"
    if query or has_query:
        result += "?" + query
    if len(result) > _MAX_URL:
        raise _invalid_url()
    return result


class SourcePolicy:
    def __init__(
        self,
        allowed_hosts: Iterable[str],
        allowed_path_prefixes: Mapping[str, Iterable[str]],
    ) -> None:
        if (
            isinstance(allowed_hosts, (str, bytes))
            or not isinstance(allowed_hosts, Iterable)
            or not isinstance(allowed_path_prefixes, Mapping)
        ):
            raise IngestionError("scope_invalid", "Некорректная область источника.")
        hosts = tuple(allowed_hosts)
        if (
            not hosts
            or any(not isinstance(host, str) for host in hosts)
            or set(hosts) != set(allowed_path_prefixes)
            or len(hosts) != len(set(hosts))
        ):
            raise IngestionError("scope_invalid", "Некорректная область источника.")

        self.allowed_hosts = frozenset(hosts)
        self._prefixes: dict[str, tuple[str, ...]] = {}
        for host, prefixes in allowed_path_prefixes.items():
            _validate_hostname(host)
            if isinstance(prefixes, (str, bytes)) or not isinstance(prefixes, Iterable):
                raise IngestionError("scope_invalid", "Некорректные пути источника.")
            paths = tuple(prefixes)
            if not paths or any(
                not isinstance(path, str)
                or not path.startswith("/")
                or "?" in path
                or "#" in path
                or canonicalize_url(f"https://{host}{path}") != f"https://{host}{path}"
                for path in paths
            ):
                raise IngestionError("scope_invalid", "Некорректные пути источника.")
            self._prefixes[host] = paths

    def validate(self, url: str, base: str | None = None) -> str:
        return self._validate(url, base, robots=False)

    def _validate(self, url: str, base: str | None = None, *, robots: bool) -> str:
        canonical = canonicalize_url(url, base)
        parts = urlsplit(canonical)
        prefixes = self._prefixes.get(parts.netloc, ())
        allowed_robots = robots and canonical == f"https://{parts.netloc}/robots.txt"
        if not prefixes or (
            not allowed_robots
            and not any(
                prefix == "/"
                or parts.path == prefix
                or parts.path.startswith(prefix if prefix.endswith("/") else prefix + "/")
                for prefix in prefixes
            )
        ):
            raise IngestionError("url_scope", "URL вне разрешённой области источника.")
        return canonical


def _public_ip(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise IngestionError("dns_invalid", "DNS вернул некорректный адрес.") from None
    if (
        not ip.is_global
        or ip.is_reserved
        or ip.is_multicast
        or (
            isinstance(ip, ipaddress.IPv6Address)
            and (
                ip.scope_id is not None
                or ip.ipv4_mapped is not None
                or ip not in _PUBLIC_IPV6
                or any(ip in block for block in _NON_NATIVE_IPV6)
            )
        )
    ):
        raise IngestionError("dns_private", "DNS вернул непубличный адрес.")
    return ip


def _resolve(host: str, timeout: float) -> list[str]:
    """Blocking libc DNS runs in at most four daemon threads, never queued."""
    if not _DNS_SLOTS.acquire(blocking=False):
        raise IngestionError("dns_busy", "Все доступные DNS-запросы заняты.")
    result: Queue[list[str] | OSError] = Queue(maxsize=1)

    def lookup() -> None:
        try:
            records = socket.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM)
            result.put_nowait([str(record[4][0]) for record in records])
        except OSError as exc:
            result.put_nowait(exc)
        finally:
            _DNS_SLOTS.release()

    worker = threading.Thread(target=lookup, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise IngestionError("dns_busy", "Не удалось начать DNS-запрос.") from None
    try:
        addresses = result.get(timeout=timeout)
    except Empty:
        raise IngestionError("dns_timeout", "Превышено время ожидания DNS.") from None
    if isinstance(addresses, OSError):
        raise IngestionError("dns_failed", "Не удалось разрешить имя источника.") from None
    return addresses


class _StrictResponse(http.client.HTTPResponse):
    def _get_chunk_left(self) -> int | None:
        # HTTPResponse.read1 delegates chunk boundaries here. The stdlib accepts
        # arbitrary separators and a missing final CRLF; do not stage such data.
        if self.chunk_left:
            return self.chunk_left
        if self.chunk_left == 0 and self.fp.read(2) != b"\r\n":
            raise IngestionError("http_framing", "Некорректное окончание блока ответа.")
        line = self.fp.readline(8193)
        size = line[:-2].split(b";", 1)[0]
        if (
            len(line) > 8192
            or not line.endswith(b"\r\n")
            or not re.fullmatch(rb"[0-9a-fA-F]{1,16}", size)
        ):
            raise IngestionError("http_framing", "Некорректный размер блока ответа.")

        self.chunk_left = int(size, 16)
        if self.chunk_left == 0:
            for _ in range(101):
                trailer = self.fp.readline(8193)
                if trailer == b"\r\n":
                    self.close()
                    self.chunk_left = None
                    break
                if len(trailer) > 8192 or not trailer.endswith(b"\r\n") or b":" not in trailer:
                    raise IngestionError("http_framing", "Некорректное завершение ответа.")
            else:
                raise IngestionError("http_framing", "Превышен лимит завершающих заголовков.")
        return self.chunk_left


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    response_class = _StrictResponse

    def __init__(self, host: str, ip: str, remaining: Callable[[], float]) -> None:
        self._remaining = remaining
        self._ip = _public_ip(ip)
        self._tls = ssl.create_default_context()
        super().__init__(host, port=443, context=self._tls, timeout=5)

    def connect(self) -> None:
        family = socket.AF_INET6 if self._ip.version == 6 else socket.AF_INET
        raw = socket.socket(family, socket.SOCK_STREAM)
        started = time.monotonic()
        try:
            raw.settimeout(min(5.0, self._remaining()))
            raw.connect((str(self._ip), 443))
            connect_budget = 5 - (time.monotonic() - started)
            if connect_budget <= 0:
                raise TimeoutError
            raw.settimeout(min(connect_budget, self._remaining()))
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def _robots_octets(value: str) -> str:
    """Normalize percent-encoded unreserved characters; preserve other octets."""
    ascii_value = "".join(
        char if ord(char) < 128 else "".join(f"%{octet:02X}" for octet in char.encode("utf-8"))
        for char in value
    )

    def normalize(match: re.Match[str]) -> str:
        octet = int(match[1], 16)
        return chr(octet) if octet in _UNRESERVED else f"%{octet:02X}"

    return _ESCAPE.sub(normalize, ascii_value)


@dataclass(frozen=True)
class _RobotRule:
    pattern: str
    allow: bool

    @property
    def length(self) -> int:
        # One percent-encoded octet has specificity one, not three.
        return len(_ESCAPE.sub("_", self.pattern.removesuffix("$")))

    def matches(self, path: str) -> bool:
        anchored = self.pattern.endswith("$")
        pieces = self.pattern.removesuffix("$").split("*")
        head, *rest = pieces
        if not rest:
            return path == head if anchored else path.startswith(head)
        if not path.startswith(head):
            return False
        start, end = len(head), len(path)
        if anchored:
            tail = rest.pop()
            if not path.endswith(tail):
                return False
            end -= len(tail)
        if start > end:
            return False
        for piece in rest:
            index = path.find(piece, start, end)
            if index < 0:
                return False
            start = index + len(piece)
        return True


@dataclass(frozen=True)
class _Robots:
    rules: tuple[_RobotRule, ...] = ()
    interval: float = 0

    def permits(self, target: str) -> bool:
        target = _robots_octets(target)
        matches = (rule for rule in self.rules if rule.matches(target))
        match = max(matches, key=lambda rule: (rule.length, rule.allow), default=None)
        return match is None or match.allow


def _invalid_robots() -> IngestionError:
    return IngestionError("robots_invalid", "Не удалось разобрать robots.txt.")


def _robots_interval(field: str, value: str) -> float:
    try:
        if field == "crawl-delay" and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            interval = float(value)
        elif field == "request-rate" and (match := re.fullmatch(r"([0-9]+)/([0-9]+)", value)):
            interval = int(match[2]) / int(match[1])
        else:
            raise ValueError
        if (
            not math.isfinite(interval)
            or interval < 0
            or (field == "request-rate" and not interval)
        ):
            raise ValueError
    except (ValueError, OverflowError, ZeroDivisionError):
        raise _invalid_robots() from None
    return interval


def _parse_robots(body: bytes) -> _Robots:
    try:
        text = body.decode("utf-8-sig")
    except UnicodeError:
        raise _invalid_robots() from None
    if any(ord(char) < 32 and char not in "\r\n\t" or ord(char) == 127 for char in text):
        raise _invalid_robots()

    groups: list[tuple[set[str], list[_RobotRule], list[float]]] = []
    agents: set[str] = set()
    rules: list[_RobotRule] = []
    intervals: list[float] = []
    for line in re.split(r"\r\n|[\r\n]", text):
        content = line.split("#", 1)[0].strip(" \t\r")
        if not content:
            continue
        field, separator, value = content.partition(":")
        field, value = field.strip().lower(), value.strip()
        if not separator or not re.fullmatch(r"[a-z][a-z0-9-]*", field):
            raise _invalid_robots()
        if field == "user-agent":
            if not re.fullmatch(r"[a-zA-Z0-9_-]+|\*", value):
                raise _invalid_robots()
            if rules or intervals:
                groups.append((agents, rules, intervals))
                agents, rules, intervals = set(), [], []
            agents.add(value.lower())
        elif field in {"allow", "disallow", "crawl-delay", "request-rate"}:
            if not agents:
                raise _invalid_robots()
            if field in {"crawl-delay", "request-rate"}:
                intervals.append(_robots_interval(field, value))
            else:
                if value and (
                    not (value.startswith("/") or value.startswith("*"))
                    or any(char.isspace() for char in value)
                    or _BAD_ESCAPE.search(value)
                    or "$" in value.removesuffix("$")
                ):
                    raise _invalid_robots()
                # Keep an empty rule for identifying where the user-agent group ends.
                rules.append(_RobotRule(_robots_octets(value), field == "allow"))
    if agents:
        groups.append((agents, rules, intervals))
    selected = _PRODUCT if any(_PRODUCT in group[0] for group in groups) else "*"
    return _Robots(
        tuple(
            rule
            for agents, rules, _ in groups
            if selected in agents
            for rule in rules
            if rule.pattern
        ),
        max(
            (delay for agents, _, intervals in groups if selected in agents for delay in intervals),
            default=0,
        ),
    )


@dataclass(frozen=True)
class _Result:
    status: int
    data: bytes = b""
    mime: str = ""
    charset: str | None = None
    location: str | None = None
    retry_after: str | None = None


def _response_headers(response: http.client.HTTPResponse) -> dict[str, str]:
    relevant = {
        "content-length",
        "content-encoding",
        "content-type",
        "transfer-encoding",
        "location",
        "retry-after",
    }
    headers: dict[str, str] = {}
    for field, value in response.getheaders():
        field = field.lower()
        if field not in relevant:
            continue
        if field in headers or any(ord(char) < 32 and char != "\t" for char in value):
            raise IngestionError("http_headers", "Неоднозначные заголовки ответа.")
        headers[field] = value.strip()
    return headers


def _retry_delay(value: str | None) -> float:
    if value is None:
        return 0
    try:
        if re.fullmatch(r"[0-9]{1,10}", value):
            return float(value)
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            raise ValueError
        return max(0, (retry_at - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        raise IngestionError("retry_after", "Недопустимое ожидание Retry-After.") from None


def verify_asset(data: bytes, mime: str) -> str:
    pair = ASSET_TYPES.get(mime)
    if pair is None or not data.startswith(pair[1]):
        raise IngestionError("asset_signature", "Тип и сигнатура файла не совпадают.")
    return pair[0]


class SafeFetcher:
    def __init__(
        self,
        policy: SourcePolicy,
        min_interval_seconds: float = 2,
        *,
        guard: Callable[[], None],
        max_html_pages: int = 20,
        max_assets: int = 50,
        max_requests: int = 100,
        max_total_bytes: int = 50 * 1024 * 1024,
        max_wall_seconds: float = 300,
        resolver: Callable[[str, float], Iterable[str]] = _resolve,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        limits = (
            (max_html_pages, 20),
            (max_assets, 50),
            (max_requests, 100),
            (max_total_bytes, 50 * 1024 * 1024),
        )
        if (
            any(type(value) is not int or not 0 < value <= maximum for value, maximum in limits)
            or not 0 < max_wall_seconds <= 300
            or not 2 <= min_interval_seconds <= 60
        ):
            raise IngestionError("invalid_limits", "Недопустимые ограничения загрузки.")
        self.policy = policy
        self._guard = guard
        self._interval = min_interval_seconds
        self._max_pages = max_html_pages
        self._max_assets = max_assets
        self._max_requests = max_requests
        self._max_total = max_total_bytes
        self._resolver = resolver
        self._clock = clock
        self._sleep = sleep
        self._deadline = clock() + max_wall_seconds
        self._last_requests: dict[str, float] = {}
        self._robots: dict[str, _Robots] = {}
        self._requests = self._pages = self._assets = self.total_bytes = 0

    def check_deadline(self) -> None:
        self._remaining()

    def _remaining(self) -> float:
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise IngestionError("deadline", "Исчерпано общее время загрузки.")
        return remaining

    def _wait(self, seconds: float) -> None:
        if seconds >= self._remaining():
            raise IngestionError("deadline", "Ожидание превышает оставшееся время загрузки.")
        if seconds > 0:
            self._sleep(seconds)
        self._remaining()

    @contextmanager
    def _open_response(
        self, host: str, ip: str, target: str, deadline: float
    ) -> Iterator[http.client.HTTPResponse]:
        connection = _PinnedHTTPSConnection(host, ip, self._remaining)
        try:
            connection.connect()
            active = connection.sock
            if active is None:
                raise OSError
            active.settimeout(min(10.0, self._remaining()))

            def interrupt() -> None:
                # Also interrupts header parsing or a buffered read under a slow trickle.
                with suppress(OSError):
                    active.shutdown(socket.SHUT_RDWR)

            self._remaining()
            timer = threading.Timer(max(0, deadline - self._clock()), interrupt)
            timer.daemon = True
            timer.start()
            try:
                connection.request(
                    "GET",
                    target,
                    headers={
                        "Host": host,
                        "User-Agent": USER_AGENT,
                        "Accept-Encoding": "identity",
                        "Connection": "close",
                    },
                )
                with connection.getresponse() as response:
                    self._remaining()
                    yield response
            finally:
                timer.cancel()
        finally:
            connection.close()

    def _read(
        self, response: http.client.HTTPResponse, headers: dict[str, str], maximum: int
    ) -> bytes:
        encoding = headers.get("content-encoding", "identity").lower()
        transfer = headers.get("transfer-encoding")
        content_length = headers.get("content-length")
        limit = min(maximum, self._max_total - self.total_bytes)
        if encoding != "identity":
            raise IngestionError("http_compressed", "Сжатый ответ не принимается.")
        if transfer is not None and (transfer.lower() != "chunked" or content_length is not None):
            raise IngestionError("http_framing", "Некорректное кодирование ответа.")
        length = None
        if content_length is not None:
            if not re.fullmatch(r"[0-9]{1,12}", content_length):
                raise IngestionError("http_framing", "Некорректная длина ответа.")
            length = int(content_length)
            if length > limit:
                raise IngestionError("byte_limit", "Превышен размер ответа.")
        data = bytearray()
        while True:
            self._remaining()
            chunk = response.read1(min(64 * 1024, limit - len(data) + 1))
            self.total_bytes += len(chunk)
            self._remaining()
            if not chunk:
                break
            if len(data) + len(chunk) > limit:
                raise IngestionError("byte_limit", "Превышен размер ответа.")
            data.extend(chunk)
        if length is not None and len(data) != length:
            raise IngestionError(
                "http_framing", "Фактическая длина ответа не совпадает с указанной."
            )
        return bytes(data)

    def _attempt(self, url: str, category: str, retry: float) -> _Result:
        host, target = self._request_target(url)
        if self._requests >= self._max_requests or self.total_bytes >= self._max_total:
            raise IngestionError("run_limit", "Исчерпан лимит запросов или объёма загрузки.")

        last = self._last_requests.get(host)
        interval = max(self._interval, self._robots.get(host, _Robots()).interval)
        wait = 0 if last is None else last + interval - self._clock()
        self._wait(max(wait, retry))
        self._guard()
        resolved = tuple(
            _public_ip(address) for address in self._resolver(host, min(5.0, self._remaining()))
        )
        if not resolved:
            raise IngestionError("dns_empty", "DNS не вернул адрес источника.")
        self._guard()
        self._remaining()
        self._last_requests[host] = self._clock()
        self._requests += 1

        with self._open_response(host, str(resolved[0]), target, self._deadline) as response:
            headers = _response_headers(response)
            if response.status != 200:
                return _Result(
                    response.status,
                    location=headers.get("location"),
                    retry_after=headers.get("retry-after"),
                )

            content_type = headers.get("content-type", "")
            mime = content_type.split(";", 1)[0].strip().lower()
            charset = None
            if category == "robots":
                if mime not in {"", "text/plain"}:
                    raise _invalid_robots()
                maximum = _MAX_ROBOTS
            elif category == "html":
                if mime != "text/html":
                    raise IngestionError("html_mime", "Ожидался HTML-ответ.")
                message = Message()
                message["Content-Type"] = content_type
                charsets = [
                    value for key, value in (message.get_params() or [])[1:] if key == "charset"
                ]
                charset = message.get_content_charset()
                if charsets and (len(charsets) != 1 or not charset):
                    raise IngestionError("html_charset", "Неоднозначная кодировка HTML-ответа.")
                maximum = _MAX_HTML
            else:
                if mime not in ASSET_TYPES:
                    raise IngestionError("asset_mime", "Неподдерживаемый тип файла.")
                maximum = _MAX_ASSET

            data = self._read(response, headers, maximum)
            return _Result(response.status, data, mime, charset)

    @staticmethod
    def _request_target(url: str) -> tuple[str, str]:
        host, _, target = url.removeprefix("https://").partition("/")
        return host, "/" + target

    def _request(self, url: str, category: str) -> tuple[str, _Result]:
        robots = category == "robots"
        redirect_wait = 0.0
        for redirects in range(_MAX_REDIRECTS + 1):
            if not robots:
                host, target = self._request_target(url)
                if not self._robots_for(host).permits(target):
                    raise IngestionError("robots_disallow", "Запрос запрещён robots.txt.")

            result = self._request_with_retry(url, category, redirect_wait)
            if result.status not in _REDIRECTS:
                return url, result
            if redirects == _MAX_REDIRECTS or not result.location:
                raise IngestionError("redirect_limit", "Недопустимое перенаправление.")
            url = self.policy._validate(result.location, url, robots=robots)
            redirect_wait = _retry_delay(result.retry_after)
        raise AssertionError("redirect loop must return or raise")

    def _request_with_retry(self, url: str, category: str, wait: float) -> _Result:
        robots = category == "robots"
        for attempt in range(2):
            try:
                result = self._attempt(url, category, wait)
            except ssl.SSLError:
                raise IngestionError(
                    "tls_failed", "Не удалось установить защищённое соединение."
                ) from None
            except (TimeoutError, ConnectionError):
                self._remaining()
                if not robots and attempt == 0:
                    wait = 0
                    continue
                raise IngestionError(
                    "http_network", "Соединение прервалось или истекло время ожидания."
                ) from None
            except (OSError, http.client.HTTPException):
                raise IngestionError(
                    "http_network", "Не удалось получить корректный ответ."
                ) from None
            if not robots and attempt == 0 and result.status in _TRANSIENT_STATUSES:
                wait = _retry_delay(result.retry_after)
                continue
            return result
        raise AssertionError("retry loop must return or raise")

    def _robots_for(self, host: str) -> _Robots:
        if host not in self._robots:
            try:
                url = self.policy._validate(f"https://{host}/robots.txt", robots=True)
                _, result = self._request(url, "robots")
                if result.status == 200:
                    policy = _parse_robots(result.data)
                elif result.status in {404, 410}:
                    policy = _Robots()
                else:
                    raise _invalid_robots()
            except IngestionError as exc:
                if exc.code.startswith(("dns_", "tls_")) or not exc.code.startswith(
                    ("http_", "robots_", "byte_limit", "redirect_", "url_", "retry_after")
                ):
                    raise
                raise IngestionError(
                    "robots_unavailable", "Не удалось проверить robots.txt."
                ) from None
            self._robots[host] = policy
        return self._robots[host]

    def fetch_html(self, url: str) -> tuple[str, str]:
        canonical = self.policy.validate(url)
        if self._pages >= self._max_pages:
            raise IngestionError("html_limit", "Исчерпан лимит HTML-страниц.")
        self._pages += 1
        final, result = self._request(canonical, "html")
        if result.status != 200:
            raise IngestionError("http_status", "Источник не вернул HTML-страницу.")
        try:
            html = result.data.decode(result.charset or "utf-8-sig")
        except (LookupError, UnicodeError):
            raise IngestionError("html_decode", "Не удалось декодировать HTML-ответ.") from None
        self._remaining()
        return final, html

    def fetch_asset(self, url: str) -> tuple[str, bytes, str]:
        canonical = self.policy.validate(url)
        if self._assets >= self._max_assets:
            raise IngestionError("asset_limit", "Исчерпан лимит файлов.")
        self._assets += 1
        final, result = self._request(canonical, "asset")
        if result.status != 200:
            raise IngestionError("http_status", "Источник не вернул файл.")
        verify_asset(result.data, result.mime)
        self._remaining()
        return final, result.data, result.mime
