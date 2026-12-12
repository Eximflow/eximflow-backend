"""`WebFetcher` limits (#169 AC5): SSRF guard on every hop with pinned addresses, robots.txt,
5 MB / 20 s limits and the content-type allow-list. Hermetic: httpx's MockTransport and an
injected resolver, no network."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable

import httpx
import pytest

from app.clients.web_fetch.base import ContentKind, FetchRefusal, WebFetchError
from app.clients.web_fetch.fake import FakePage, FakeWebFetcher
from app.clients.web_fetch.http import HttpWebFetcher
from app.clients.web_fetch.text import page_text

PUBLIC = "93.184.216.34"
UA = "EximFlowRegWatch/1.0 (+https://eximflow.example/regwatch)"
PAGE = b"<html><body><h1>Notice 7</h1><p>Proceeds within nine months.</p></body></html>"

Handler = Callable[[httpx.Request], httpx.Response]


def resolver(table: dict[str, list[str]] | None = None) -> Callable[[str], Iterable[str]]:
    def resolve(host: str) -> list[str]:
        return (table or {}).get(host, [PUBLIC])

    return resolve


def fetcher(handler: Handler, **kw: object) -> tuple[HttpWebFetcher, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    args: dict[str, object] = {"user_agent": UA, "resolver": resolver(), **kw}
    return HttpWebFetcher(transport=httpx.MockTransport(record), **args), seen  # type: ignore[arg-type]


def site(
    page: bytes = PAGE,
    *,
    content_type: str = "text/html; charset=utf-8",
    robots: tuple[int, bytes] = (404, b""),
) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(robots[0], content=robots[1])
        return httpx.Response(200, content=page, headers={"content-type": content_type})

    return handle


async def refusal(
    f: HttpWebFetcher, url: str = "https://regulator.example/notices"
) -> FetchRefusal:
    with pytest.raises(WebFetchError) as exc:
        await f.fetch(url)
    return exc.value.code


async def test_ac5_fetch_limits_ops_only() -> None:
    """The client half of AC5 (the operator-only API half is in tests/integration/ops)."""
    # A normal page: read, pinned to the checked address, original host as Host and SNI.
    f, seen = fetcher(site())
    page = await f.fetch("https://regulator.example/notices")
    assert page.kind is ContentKind.HTML
    assert page.body == PAGE
    assert page.content_type == "text/html"
    assert page.charset == "utf-8"
    req = seen[-1]
    assert req.url.host == PUBLIC
    assert req.headers["host"] == "regulator.example"
    assert req.extensions["sni_hostname"] == "regulator.example"
    assert req.headers["user-agent"] == UA
    assert [r.url.path for r in seen] == ["/robots.txt", "/notices"]

    # SSRF: internal names, private addresses, http and credentials never get a request.
    for url in (
        "https://localhost/x",
        "https://169.254.169.254/latest/meta-data",
        "http://regulator.example/x",
        "https://user:pw@regulator.example/x",
        "https://metadata.google.internal/x",
    ):
        f, seen = fetcher(site())
        assert await refusal(f, url) is FetchRefusal.URL_BLOCKED
        assert seen == []
    # A public name that resolves to a private address (DNS rebinding) is refused too.
    f, seen = fetcher(site(), resolver=resolver({"regulator.example": ["10.0.0.5"]}))
    assert await refusal(f) is FetchRefusal.URL_BLOCKED
    assert seen == []

    # robots.txt disallowing the page: no page request.
    f, seen = fetcher(site(robots=(200, b"User-agent: *\nDisallow: /notices\n")))
    assert await refusal(f) is FetchRefusal.ROBOTS_DISALLOWED
    assert [r.url.path for r in seen] == ["/robots.txt"]
    # ... a 5xx robots.txt allows nothing; another path is allowed.
    f, _ = fetcher(site(robots=(503, b"")))
    assert await refusal(f) is FetchRefusal.ROBOTS_DISALLOWED
    f, _ = fetcher(site(robots=(200, b"User-agent: *\nDisallow: /private\n")))
    assert (await f.fetch("https://regulator.example/notices")).body == PAGE

    # Size: declared or streamed over the limit.
    f, _ = fetcher(site(b"x" * 2048), max_bytes=1024)
    assert await refusal(f) is FetchRefusal.TOO_LARGE

    # Content type outside html/pdf/xml/json.
    f, _ = fetcher(site(b"MZ...", content_type="application/octet-stream"))
    assert await refusal(f) is FetchRefusal.CONTENT_TYPE_NOT_ALLOWED

    # Time: the whole fetch is bounded.
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, content=PAGE, headers={"content-type": "text/html"})

    slow_fetcher = HttpWebFetcher(
        user_agent=UA, resolver=resolver(), transport=httpx.MockTransport(slow), timeout_s=0.05
    )
    assert await refusal(slow_fetcher) is FetchRefusal.TIMEOUT


async def test_redirects_are_checked_on_every_hop() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.headers["host"] == "regulator.example":
            return httpx.Response(302, headers={"location": "https://internal.example/admin"})
        return httpx.Response(200, content=PAGE, headers={"content-type": "text/html"})

    f, seen = fetcher(handle, resolver=resolver({"internal.example": ["192.168.1.10"]}))
    assert await refusal(f) is FetchRefusal.URL_BLOCKED
    assert all(r.headers["host"] != "internal.example" for r in seen)

    def loop(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "/again"})

    f, _ = fetcher(loop)
    assert await refusal(f) is FetchRefusal.TOO_MANY_REDIRECTS


async def test_http_errors_are_refusals() -> None:
    def gone(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404 if request.url.path == "/robots.txt" else 500)

    f, _ = fetcher(gone)
    with pytest.raises(WebFetchError) as exc:
        await f.fetch("https://regulator.example/notices")
    assert exc.value.code is FetchRefusal.HTTP_ERROR
    assert exc.value.status == 500


async def test_fake_fetcher_applies_the_same_limits() -> None:
    fake = FakeWebFetcher(max_bytes=10)
    fake.set("https://regulator.example/a", FakePage(b"short"))
    fake.set("https://regulator.example/b", FakePage(b"x" * 11))
    fake.set("https://regulator.example/c", FakePage(b"{}", content_type="image/png"))
    assert (await fake.fetch("https://regulator.example/a")).body == b"short"
    for url, code in (
        ("https://regulator.example/b", FetchRefusal.TOO_LARGE),
        ("https://regulator.example/c", FetchRefusal.CONTENT_TYPE_NOT_ALLOWED),
        ("https://127.0.0.1/a", FetchRefusal.URL_BLOCKED),
    ):
        with pytest.raises(WebFetchError) as exc:
            await fake.fetch(url)
        assert exc.value.code is code


def test_page_text_is_stable_across_markup() -> None:
    a = page_text(
        ContentKind.HTML, b"<p>Proceeds within <b>nine</b>   months.</p><script>x=1</script>"
    )
    b = page_text(ContentKind.HTML, b"<div>\n  Proceeds within nine months.\n</div>")
    assert a == b == "Proceeds within nine months."
    assert page_text(ContentKind.JSON, b'{"a": 1}') == '{"a": 1}'
    assert page_text(ContentKind.PDF, b"not a pdf") == ""
