import hashlib
import socket
import ssl
from collections import deque
from pathlib import Path
from typing import cast

import pytest

from apps.catalog.ingestion.http import (
    IngestionError,
    SafeFetcher,
    SourcePolicy,
    canonicalize_url,
)
from apps.catalog.ingestion.storage import QuarantineStorage

HOST = "catalog.example.test"
ROOT = f"https://{HOST}"
PDF = b"%PDF-1.7\n"


def policy() -> SourcePolicy:
    return SourcePolicy([HOST], {HOST: ["/catalog"]})


@pytest.mark.parametrize(
    "url",
    [
        "http://catalog.example.test/catalog",
        "https://catalog.example.test:444/catalog",
        "https://catalog.example.test.evil.test/catalog",
        "https://catalog.example.test/catalogue",
        "https://me@catalog.example.test/catalog",
        "https://127.0.0.1/catalog",
        "https://[::1]/catalog",
        "https://catalog.example.test/catalog/%252e%252e",
        "https://catalog.example.test/catalog/%2fprivate",
        "https://catalog.example.test/catalog/%c0%afprivate",
        "https://catalog.example.test/catalog/%ef%bc%8fprivate",
        "https://catalog.example.test/catalog/..;x/private",
        "https://catalog.example.test/catalog/%5cprivate",
        "https://catalog.example.test/catalog/%zz",
        "https://catalog.example.test/catalog/../private",
        "https://catalog.example.test/catalog/?api%5fkey=private",
        "https://catalog.example.test/catalog/?session-id=private",
        "https://catalog.example.test/catalog/?a=one\ntwo",
    ],
)
def test_policy_blocks_unsafe_or_out_of_scope_urls(url):
    with pytest.raises(IngestionError):
        policy().validate(url)


def test_url_resolution_preserves_query_and_drops_fragment():
    assert (
        policy().validate("a?z=2&z=1&a=%2f#fragment", base=ROOT + "/catalog/")
        == ROOT + "/catalog/a?z=2&z=1&a=%2f"
    )
    assert canonicalize_url("https://CATALOG.example.test:443/catalog?") == ROOT + "/catalog?"


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, delay):
        self.value += delay


class Response:
    def __init__(self, status=200, *, data=b"", headers=()):
        self.status = status
        self.parts = deque([data, b""])
        self.headers = headers

    def getheaders(self):
        return self.headers

    def read1(self, length):
        return self.parts.popleft()


@pytest.fixture
def transport(monkeypatch):
    calls = []
    responses: deque[Response] = deque()
    clock = Clock()

    def open_response(host, ip, target, deadline):
        from contextlib import nullcontext

        calls.append((host, ip, target, clock()))
        return nullcontext(responses.popleft())

    def make(
        *,
        resolver=lambda host, timeout: ["93.184.216.34"],
        guard=lambda: None,
        source_policy=None,
        **caps,
    ):
        fetcher = SafeFetcher(
            source_policy or policy(),
            clock=clock,
            sleep=clock.sleep,
            resolver=resolver,
            guard=guard,
            **caps,
        )
        monkeypatch.setattr(fetcher, "_open_response", open_response)
        return fetcher

    return make, responses, calls


def test_root_url_without_slash_preserves_query_through_transport(transport):
    make, responses, calls = transport
    responses.append(Response(404))
    responses.extend(
        Response(data=b"<html></html>", headers=[("Content-Type", "text/html")]) for _ in range(3)
    )
    fetcher = make(source_policy=SourcePolicy([HOST], {HOST: ["/"]}))
    for suffix in ("?catalog=1", "?catalog=2", "?"):
        final, _ = fetcher.fetch_html(ROOT + suffix)
        assert final == ROOT + "/" + suffix
    assert [call[2] for call in calls] == [
        "/robots.txt",
        "/?catalog=1",
        "/?catalog=2",
        "/?",
    ]


