"""SSRF 安全取图 tests/test_safe_fetch.py：全程 MockTransport + 桩 DNS，不走真实网络。"""

from unittest.mock import AsyncMock

import httpx
import pytest

from services import safe_fetch
from services.image_utils import fetch_bytes
from services.safe_fetch import FetchTooLarge, UnsafeURL, fetch_url_bytes

PUBLIC_IP = ["93.184.216.34"]


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        safe_fetch, "_resolve_host", AsyncMock(return_value=PUBLIC_IP)
    )


def _transport(handler):
    return httpx.MockTransport(handler)


def test_http_scheme_rejected():
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("http://example.com/x.png"))


def test_literal_private_ip_rejected(monkeypatch):
    monkeypatch.setattr(
        safe_fetch, "_resolve_host", AsyncMock(return_value=["127.0.0.1"])
    )
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("https://127.0.0.1/admin"))


def test_link_local_metadata_rejected(monkeypatch):
    monkeypatch.setattr(
        safe_fetch, "_resolve_host", AsyncMock(return_value=["169.254.169.254"])
    )
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("https://169.254.169.254/latest/meta-data/"))


def test_dns_to_private_ip_rejected(monkeypatch):
    monkeypatch.setattr(
        safe_fetch, "_resolve_host", AsyncMock(return_value=["10.1.2.3"])
    )
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("https://evil.example.com/x.png"))


def test_non_443_port_rejected(monkeypatch):
    _public_dns(monkeypatch)
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("https://example.com:8443/x.png"))


def test_public_url_ok(monkeypatch):
    _public_dns(monkeypatch)
    transport = _transport(lambda req: httpx.Response(200, content=b"PNGDATA"))
    assert _run(fetch_url_bytes("https://example.com/x.png", transport=transport)) == b"PNGDATA"


def test_content_length_over_limit(monkeypatch):
    _public_dns(monkeypatch)
    transport = _transport(
        lambda req: httpx.Response(
            200, content=b"x" * 100, headers={"content-length": "100"}
        )
    )
    with pytest.raises(FetchTooLarge):
        _run(fetch_url_bytes("https://example.com/big.png", max_bytes=10, transport=transport))


def test_streaming_body_over_limit(monkeypatch):
    _public_dns(monkeypatch)

    class ChunkStream(httpx.AsyncByteStream):
        def __aiter__(self):
            async def gen():
                yield b"a" * 6
                yield b"b" * 6

            return gen()

    transport = _transport(
        lambda req: httpx.Response(200, stream=ChunkStream())
    )
    with pytest.raises(FetchTooLarge):
        _run(fetch_url_bytes("https://example.com/chunked.png", max_bytes=10, transport=transport))


def test_redirect_to_private_ip_rejected(monkeypatch):
    async def fake_resolve(host):
        return ["10.0.0.1"] if host == "10.0.0.1" else PUBLIC_IP

    monkeypatch.setattr(safe_fetch, "_resolve_host", fake_resolve)
    transport = _transport(
        lambda req: httpx.Response(302, headers={"location": "https://10.0.0.1/secret"})
    )
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("https://example.com/x.png", transport=transport))


def test_redirect_chain_too_long(monkeypatch):
    _public_dns(monkeypatch)
    transport = _transport(
        lambda req: httpx.Response(302, headers={"location": "https://example.com/next"})
    )
    with pytest.raises(UnsafeURL):
        _run(fetch_url_bytes("https://example.com/x.png", transport=transport))


def test_redirect_to_public_url_followed(monkeypatch):
    _public_dns(monkeypatch)

    def handler(req):
        if req.url.path == "/x.png":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/y.png"})
        return httpx.Response(200, content=b"REDIRECTED")

    assert (
        _run(fetch_url_bytes("https://example.com/x.png", transport=_transport(handler)))
        == b"REDIRECTED"
    )


def test_non_200_raises(monkeypatch):
    _public_dns(monkeypatch)
    transport = _transport(lambda req: httpx.Response(404, content=b"nope"))
    with pytest.raises(RuntimeError, match="404"):
        _run(fetch_url_bytes("https://example.com/x.png", transport=transport))


def test_image_utils_fetch_bytes_rejects_http():
    with pytest.raises(UnsafeURL):
        _run(fetch_bytes("http://example.com/x.png"))


def _run(coro):
    import asyncio

    return asyncio.run(coro)
