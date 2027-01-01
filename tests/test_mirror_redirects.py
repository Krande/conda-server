"""Redirects of a mirror: free within its own host, checked once they leave it.

HTTP servers on 127.0.0.1 stand in for every host. ``_Hosts`` makes up the
names: the mirror's own host is looked up by the system's resolver, a checked
one by ``upstream_client._resolve``.
"""

from __future__ import annotations

import gzip
import socket
from http.server import BaseHTTPRequestHandler

import httpcore
import httpx
import pytest

from conda_server import mirror, upstream_client
from conda_server import storage as storage_module
from conda_server.config import UpstreamSettings, get_settings
from conda_server.db import get_sessionmaker
from conda_server.models import Channel
from conda_server.storage import LocalStore, ObstoreStorage
from conda_server.upstream_client import get_upstream_client
from tests.conftest import LocalServer
from tests.test_upstream_addresses import PUBLIC, _Network
from tests.test_upstream_limits import KIB, MIB, Body

PRIVATE = "10.0.0.1"
PACKAGE = "/linux-64/demo-1.0-0.conda"
SHARD = f"/linux-64/{'a' * 64}.msgpack.zst"
REPODATA = "/linux-64/repodata.json"
INDEX = "/linux-64/repodata_shards.msgpack.zst"

# HEAD of repodata is answered without asking the upstream.
REQUESTS = [
    ("GET", PACKAGE),
    ("GET", SHARD),
    ("GET", REPODATA),
    ("GET", INDEX),
    ("HEAD", PACKAGE),
    ("HEAD", SHARD),
]
every_request = pytest.mark.parametrize(("method", "path"), REQUESTS)


class _KeepAliveServer(LocalServer):
    """Leaves connections open, and counts them."""

    def __init__(self) -> None:
        super().__init__()
        self.connections = 0
        self.headers: dict[str, dict[str, str]] = {}
        outer = self

        class Handler(self._httpd.RequestHandlerClass):  # type: ignore[misc, name-defined]
            protocol_version = "HTTP/1.1"

            def end_headers(self) -> None:
                for name, value in outer.headers.get(self.path, {}).items():
                    self.send_header(name, value)
                super().end_headers()

            def setup(self) -> None:
                outer.connections += 1
                BaseHTTPRequestHandler.setup(self)

        self._httpd.RequestHandlerClass = Handler
        self._httpd.daemon_threads = True
        self._httpd.block_on_close = False


class _Hosts(_Network):
    """Adds the system's resolver, which knows the same names."""

    def __init__(self) -> None:
        super().__init__()
        self.names = {
            "public.example": [[PUBLIC]],
            "other.example": [[PUBLIC]],
            "internal.example": [[PRIVATE]],
        }
        self.system_lookups: list[str] = []
        self._getaddrinfo = socket.getaddrinfo

    def getaddrinfo(self, host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in self.names:
            self.system_lookups.append(name)
            host = "127.0.0.1"
        return self._getaddrinfo(host, *args, **kwargs)


@pytest.fixture
def servers():
    started = [_KeepAliveServer(), _KeepAliveServer(), _KeepAliveServer()]
    yield started
    for server in started:
        server.close()


@pytest.fixture
def hosts(monkeypatch):
    net = _Hosts()
    monkeypatch.setattr(upstream_client, "_resolve", net.resolve)
    monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: net)
    monkeypatch.setattr(socket, "getaddrinfo", net.getaddrinfo)
    return net


@pytest.fixture
def allow(app, monkeypatch):
    def _allow(*entries: str) -> None:
        checked = UpstreamSettings(allowed_internal=list(entries))
        monkeypatch.setattr(get_settings(), "upstream", checked)

    return _allow


@pytest.fixture
def reports(monkeypatch):
    sent: list[object] = []
    monkeypatch.setattr(mirror, "report_exception", lambda *a, **kw: sent.append(a))
    return sent