def test_robots_merge_wildcard_groups_and_apply_longest_allow(transport):
    make, responses, calls = transport
    responses.extend(
        [
            Response(
                headers=[("Content-Type", "text/plain")],
                data=(
                    b"User-agent: *\nDisallow: /catalog/closed\n"
                    b"Allow: /catalog/closed/open$\n\n"
                    b"User-agent: *\nDisallow: /*?add-to-cart=\nCrawl-delay: 3\n"
                ),
            ),
            Response(data=b"<html>ok</html>", headers=[("Content-Type", "text/html")]),
        ]
    )
    guard_calls = []
    fetcher = make(guard=lambda: guard_calls.append(True))
    for path in ["/catalog/closed", "/catalog/closed/open/another", "/catalog/?add-to-cart=3"]:
        with pytest.raises(IngestionError, match="robots.txt"):
            fetcher.fetch_html(ROOT + path)
    assert fetcher.fetch_html(ROOT + "/catalog/closed/open") == (
        ROOT + "/catalog/closed/open",
        "<html>ok</html>",
    )
    assert [item[2:] for item in calls] == [("/robots.txt", 0), ("/catalog/closed/open", 3)]
    assert len(guard_calls) == 4


@pytest.mark.parametrize(
    "responses_for_robots",
    [Response(403), Response(429), Response(503), Response(data=b"<html>not robots</html>")],
)
def test_robots_errors_deny_content(transport, responses_for_robots):
    make, responses, calls = transport
    responses.append(responses_for_robots)
    with pytest.raises(IngestionError, match="robots.txt"):
        make().fetch_html(ROOT + "/catalog")
    assert [item[2] for item in calls] == ["/robots.txt"]


@pytest.mark.parametrize("address", ["10.0.0.1", "::ffff:127.0.0.1", "fe80::1", "ff02::1"])
def test_any_non_public_dns_answer_blocks_transport(transport, address):
    make, responses, calls = transport
    with pytest.raises(IngestionError):
        make(resolver=lambda host, timeout: ["93.184.216.34", address]).fetch_html(
            ROOT + "/catalog"
        )
    assert not calls


def test_redirect_retry_and_permission_guard_apply_to_every_attempt(transport):
    make, responses, calls = transport
    responses.extend(
        [
            Response(404),
            Response(503, headers=[("Retry-After", "4")]),
            Response(302, headers=[("Location", "/catalog/page")]),
            Response(data=b"ok", headers=[("Content-Type", "text/html")]),
        ]
    )
    guard_calls = []
    assert make(guard=lambda: guard_calls.append(True)).fetch_html(ROOT + "/catalog") == (
        ROOT + "/catalog/page",
        "ok",
    )
    assert [item[2:] for item in calls] == [
        ("/robots.txt", 0),
        ("/catalog", 2),
        ("/catalog", 6),
        ("/catalog/page", 8),
    ]
    assert len(guard_calls) == 8


def test_redirect_is_checked_before_connecting(transport):
    make, responses, calls = transport
    responses.extend(
        [Response(404), Response(302, headers=[("Location", "https://169.254.169.254/")])]
    )
    with pytest.raises(IngestionError):
        make().fetch_html(ROOT + "/catalog")
    assert len(calls) == 2


@pytest.mark.parametrize(
    "headers,data",
    [
        ([("Content-Type", "text/html"), ("Content-Encoding", "gzip")], b"content"),
        ([("Content-Type", "text/html"), ("Content-Length", "20")], b"content"),
        ([("Content-Type", "text/html"), ("Content-Length", "1")], b"content"),
        ([("Content-Type", "text/html"), ("Transfer-Encoding", "gzip")], b"content"),
        ([("Content-Type", "text/plain")], b"content"),
        ([("Content-Type", "text/html")], b"\xff"),
        ([("Content-Type", "text/html; charset=utf-8; charset=latin-1")], b"hello"),
    ],
)
def test_html_rejects_bad_mime_encoding_and_framing(transport, headers, data):
    make, responses, calls = transport
    responses.extend([Response(404), Response(data=data, headers=headers)])
    with pytest.raises(IngestionError):
        make().fetch_html(ROOT + "/catalog")


