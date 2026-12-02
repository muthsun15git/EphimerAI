"""Outbound HTTP for the API connector, hardened against server-side request forgery.

The assistant makes requests to addresses people type in, so every request is checked and pinned:

- only http and https, no credentials in the URL, sensible ports;
- the host is resolved *here*, every resolved address must be public (not loopback, private, link-local such as the
  cloud metadata address, carrier-grade NAT, multicast or reserved), and the connection is then made to that exact address.
  Because it connects to the address that was checked, a DNS answer that changes afterwards (DNS rebinding) can't redirect it.
  TLS still verifies the certificate against the real host name;
- odd spellings of an address (decimal, hex, octal, IPv4-in-IPv6) are caught because the check is on what the name
  resolves to, not on how it is written;
- redirects are followed by hand, at most a few, only to the same host, and each hop is checked again;
- the response is read with a size cap and a time limit.

An administrator can allow specific internal hosts (`API_ALLOWED_HOSTS`: names, addresses or CIDR ranges) for APIs that
really live on the private network. People can't grant that to themselves.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import SplitResult, urljoin, urlsplit

import httpx

MAX_REDIRECTS = 3
Resolver = Callable[[str, int], Awaitable[list[str]]]


class UrlBlocked(Exception):
    """The address isn't allowed. The message is safe to show."""


class FetchError(Exception):
    """The request failed. The message is safe to show (it never contains the URL's query or any credential)."""


@dataclass
class Fetched:
    status: int
    headers: dict[str, str]
    body: bytes
    truncated: bool
    url: str


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise FetchError(f"Couldn't find the server '{host}'.") from None
    seen: list[str] = []
    for info in infos:
        ip = info[4][0].split("%")[0]
        if ip not in seen:
            seen.append(ip)
    return seen


def _ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    ip = ipaddress.ip_address(text)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def ip_is_public(text: str) -> bool:
    try:
        ip = _ip(text)
    except ValueError:
        return False
    return ip.is_global and not ip.is_multicast


def parse_allowlist(raw: str) -> list[str]:
    return [p.strip().lower() for p in (raw or "").replace(";", ",").split(",") if p.strip()]


def _allowed(host: str, ips: list[str], allow: list[str]) -> bool:
    """True when the administrator allowed this host name, or every address it resolves to."""
    if host.lower() in allow:
        return True
    nets = []
    for entry in allow:
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return bool(nets) and all(any(_ip(ip) in n for n in nets) for ip in ips)


def check_url(url: str) -> SplitResult:
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise UrlBlocked("That isn't a valid web address.") from None
    if parts.scheme not in ("http", "https"):
        raise UrlBlocked("Only http:// and https:// addresses are allowed.")
    if not parts.hostname:
        raise UrlBlocked("The address has no host name.")
    if parts.username or parts.password or "@" in parts.netloc:
        raise UrlBlocked("Web addresses with a user name or password in them aren't allowed; enter credentials separately.")
    if port is not None and not 1 <= port <= 65535:
        raise UrlBlocked("That port number isn't valid.")
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise UrlBlocked("The address contains characters that aren't allowed.")
    return parts


async def pin(url: str, allow: list[str], resolver: Resolver = system_resolver) -> tuple[SplitResult, str]:
    """Validate a URL and return it with the one public address it will be fetched from."""
    parts = check_url(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    ips = await resolver(host, port)
    if not ips:
        raise FetchError(f"Couldn't find the server '{host}'.")
    if not _allowed(host, ips, allow) and not all(ip_is_public(ip) for ip in ips):
        raise UrlBlocked(
            f"'{host}' points to a private or internal address, which the assistant isn't allowed to call. "
            "Ask your administrator to allow it (API_ALLOWED_HOSTS) if it's meant to be reachable.")
    return parts, ips[0]


def _netloc_for(ip: str, port: int | None) -> str:
    return (f"[{ip}]" if ":" in ip else ip) + (f":{port}" if port else "")


async def fetch(
    method: str, url: str, *, headers: dict[str, str] | None = None, json: object = None, content: bytes | None = None,
    allow: list[str] | None = None, timeout: float = 20.0, max_bytes: int = 1_048_576, resolver: Resolver = system_resolver,
    max_redirects: int = MAX_REDIRECTS,
) -> Fetched:
    allow = allow or []
    first_host = (check_url(url).hostname or "").lower()
    method = method.upper()
    for hop in range(max_redirects + 1):
        parts, ip = await pin(url, allow, resolver)
        host = (parts.hostname or "").lower()
        if host != first_host:
            raise UrlBlocked("The server tried to send the request to a different host, which isn't allowed.")
        target = parts._replace(netloc=_netloc_for(ip, parts.port)).geturl()
        send_headers = {**(headers or {}), "Host": parts.netloc.rsplit("@", 1)[-1]}
        extensions = {"sni_hostname": host} if parts.scheme == "https" else {}
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as http:
                async with http.stream(method, target, headers=send_headers, json=json if content is None else None,
                                       content=content, extensions=extensions) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        if hop == max_redirects:
                            raise FetchError("Too many redirects.")
                        url = urljoin(url, resp.headers["location"])
                        if urlsplit(url).scheme == "http" and parts.scheme == "https":
                            raise UrlBlocked("The server tried to redirect from https to plain http.")
                        if resp.status_code in (301, 302, 303) and method != "HEAD":
                            method, json, content = "GET", None, None
                        continue
                    body, truncated = bytearray(), False
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            body, truncated = body[:max_bytes], True
                            break
                    return Fetched(resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, bytes(body), truncated, url)
        except (UrlBlocked, FetchError):
            raise
        except httpx.TimeoutException:
            raise FetchError(f"The server didn't answer within {timeout:.0f} seconds.") from None
        except httpx.ConnectError:
            raise FetchError(f"Couldn't connect to '{host}'.") from None
        except httpx.HTTPError as exc:  # never include str(exc): it can hold the URL with its query string
            raise FetchError(f"The request failed ({type(exc).__name__}).") from None
    raise FetchError("Too many redirects.")