@pytest.fixture(autouse=True)
async def store(app, tmp_path, monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    storage_module.set_storage(ObstoreStorage(LocalStore(str(tmp_path)), supports_signing=False))
    mirror.set_http_client(None)
    yield tmp_path
    await mirror.shutdown()
    await upstream_client.shutdown()
    storage_module.reset_storage()


async def _mirror(url: str, name: str = "mir") -> None:
    async with get_sessionmaker()() as session:
        session.add(Channel(name=name, storage_prefix=name, mirror_url=url, mirror_cache_seconds=0))
        await session.commit()


def _stored(store) -> list[str]:
    return [p.name for p in store.rglob("*") if p.is_file()]


def _assert_served(resp, method: str, body: bytes = b"content") -> None:
    assert resp.status_code == 200, resp.text
    if method == "GET":
        assert resp.content == body
    else:
        assert resp.headers["content-length"] == str(len(body))


@every_request
async def test_redirect_to_a_private_address_is_refused(
    client, hosts, servers, store, reports, caplog, method, path
):
    upstream, internal, _ = servers
    upstream.redirects[f"/c{path}"] = f"http://internal.example:{internal.port}/x"
    internal.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")

    resp = await client.request(method, f"/mir{path}")

    assert internal.requests == []
    assert resp.status_code == 502
    assert upstream.requests == [f"/c{path}"]
    assert _stored(store) == []
    assert reports == []
    assert PRIVATE not in resp.text
    [record] = [r for r in caplog.records if "mirror.redirect_refused" in r.getMessage()]
    assert record.levelname == "WARNING"
    assert "internal.example" in record.getMessage()
    assert "upstream.allowed_internal" in record.getMessage()
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize("entry", ["internal.example", "10.0.0.0/8"])
@every_request
async def test_redirect_to_a_listed_host_or_network_is_followed(
    client, hosts, servers, allow, entry, method, path
):
    allow(entry)
    upstream, internal, _ = servers
    upstream.redirects[f"/c{path}"] = f"http://internal.example:{internal.port}/x"
    internal.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")

    _assert_served(await client.request(method, f"/mir{path}"), method)
    # To the address that was checked, after one lookup.
    assert hosts.connected == [PRIVATE]
    assert hosts.lookups == ["internal.example"]


@every_request
async def test_internal_mirror_needs_no_listing(client, hosts, servers, method, path):
    servers[0].objects[f"/c{path}"] = b"content"
    await _mirror(f"http://internal.example:{servers[0].port}/c")
    _assert_served(await client.request(method, f"/mir{path}"), method)


@every_request
async def test_internal_mirror_may_redirect_to_itself(client, hosts, servers, method, path):
    first, second, _ = servers
    first.redirects[f"/c{path}"] = "/moved"
    first.redirects["/moved"] = f"http://internal.example:{second.port}/x"
    second.objects["/x"] = b"content"
    await _mirror(f"http://internal.example:{first.port}/c")
    _assert_served(await client.request(method, f"/mir{path}"), method)
    assert hosts.lookups == []


@pytest.mark.parametrize(
    ("own", "location"),
    [
        ("http://internal.example", "https://internal.example/x"),
        ("http://internal.example:8080", "http://internal.example/x"),
        ("http://internal.example", "http://INTERNAL.Example./x"),
        ("http://Internal.example.", "http://internal.example/x"),
        ("http://10.0.0.1", "https://10.0.0.1:8443/x"),
        ("http://[fd00::a]", "http://[FD00:0:0::000A]:8080/x"),
    ],
)
async def test_own_host_in_another_spelling(client, hosts, own, location):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x":
            return httpx.Response(200, content=b"content")
        return httpx.Response(302, headers={"Location": location})

    transport = httpx.MockTransport(handler)
    mirror.set_http_client(httpx.AsyncClient(transport=transport, follow_redirects=True))
    await _mirror(own)
    _assert_served(await client.get(f"/mir{PACKAGE}"), "GET")
    assert hosts.lookups == []


@pytest.mark.parametrize(
    "host", ["sub.internal.example", "example", "internal.example.other.example", "10.0.0.1"]
)
async def test_similar_name_is_another_host(client, hosts, servers, host):
    hosts.names[host] = [[PRIVATE]]
    upstream, internal, _ = servers
    upstream.redirects[f"/c{PACKAGE}"] = f"http://{host}:{internal.port}/x"
    await _mirror(f"http://internal.example:{upstream.port}/c")
    assert (await client.get(f"/mir{PACKAGE}")).status_code == 502
    assert internal.requests == []
    assert hosts.lookups == [host]


@every_request
async def test_redirect_to_another_public_host_is_followed(client, hosts, servers, method, path):
    upstream, other, _ = servers
    upstream.redirects[f"/c{path}"] = f"http://other.example:{other.port}/x"
    other.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")
    _assert_served(await client.request(method, f"/mir{path}"), method)
    assert hosts.connected == [PUBLIC]


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_second_hop_is_checked(client, hosts, servers, store, method):
    upstream, other, internal = servers
    upstream.redirects[f"/c{PACKAGE}"] = f"http://other.example:{other.port}/y"
    other.redirects["/y"] = f"http://internal.example:{internal.port}/x"
    internal.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")
    assert (await client.request(method, f"/mir{PACKAGE}")).status_code == 502
    assert other.requests == ["/y"]
    assert internal.requests == []
    assert _stored(store) == []


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_hop_back_to_the_own_host_is_trusted_again(client, hosts, servers, method):
    own, other, _ = servers
    own.redirects[f"/c{PACKAGE}"] = f"http://other.example:{other.port}/y"
    other.redirects["/y"] = f"http://internal.example:{own.port}/x"
    own.objects["/x"] = b"content"
    await _mirror(f"http://internal.example:{own.port}/c")
    _assert_served(await client.request(method, f"/mir{PACKAGE}"), method)
    assert hosts.lookups == ["other.example"]


@pytest.mark.parametrize("location", ["/loop", "http://other.example:{port}/loop"])
async def test_endless_redirects_end(client, hosts, servers, location):
    upstream = servers[0]
    location = location.format(port=upstream.port)
    upstream.redirects = {f"/c{PACKAGE}": location, "/loop": location}
    await _mirror(f"http://public.example:{upstream.port}/c")
    assert (await client.get(f"/mir{PACKAGE}")).status_code == 502
    # httpx's limit of 20 redirects, after the first request.
    assert len(upstream.requests) == 21


async def test_cached_repodata_is_served_when_a_redirect_is_refused(
    client, hosts, servers, reports
):
    upstream, internal, _ = servers
    upstream.objects[f"/c{REPODATA}"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")
    _assert_served(await client.get(f"/mir{REPODATA}"), "GET")

    del upstream.objects[f"/c{REPODATA}"]
    upstream.redirects[f"/c{REPODATA}"] = f"http://internal.example:{internal.port}/x"
    internal.objects["/x"] = b"replaced"
    _assert_served(await client.get(f"/mir{REPODATA}"), "GET")
    assert internal.requests == []
    assert reports == []


async def test_connection_of_a_trusted_host_is_not_reused_for_a_redirect(client, hosts, servers):
    """Channel A mirrors the host that channel B's upstream redirects to."""
    upstream, internal, _ = servers
    internal.objects = {f"/a{PACKAGE}": b"content", f"/a{SHARD}": b"content", "/x": b"content"}
    upstream.redirects[f"/b{PACKAGE}"] = f"http://internal.example:{internal.port}/x"
    await _mirror(f"http://internal.example:{internal.port}/a", "a")
    await _mirror(f"http://public.example:{upstream.port}/b", "b")

    _assert_served(await client.get(f"/a{PACKAGE}"), "GET")
    assert (await client.get(f"/b{PACKAGE}")).status_code == 502
    _assert_served(await client.get(f"/a{SHARD}"), "GET")
    assert internal.requests == [f"/a{PACKAGE}", f"/a{SHARD}"]
    # A's connection was open, and usable, all the time.
    assert internal.connections == 1


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_connections_are_kept_for_the_next_request(client, hosts, servers, method):
    upstream, other, _ = servers
    for path in (PACKAGE, SHARD):
        upstream.redirects[f"/c{path}"] = f"http://other.example:{other.port}/x"
    other.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")
    for path in (PACKAGE, SHARD):
        _assert_served(await client.request(method, f"/mir{path}"), method)
    assert (upstream.connections, other.connections) == (1, 1)


async def test_users_and_redirects_share_no_connection(client, hosts, servers):
    upstream, other, _ = servers
    upstream.redirects[f"/c{PACKAGE}"] = f"http://other.example:{other.port}/x"
    other.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")
    _assert_served(await client.get(f"/mir{PACKAGE}"), "GET")
    for _ in range(2):
        await get_upstream_client().get(f"http://other.example:{other.port}/x")
    assert other.connections == 2


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_behind_a_proxy_another_host_has_to_be_listed(
    client, hosts, servers, store, allow, monkeypatch, method
):
    """The proxy makes the connection, so the address can't be checked."""
    proxy = servers[0]
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.port}")
    monkeypatch.setattr(httpcore, "AnyIOBackend", type(hosts._backend))
    own = f"http://public.example/c{PACKAGE}"
    proxy.redirects[own] = "http://other.example/x"
    proxy.objects["http://other.example/x"] = b"content"
    await _mirror("http://public.example/c")

    assert (await client.request(method, f"/mir{PACKAGE}")).status_code == 502
    assert proxy.requests == [own]
    assert _stored(store) == []

    allow("other.example")
    _assert_served(await client.request(method, f"/mir{PACKAGE}"), method)
    assert proxy.requests == [own, own, "http://other.example/x"]


async def test_hosts_exempt_from_the_proxy(client, hosts, servers, monkeypatch):
    """The own host is connected to directly, another one directly and checked."""
    upstream, internal, proxy = servers
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.port}")
    monkeypatch.setenv("no_proxy", "public.example,internal.example")
    upstream.objects[f"/c{SHARD}"] = b"content"
    upstream.redirects[f"/c{PACKAGE}"] = f"http://internal.example:{internal.port}/x"
    await _mirror(f"http://public.example:{upstream.port}/c")
    _assert_served(await client.get(f"/mir{SHARD}"), "GET")
    assert (await client.get(f"/mir{PACKAGE}")).status_code == 502
    assert hosts.lookups == ["internal.example"]
    assert internal.requests == proxy.requests == []