def test_asset_signature_and_total_byte_limit(transport):
    make, responses, calls = transport
    responses.extend(
        [
            Response(404),
            Response(data=b"<html>", headers=[("Content-Type", "application/pdf")]),
            Response(data=PDF, headers=[("Content-Type", "application/pdf")]),
        ]
    )
    fetcher = make(max_total_bytes=len(PDF))
    with pytest.raises(IngestionError):
        fetcher.fetch_asset(ROOT + "/catalog/fake")
    assert fetcher.total_bytes == len(b"<html>")
    with pytest.raises(IngestionError):
        fetcher.fetch_asset(ROOT + "/catalog/asset")


def test_request_and_wall_caps_include_robots(transport):
    make, responses, calls = transport
    responses.extend([Response(404)])
    fetcher = make(max_requests=1)
    with pytest.raises(IngestionError):
        fetcher.fetch_html(ROOT + "/catalog")
    assert len(calls) == 1
    responses.extend([Response(404)])
    fetcher = make(max_wall_seconds=1)
    with pytest.raises(IngestionError):
        fetcher.fetch_html(ROOT + "/catalog")
    assert len(calls) == 2


def test_pinned_transport_uses_numeric_socket_and_tls_hostname(monkeypatch):
    from apps.catalog.ingestion.http import _PinnedHTTPSConnection

    class FakeSocket:
        def __init__(self, family, kind):
            operations.append((family, kind))

        def settimeout(self, timeout):
            pass

        def connect(self, address):
            operations.append(address)

        def close(self):
            pass

    class FakeContext:
        def wrap_socket(self, sock, *, server_hostname):
            operations.append(server_hostname)
            return sock

    operations: list[object] = []
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8888")
    monkeypatch.setattr(socket, "socket", FakeSocket)
    monkeypatch.setattr(ssl, "create_default_context", FakeContext)
    connection = _PinnedHTTPSConnection(HOST, "93.184.216.34", lambda: 30)
    connection.connect()
    assert operations == [(socket.AF_INET, socket.SOCK_STREAM), ("93.184.216.34", 443), HOST]


def test_quarantine_is_content_addressed_private_and_reuses_bytes(tmp_path: Path):
    root = tmp_path / "private"
    storage = QuarantineStorage(root)
    assert not root.exists()
    digest, key, reused = storage.store(PDF, "application/pdf")
    assert digest == hashlib.sha256(PDF).hexdigest()
    assert key == f"sha256/{digest[:2]}/{digest}.pdf"
    assert not reused
    assert storage.store(PDF, "application/pdf") == (digest, key, True)
    blob = root / key
    assert blob.read_bytes() == PDF
    assert blob.stat().st_mode & 0o777 == 0o600
    assert all(path.stat().st_mode & 0o777 == 0o700 for path in [root, blob.parent])
    blob.write_bytes(b"corrupt")
    with pytest.raises(IngestionError):
        storage.store(PDF, "application/pdf")
    assert blob.read_bytes() == b"corrupt"


def test_quarantine_rejects_public_unsafe_and_symlink_roots(tmp_path: Path):
    public = tmp_path / "public"
    with pytest.raises(IngestionError):
        QuarantineStorage(public / "private", public_roots=[public]).store(PDF, "application/pdf")
    public.mkdir(mode=0o755)
    with pytest.raises(IngestionError):
        QuarantineStorage(public).store(PDF, "application/pdf")
    link = tmp_path / "link"
    link.symlink_to(public, target_is_directory=True)
    with pytest.raises(IngestionError):
        QuarantineStorage(link / "private").store(PDF, "application/pdf")
    assert not (public / "private").exists()


