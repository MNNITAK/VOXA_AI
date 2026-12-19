"""Requests to user-supplied URLs: SSRF guard with pinned addresses (ARCHITECTURE §8)."""

from __future__ import annotations

import hashlib
import hmac

import httpx
import pytest

from core.utils import outbound
from core.utils.outbound import ResponseTooLarge, UnsafeURL, check_url, is_public, post, sign

PUBLIC = "93.184.215.14"


def reply(status=200, body=b"", **kwargs):
    """A response that is still to be read, as from a real socket."""

    async def chunks():
        yield body

    return httpx.Response(status, content=chunks(), **kwargs)


def resolver(*addresses):
    calls = []

    async def resolve(host, port):
        calls.append((host, port))
        return list(addresses)

    resolve.calls = calls
    return resolve


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
        "224.0.0.1", "255.255.255.255", "198.18.0.1", "::1", "::", "fe80::1", "fe80::1%en0", "fc00::1", "fd00:ec2::254",
        "::ffff:127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe", "2002:7f00:1::", "2001:0:1::1", "nonsense",
        "fec0::1", "feff::1", "192.88.99.1", "::ffff:192.88.99.1",
    ],
)
async def test_private_addresses_are_refused(address):
    assert not is_public(address)
    with pytest.raises(UnsafeURL):
        await post("https://hook.example.com/x", body=b"", headers={}, resolver=resolver(address))


async def test_one_private_answer_among_public_ones_is_enough_to_refuse():
    with pytest.raises(UnsafeURL):
        await post("https://hook.example.com/", body=b"", headers={}, resolver=resolver(PUBLIC, "10.0.0.1"))
    with pytest.raises(UnsafeURL):
        await post("https://hook.example.com/", body=b"", headers={}, resolver=resolver())


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/", "ftp://example.com/", "file:///etc/passwd", "https://", "example.com/x",
        "https://user:pw@example.com/", "https://example.com/#frag", "https://example.com/" + "a" * 2_000,
        "gopher://127.0.0.1:6379/_INFO",
    ],
)
def test_bad_urls_are_refused(url):
    with pytest.raises(UnsafeURL):
        check_url(url)


@pytest.mark.parametrize(
    "url", ["https://127.0.0.1/", "https://[::1]/", "https://2130706433/", "https://0x7f.1/", "https://localhost/"]
)
async def test_spelled_out_internal_hosts_are_refused_with_the_real_resolver(url):
    with pytest.raises(UnsafeURL):
        await post(url, body=b"", headers={})


async def test_the_connection_goes_to_the_address_that_was_checked():
    """DNS rebinding: the name is resolved once, and TLS still checks the name."""
    seen = []

    def handler(request):
        seen.append(request)
        return reply(body=b"ok")

    resolve = resolver(PUBLIC)
    response = await post(
        "https://hook.example.com:8443/path?q=1", body=b"{}", headers={"X-A": "1"},
        resolver=resolve, transport=httpx.MockTransport(handler),
    )
    assert (response.status, response.content) == (200, b"ok")
    assert resolve.calls == [("hook.example.com", 8443)]
    (request,) = seen
    assert str(request.url) == f"https://{PUBLIC}:8443/path?q=1"
    assert request.headers["host"] == "hook.example.com:8443"
    assert request.extensions["sni_hostname"] == "hook.example.com"


async def test_redirects_are_not_followed_and_size_is_capped(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return reply(302, headers={"location": "https://169.254.169.254/"})

    redirected = await post(
        "https://hook.example.com/", body=b"", headers={}, resolver=resolver(PUBLIC),
        transport=httpx.MockTransport(handler),
    )
    assert redirected.status == 302 and len(seen) == 1

    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(ResponseTooLarge):
        await post(
            "https://hook.example.com/", body=b"", headers={}, resolver=resolver(PUBLIC),
            transport=httpx.MockTransport(lambda r: reply(body=b"x" * 11)),
        )


def test_signature():
    headers = sign("s3cret", 1_700_000_000, b'{"a":1}')
    expected = hmac.new(b"s3cret", b'1700000000.{"a":1}', hashlib.sha256).hexdigest()
    assert headers == {"X-Voxa-Timestamp": "1700000000", "X-Voxa-Signature": f"v1={expected}"}