async def test_shutdown_closes_both_clients(client, hosts, servers):
    upstream, other, _ = servers
    upstream.redirects[f"/c{PACKAGE}"] = f"http://other.example:{other.port}/x"
    other.objects["/x"] = b"content"
    await _mirror(f"http://public.example:{upstream.port}/c")
    await client.get(f"/mir{PACKAGE}")
    clients = [mirror._get_client(), mirror._get_redirect_client()]
    await mirror.shutdown()
    assert [c.is_closed for c in clients] == [True, True]


class _TwoHosts:
    """The mirror's own host redirects to another one, which redirects within itself.

    Each hop has a client of its own here, as in the server, and a large body.
    """

    def __init__(self, monkeypatch, first: str, second: str = "https://other.example/y") -> None:
        self.locations = {f"/c{PACKAGE}": first, "/x": second}
        self.bodies: list[Body] = []
        self.own: list[httpx.Request] = []
        self.other: list[httpx.Request] = []
        mirror.set_http_client(self._client(self.own))
        monkeypatch.setattr(mirror, "_redirect_client", self._client(self.other))

    def _client(self, seen: list[httpx.Request]) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            location = self.locations.get(request.url.path)
            if location is None:
                return httpx.Response(200, content=b"content")
            self.bodies.append(Body(bytes(4 * MIB)))
            return httpx.Response(302, headers={"Location": location}, stream=self.bodies[-1])

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_body_of_each_redirect_is_read_to_its_limit_only(client, monkeypatch, method):
    hosts = _TwoHosts(monkeypatch, "https://other.example/x")
    await _mirror("https://public.example/c")
    _assert_served(await client.request(method, f"/mir{PACKAGE}"), method)
    assert [r.url.path for r in hosts.own] == [f"/c{PACKAGE}"]
    assert [r.url.path for r in hosts.other] == ["/x", "/y"]
    assert len(hosts.bodies) == 2
    for body in hosts.bodies:
        assert body.read <= 128 * KIB
        assert body.closed


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("host", ["public.example", "other.example"])
async def test_headers_of_each_hop(client, monkeypatch, method, host):
    """Only gzip is asked for, and credentials in a redirect's address aren't sent."""
    hosts = _TwoHosts(monkeypatch, f"https://a:b@{host}/x", f"https://a:b@{host}/y")
    await _mirror("https://public.example/c")
    _assert_served(await client.request(method, f"/mir{PACKAGE}"), method)
    requests = hosts.own + hosts.other
    assert len(requests) == 3
    for request in requests:
        assert request.method == method
        assert request.headers["accept-encoding"] == "gzip"
        assert "authorization" not in request.headers