def test_quarantine_cleans_up_failed_atomic_write(tmp_path: Path, monkeypatch):
    import os

    def fail_replace(*args, **kwargs):
        raise OSError("private path should not be exposed")

    root = tmp_path / "private"
    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(IngestionError) as error:
        QuarantineStorage(root).store(PDF, "application/pdf")
    assert "private path" not in str(error.value)
    assert not list(root.rglob("*.tmp"))


def test_robots_matches_specific_product_and_prefers_equal_length_allow(transport):
    make, responses, calls = transport
    responses.extend(
        [
            Response(
                data=(
                    b"User-agent: *\rDisallow: /\r\n"
                    b"User-agent: AgroDetail3D-CatalogBot\nDisallow: /catalog/a\n"
                    b"User-agent: AgroDetail3D-CatalogBot\nAllow: /catalog/%61\n"
                ),
            ),
            Response(data=b"ok", headers=[("Content-Type", "text/html")]),
        ]
    )
    assert make().fetch_html(ROOT + "/catalog/a")[1] == "ok"
    assert [item[2] for item in calls] == ["/robots.txt", "/catalog/a"]


def test_guard_blocks_connect_if_permission_changes_during_dns(transport):
    make, responses, calls = transport
    approved = True

    def resolver(host, timeout):
        nonlocal approved
        approved = False
        return ["93.184.216.34"]

    def guard():
        if not approved:
            raise IngestionError("source_changed", "Разрешение отозвано.")

    with pytest.raises(IngestionError, match="Разрешение отозвано"):
        make(resolver=resolver, guard=guard).fetch_html(ROOT + "/catalog")
    assert not calls


def test_dns_resolution_has_absolute_timeout(monkeypatch):
    from threading import Event

    from apps.catalog.ingestion.http import _resolve

    release = Event()

    def resolve(*args, **kwargs):
        release.wait(1)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    try:
        with pytest.raises(IngestionError) as error:
            _resolve(HOST, 0.01)
        assert error.value.code == "dns_timeout"
    finally:
        release.set()


def test_no_retry_after_tls_certificate_error(transport, monkeypatch):
    make, responses, calls = transport
    fetcher = make()

    def fail_tls(*args):
        calls.append(args)
        raise ssl.SSLCertVerificationError("private endpoint")

    monkeypatch.setattr(fetcher, "_open_response", fail_tls)
    with pytest.raises(IngestionError) as error:
        fetcher.fetch_html(ROOT + "/catalog")
    assert error.value.code == "tls_failed"
    assert "private endpoint" not in error.value.message
    assert [item[2] for item in calls] == ["/robots.txt"]


def test_wall_budget_during_body_streaming(transport):
    make, responses, calls = transport

    class SlowResponse(Response):
        def read1(self, length):
            clock.sleep(5)
            return super().read1(length)

    fetcher = make(max_wall_seconds=6)
    clock = cast(Clock, fetcher._clock)
    responses.extend(
        [Response(404), SlowResponse(data=b"ok", headers=[("Content-Type", "text/html")])]
    )
    with pytest.raises(IngestionError) as error:
        fetcher.fetch_html(ROOT + "/catalog")
    assert error.value.code == "deadline"
    assert fetcher.total_bytes == 2


@pytest.mark.parametrize(
    "body", [b"2\r\nokXX0\r\n\r\n", b"2\r\nok\r\n0\r\n", b"+2\r\nok\r\n0\r\n\r\n"]
)
def test_rejects_malformed_chunk_framing_in_real_response(transport, body):
    from io import BytesIO

    from apps.catalog.ingestion.http import _PinnedHTTPSConnection

    class Server:
        def makefile(self, mode):
            return BytesIO(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/html\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n" + body
            )

    make, responses, calls = transport
    response = _PinnedHTTPSConnection.response_class(cast(socket.socket, Server()))
    response.begin()
    responses.extend([Response(404), response])
    with pytest.raises(IngestionError):
        make().fetch_html(ROOT + "/catalog")
