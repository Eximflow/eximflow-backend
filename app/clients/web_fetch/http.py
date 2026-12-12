"""The real `WebFetcher` over httpx (#169, ADR 0269; limits in `base`).

SSRF: each hop's URL is checked and resolved once with `resolve_outbound_url`; the request goes
to one of the addresses checked, with the original host as Host header and TLS SNI (so the
certificate is still verified for the host), and no name is resolved again. Redirects are followed
by hand, at most `MAX_REDIRECTS`, each hop checked the same way.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable, Iterable
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.clients.web_fetch.base import (
    MAX_BYTES,
    MAX_REDIRECTS,
    ROBOTS_MAX_BYTES,
    TIMEOUT_S,
    FetchedPage,
    FetchRefusal,
    WebFetchError,
    allowed_kind,
)
from app.core import clock
from app.core.url_guard import UnsafeUrlError, resolve_outbound_url

Resolver = Callable[[str], Iterable[str]]
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


def system_resolver(host: str) -> list[str]:
    """Every address the system resolver gives for `host` (blocking; run in a thread)."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [str(info[4][0]) for info in infos]


class _Response:
    def __init__(self, status: int, headers: httpx.Headers, body: bytes, url: str) -> None:
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url


class HttpWebFetcher:
    def __init__(
        self,
        *,
        user_agent: str,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_private: bool = False,
        max_bytes: int = MAX_BYTES,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        self._user_agent = user_agent
        self._resolver = resolver
        self._transport = transport
        self._allow_private = allow_private
        self._max_bytes = max_bytes
        self._timeout_s = timeout_s

    async def fetch(self, url: str) -> FetchedPage:
        try:
            async with asyncio.timeout(self._timeout_s):
                async with httpx.AsyncClient(
                    transport=self._transport,
                    follow_redirects=False,
                    timeout=self._timeout_s,
                    trust_env=False,
                ) as client:
                    await self._check_robots(client, url)
                    response = await self._get(client, url, self._max_bytes, check_type=True)
        except TimeoutError as exc:
            raise WebFetchError(FetchRefusal.TIMEOUT, url) from exc
        if not 200 <= response.status < 300:
            raise WebFetchError(
                FetchRefusal.HTTP_ERROR, f"status {response.status}", status=response.status
            )
        media, kind, charset = allowed_kind(response.headers.get("content-type"))
        return FetchedPage(
            url=url,
            final_url=response.url,
            content_type=media,
            kind=kind,
            charset=charset,
            body=response.body,
            fetched_at=clock.now(),
        )

    async def _addresses(self, url: str) -> tuple[str, list[str]]:
        resolver = self._resolver
        try:
            if resolver is None:
                found = await asyncio.to_thread(
                    lambda: resolve_outbound_url(
                        url, resolver=system_resolver, allow_private=self._allow_private
                    )
                )
            else:
                found = resolve_outbound_url(
                    url, resolver=resolver, allow_private=self._allow_private
                )
        except (UnsafeUrlError, OSError) as exc:
            raise WebFetchError(FetchRefusal.URL_BLOCKED, str(exc)) from exc
        stripped, addresses = found
        return stripped, [str(a) for a in addresses]

    async def _get(
        self, client: httpx.AsyncClient, url: str, max_bytes: int, *, check_type: bool
    ) -> _Response:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            current, addresses = await self._addresses(current)
            target = httpx.URL(current)
            host = target.host
            pinned = target.copy_with(host=addresses[0])
            headers = {"Host": target.netloc.decode("ascii"), "User-Agent": self._user_agent}
            try:
                async with client.stream(
                    "GET", pinned, headers=headers, extensions={"sni_hostname": host}
                ) as response:
                    if response.status_code in _REDIRECTS:
                        location = response.headers.get("location")
                        if not location:
                            raise WebFetchError(
                                FetchRefusal.HTTP_ERROR, "redirect without location"
                            )
                        current = urljoin(current, location)
                        continue
                    if check_type and 200 <= response.status_code < 300:
                        allowed_kind(response.headers.get("content-type"))
                    declared = response.headers.get("content-length")
                    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                        raise WebFetchError(FetchRefusal.TOO_LARGE, f"declared {declared}")
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise WebFetchError(FetchRefusal.TOO_LARGE, f"over {max_bytes}")
                        chunks.append(chunk)
                    return _Response(
                        response.status_code, response.headers, b"".join(chunks), current
                    )
            except httpx.TimeoutException as exc:
                raise WebFetchError(FetchRefusal.TIMEOUT, current) from exc
            except httpx.HTTPError as exc:
                raise WebFetchError(FetchRefusal.HTTP_ERROR, type(exc).__name__) from exc
        raise WebFetchError(FetchRefusal.TOO_MANY_REDIRECTS, url)

    async def _check_robots(self, client: httpx.AsyncClient, url: str) -> None:
        parts = urlsplit(url.strip())
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        try:
            response = await self._get(client, robots_url, ROBOTS_MAX_BYTES, check_type=False)
        except WebFetchError as exc:
            if exc.code in (FetchRefusal.URL_BLOCKED, FetchRefusal.TIMEOUT):
                raise
            # Unreachable or unreadable robots.txt: nothing is allowed (RFC 9309 §2.3.1.4).
            raise WebFetchError(FetchRefusal.ROBOTS_DISALLOWED, f"robots.txt: {exc.code}") from exc
        if 400 <= response.status < 500:
            return  # no robots.txt: everything is allowed (RFC 9309 §2.3.1.3)
        if response.status >= 500 or not 200 <= response.status < 300:
            raise WebFetchError(FetchRefusal.ROBOTS_DISALLOWED, f"robots.txt {response.status}")
        parser = RobotFileParser()
        parser.parse(response.body.decode("utf-8", errors="replace").splitlines())
        agent = self._user_agent.split("/", 1)[0]
        if not parser.can_fetch(agent, url):
            raise WebFetchError(FetchRefusal.ROBOTS_DISALLOWED, url)