async def test_gzip_transfer_from_another_host(client, hosts, servers, store):
    upstream, other, _ = servers
    content = bytes(range(256)) * 10 * KIB
    upstream.redirects[f"/c{PACKAGE}"] = f"http://other.example:{other.port}/x"
    other.objects["/x"] = gzip.compress(content)
    other.headers["/x"] = {"Content-Encoding": "gzip"}
    await _mirror(f"http://public.example:{upstream.port}/c")
    _assert_served(await client.get(f"/mir{PACKAGE}"), "GET", content)
    assert (store / f"mir{PACKAGE}").read_bytes() == content
    assert hosts.connected == [PUBLIC]


@pytest.mark.parametrize("zipped", [False, True])
async def test_file_over_the_limit_from_another_host(
    client, hosts, servers, store, reports, monkeypatch, zipped
):
    monkeypatch.setattr(get_settings().mirror, "max_file_bytes", 100 * KIB)
    upstream, other, _ = servers
    upstream.redirects[f"/c{PACKAGE}"] = f"http://other.example:{other.port}/x"
    other.objects["/x"] = gzip.compress(bytes(4 * MIB)) if zipped else bytes(4 * MIB)
    if zipped:
        other.headers["/x"] = {"Content-Encoding": "gzip"}
        assert len(other.objects["/x"]) < 100 * KIB
    await _mirror(f"http://public.example:{upstream.port}/c")
    resp = await client.get(f"/mir{PACKAGE}")
    assert resp.status_code == 502
    assert str(100 * KIB) in resp.json()["detail"]
    assert other.requests == ["/x"]
    assert (_stored(store), reports) == ([], [])
