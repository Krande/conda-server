"""HTTP client for upstream addresses that no admin has set.

Browsing, previewing and importing from an upstream fetch a URL chosen by a
signed-in user, so this client only connects to public unicast addresses, plus
the hosts and networks listed in ``upstream.allowed_internal``. For the
host in a mirror's URL, which an admin entered, ``conda_server.mirror`` has a
client without these checks. Once a redirect leaves that host, it takes a
second instance of the client here, so users and mirrors share no connections.

The check sits where the connection is made: the name is resolved, every
address is checked, and the connection goes to a checked address rather than to
the name. Redirects and a DNS answer that changes in between are therefore
covered. TLS still verifies the host name, which httpcore takes from the URL.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
import urllib.request
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx

from conda_server.config import get_settings
from conda_server.logging import get_logger
from conda_server.upstream_limits import CONNECTIONS, MAX_REDIRECTS, TIMEOUT

log = get_logger(__name__)

# Written out rather than left to ``ipaddress.is_global``: that one is true for
# multicast and for IPv4 embedded in NAT64 addresses, and its tables differ
# between Python patch releases.
_REFUSED_V4 = [
    ipaddress.IPv4Network(n)
    for n in (
        "0.0.0.0/8",  # "this network", unspecified
        "10.0.0.0/8",
        "100.64.0.0/10",  # shared (carrier-grade NAT)
        "127.0.0.0/8",
        "168.63.129.16/32",  # Azure's platform endpoint, served to each VM
        "169.254.0.0/16",  # link-local, cloud metadata
        "172.16.0.0/12",
        "192.0.0.0/24",  # IETF protocol assignments
        "192.0.2.0/24",  # documentation
        "192.88.99.0/24",  # deprecated 6to4 relays
        "192.168.0.0/16",
        "198.18.0.0/15",  # benchmarking
        "198.51.100.0/24",  # documentation
        "203.0.113.0/24",  # documentation
        "224.0.0.0/3",  # multicast, reserved, broadcast
    )
]
_GLOBAL_UNICAST_V6 = ipaddress.IPv6Network("2000::/3")
_REFUSED_V6 = [
    ipaddress.IPv6Network(n)
    for n in (
        "2001::/23",  # IETF protocol assignments, Teredo included
        "2001:db8::/32",  # documentation
        "3fff::/20",  # documentation
    )
]
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class UpstreamNotAllowed(ValueError):
    """A user's upstream, or a mirror's redirect, leads to an address the server must not contact.

    A ``ValueError`` like the import's other refusals, and deliberately not an
    ``httpx.HTTPError``: it isn't a failure of the upstream. The message never
    says what the name resolved to.
    """


def _embedded_v4(address: _Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one leads to (mapped, 6to4, NAT64), if any."""
    if isinstance(address, ipaddress.IPv4Address):
        return None
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return address.ipv4_mapped or address.sixtofour


def _is_public(address: _Address) -> bool:
    address = _embedded_v4(address) or address
    if isinstance(address, ipaddress.IPv4Address):
        return not any(address in network for network in _REFUSED_V4)
    return address in _GLOBAL_UNICAST_V6 and not any(address in n for n in _REFUSED_V6)


def _address_allowed(address: _Address) -> bool:
    if _is_public(address):
        return True
    candidates = (address, _embedded_v4(address))
    networks = get_settings().upstream.networks
    return any(c in network for c in candidates if c is not None for network in networks)


def _host_listed(host: str) -> bool:
    return host.lower().rstrip(".") in get_settings().upstream.hosts


def _refusal(host: str) -> UpstreamNotAllowed:
    log.warning("upstream.refused", host=host)
    return UpstreamNotAllowed(
        f"upstream host {host!r} is not allowed: only public addresses are, unless the "
        "server's operator lists the host or its network in upstream.allowed_internal"
    )


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class _CheckedBackend(httpcore.AsyncNetworkBackend):
    """Resolves the host itself and connects only to addresses that pass."""

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            async with asyncio.timeout(timeout):
                addresses = await _resolve(host, port)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("name resolution timed out") from exc
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError(str(exc)) from exc

        if not _host_listed(host):
            addresses = [a for a in addresses if _address_allowed(ipaddress.ip_address(a))]
            if not addresses:
                raise _refusal(host)

        failure: Exception = httpcore.ConnectError("name has no addresses")
        for i, address in enumerate(addresses):
            # An address that doesn't answer leaves time for the ones after it.
            share = None
            if deadline is not None:
                share = max(deadline - time.monotonic(), 0) / (len(addresses) - i)
            try:
                return await self._inner.connect_tcp(
                    address, port, share, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        raise failure

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _DirectTransport(httpx.AsyncHTTPTransport):
    """httpx's transport over a pool that connects through ``_CheckedBackend``.

    Skips the parent's ``__init__``, which has no parameter for the backend.
    Should httpx rename ``_pool``, requests fail instead of going unchecked.
    """

    def __init__(self) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=CONNECTIONS.max_connections,
            max_keepalive_connections=CONNECTIONS.max_keepalive_connections,
            keepalive_expiry=CONNECTIONS.keepalive_expiry,
            network_backend=_CheckedBackend(),
        )


def _proxy_for(url: httpx.URL) -> str | None:
    """The proxy the environment sets for ``url``, honouring ``NO_PROXY``."""
    proxies = urllib.request.getproxies()
    proxy = proxies.get(url.scheme) or proxies.get("all")
    if not proxy or urllib.request.proxy_bypass(url.raw_host.decode("ascii")):
        return None
    return proxy if "://" in proxy else f"http://{proxy}"


class _UpstreamTransport(httpx.AsyncBaseTransport):
    """Sends each request, redirects included, directly or through the proxy.

    A proxy resolves the name and connects by itself, so the address can't be
    checked here. Only listed hosts and allowed literal addresses go that way.
    """

    def __init__(self) -> None:
        self._direct = _DirectTransport()
        self._proxied: dict[str, httpx.AsyncHTTPTransport] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        proxy = _proxy_for(request.url)
        if proxy is None:
            return await self._direct.handle_async_request(request)
        host = request.url.raw_host.decode("ascii")
        if not _host_listed(host):
            try:
                allowed = _address_allowed(ipaddress.ip_address(host))
            except ValueError:
                log.warning("upstream.refused_behind_proxy", host=host)
                raise UpstreamNotAllowed(
                    f"upstream host {host!r} is not allowed: the server uses an outgoing proxy "
                    "and can't check the host's address, so the server's operator has to list "
                    "the host in upstream.allowed_internal"
                ) from None
            if not allowed:
                raise _refusal(host)
        if proxy not in self._proxied:
            self._proxied[proxy] = httpx.AsyncHTTPTransport(proxy=proxy, limits=CONNECTIONS)
        return await self._proxied[proxy].handle_async_request(request)

    async def aclose(self) -> None:
        for transport in (self._direct, *self._proxied.values()):
            await transport.aclose()


def new_checked_client() -> httpx.AsyncClient:
    """A client with connections of its own that makes the checks above. The caller closes it."""
    return httpx.AsyncClient(
        transport=_UpstreamTransport(),
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        timeout=TIMEOUT,
    )


_client: httpx.AsyncClient | None = None


def get_upstream_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = new_checked_client()
    return _client


def set_upstream_client(client: httpx.AsyncClient | None) -> None:
    """Override the module-level client. Tests inject an httpx.MockTransport here."""
    global _client
    _client = client


async def shutdown() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
