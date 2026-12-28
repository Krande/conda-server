"""Upstream URLs that users supply must not reach non-public addresses.

A real HTTP server on 127.0.0.1 stands in for an internal service, so the
tests see whether a request reached it, whichever HTTP client sent it.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpcore
import httpx
import pytest
import pytest_asyncio
import zstandard
from pydantic import ValidationError

from conda_server import storage as storage_module
from conda_server import upstream_client
from conda_server.api import channels as channels_api
from conda_server.api import upstream as upstream_api
from conda_server.config import Settings, UpstreamSettings, get_settings
from conda_server.db import get_sessionmaker
from conda_server.models import Channel
from conda_server.upstream_client import UpstreamNotAllowed, get_upstream_client
from tests.conftest import make_session_cookie
from tests.test_upstream import (
    _await_import_jobs,
    _msgpack_zst,
    _seed_channel,
    _seed_user,
    _shard_for,
    _shards_index,
)

# Public addresses no test connects to: the network fixture redirects them.
PUBLIC = "11.0.0.1"
PUBLIC_V6 = "2600::1"


class _LocalServer:
    """HTTP server on 127.0.0.1 that records the paths it is asked for."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.redirects: dict[str, str] = {}
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append(self.path)
                body = outer.objects.get(self.path, b"")
                if self.path in outer.redirects:
                    self.send_response(302)
                    self.send_header("Location", outer.redirects[self.path])
                else:
                    self.send_response(200 if self.path in outer.objects else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command == "GET":
                    self.wfile.write(body)

            do_HEAD = do_GET

            def log_message(self, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_port
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def local_server():
    server = _LocalServer()
    yield server
    server.close()


class _Network:
    """Stubbed names, and connections that all end at 127.0.0.1."""

    def __init__(self) -> None:
        # Successive answers for a name; the last one is repeated.
        self.names: dict[str, list[list[str]]] = {}
        self.lookups: list[str] = []
        self.connected: list[str] = []
        self.unreachable: set[str] = set()
        self._backend = httpcore.AnyIOBackend()

    async def resolve(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        answers = self.names.get(host, [[host]])
        return answers.pop(0) if len(answers) > 1 else answers[0]

    async def connect_tcp(self, host, port, *args):
        self.connected.append(host)
        if host in self.unreachable:
            raise httpcore.ConnectError("unreachable")
        return await self._backend.connect_tcp("127.0.0.1", port, *args)


@pytest.fixture
def network(monkeypatch):
    net = _Network()
    monkeypatch.setattr(upstream_client, "_resolve", net.resolve)
    monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: net)
    return net


@pytest.fixture
def allow(monkeypatch):
    def _allow(*entries: str) -> None:
        checked = UpstreamSettings(allowed_internal=list(entries))
        monkeypatch.setattr(get_settings(), "upstream", checked)

    return _allow


@pytest_asyncio.fixture(autouse=True)
async def _fresh_client():
    upstream_client.set_upstream_client(None)
    upstream_api._shards_cache.clear()
    yield
    await upstream_client.shutdown()
    upstream_api._shards_cache.clear()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


_PACKAGES = [{"subdir": "linux-64", "filename": "demo-1.0-0.conda"}]


async def _browse(client, route: str, url: str):
    return await client.get(
        f"/api/upstream/{route}",
        params={"url": url, "subdir": "linux-64", "name": "demo"},
        cookies={"session": make_session_cookie("u-user")},
    )


async def _preview(client, url: str):
    return await client.post(
        "/api/channels/target/import/preview",
        json={"upstream_url": url, "packages": _PACKAGES},
        cookies={"session": make_session_cookie("u-user")},
    )


async def _import(client, url: str) -> dict:
    cookies = {"session": make_session_cookie("u-user")}
    resp = await client.post(
        "/api/channels/target/import",
        json={"upstream_url": url, "packages": _PACKAGES},
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    await _await_import_jobs()
    return (await client.get(resp.json()["status_url"], cookies=cookies)).json()


@pytest.mark.parametrize("route", ["search", "versions"])
async def test_browsing_refuses_a_loopback_upstream(app, client, local_server, route):
    await _seed_user("user")
    resp = await _browse(client, route, f"http://127.0.0.1:{local_server.port}/c")
    assert local_server.requests == []
    assert resp.status_code == 400
    assert "allowed_internal" in resp.json()["detail"]


async def test_preview_refuses_a_loopback_upstream(app, client, local_server):
    await _seed_channel("target", owner=await _seed_user("user"))
    resp = await _preview(client, f"http://127.0.0.1:{local_server.port}/c")
    assert local_server.requests == []
    assert resp.status_code == 400
    assert "allowed_internal" in resp.json()["detail"]


async def test_import_refuses_a_loopback_upstream(app, client, local_server):
    await _seed_channel("target", owner=await _seed_user("user"))
    job = await _import(client, f"http://127.0.0.1:{local_server.port}/c")
    assert local_server.requests == []
    assert job["failed_count"] == 1
    assert "allowed_internal" in job["results"][0]["error"]


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "10.1.2.3",
        "100.64.0.1",
        "100.100.100.200",
        "127.0.0.1",
        "127.8.9.10",
        "168.63.129.16",
        "169.254.169.254",
        "172.16.0.1",
        "172.31.255.255",
        "192.0.0.192",
        "192.0.2.1",
        "192.88.99.1",
        "192.168.1.1",
        "198.18.0.1",
        "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1",
        "239.255.255.250",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::7f00:1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::1",
        "100::1",
        "2001::1",
        "2001:db8::1",
        "2002:7f00:1::1",
        "2002:a00:1::1",
        "3fff::1",
        "5f00::1",
        "fc00::1",
        "fd00:ec2::254",
        "fe80::1",
        "fe80::1%1",
        "fec0::1",
        "ff02::1",
    ],
)
async def test_non_public_address_is_refused(network, address):
    network.names["name.example"] = [[address]]
    with pytest.raises(UpstreamNotAllowed) as refusal:
        await get_upstream_client().get("http://name.example/")
    assert network.connected == []
    assert address not in str(refusal.value)


@pytest.mark.parametrize(
    "address",
    [
        PUBLIC,
        "100.128.0.1",
        "172.32.0.1",
        "223.255.255.254",
        PUBLIC_V6,
        "::ffff:11.0.0.1",
        "64:ff9b::b00:1",
        "2002:b00:1::1",
    ],
)
async def test_public_address_is_connected_to(network, local_server, address):
    network.names["name.example"] = [[address]]
    resp = await get_upstream_client().get(f"http://name.example:{local_server.port}/x")
    assert resp.status_code == 404
    assert network.connected == [address]


@pytest.mark.parametrize("host", ["127.1", "2130706433", "0x7f000001", "localhost", "[::1]"])
async def test_spellings_of_loopback_are_refused(local_server, host):
    """With the system's resolver, which turns each of them into an address."""
    with pytest.raises(UpstreamNotAllowed):
        await get_upstream_client().get(f"http://{host}:{local_server.port}/")
    assert local_server.requests == []


async def test_mixed_answer_connects_to_the_public_address_only(network, local_server):
    network.names["name.example"] = [["10.0.0.1", PUBLIC_V6, "::1", PUBLIC]]
    network.unreachable = {PUBLIC_V6}
    await get_upstream_client().get(f"http://name.example:{local_server.port}/")
    assert network.connected == [PUBLIC_V6, PUBLIC]


async def test_mixed_answer_never_falls_back_to_a_refused_address(network):
    network.names["name.example"] = [[PUBLIC, "10.0.0.1"]]
    network.unreachable = {PUBLIC}
    with pytest.raises(httpx.ConnectError):
        await get_upstream_client().get("http://name.example/")
    assert network.connected == [PUBLIC]


async def test_changed_dns_answer_is_checked_again(network, local_server):
    network.names["name.example"] = [[PUBLIC], ["127.0.0.1"]]
    url = f"http://name.example:{local_server.port}/x"
    await get_upstream_client().get(url)
    # One lookup, and the connection went to its answer, not to the name.
    assert network.lookups == ["name.example"]
    assert network.connected == [PUBLIC]
    with pytest.raises(UpstreamNotAllowed):
        await get_upstream_client().get(url)
    assert network.connected == [PUBLIC]


async def test_tls_verifies_the_host_name(network, monkeypatch):
    seen = {}

    class _Stream(httpcore.AsyncNetworkStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            seen.update(name=server_hostname, check=ssl_context.check_hostname)
            raise httpcore.ConnectError("stop here")

        async def aclose(self) -> None:
            pass

    async def connect_tcp(host, *args):
        seen["address"] = host
        return _Stream()

    monkeypatch.setattr(network, "connect_tcp", connect_tcp)
    network.names["name.example"] = [[PUBLIC]]
    with pytest.raises(httpx.ConnectError):
        await get_upstream_client().get("https://name.example/")
    assert seen == {"address": PUBLIC, "name": "name.example", "check": True}


@pytest.mark.parametrize("route", ["search", "versions", "preview", "import"])
async def test_redirect_to_a_refused_address(app, client, network, local_server, route):
    await _seed_channel("target", owner=await _seed_user("user"))
    network.names["public.example"] = [[PUBLIC]]
    network.names["internal.example"] = [["10.0.0.1"]]
    for path in (
        "/c/linux-64/repodata_shards.msgpack.zst",
        "/c/noarch/repodata_shards.msgpack.zst",
        "/c/linux-64/demo-1.0-0.conda",
    ):
        local_server.redirects[path] = f"http://internal.example:{local_server.port}/secret"
    url = f"http://public.example:{local_server.port}/c"

    if route == "import":
        message = (await _import(client, url))["results"][0]["error"]
    else:
        send = _preview(client, url) if route == "preview" else _browse(client, route, url)
        resp = await send
        assert resp.status_code == 400
        message = resp.json()["detail"]
    assert "'internal.example' is not allowed" in message
    assert "10.0.0.1" not in message
    assert set(network.connected) == {PUBLIC}
    assert "/secret" not in local_server.requests


async def test_preview_refuses_shards_at_a_refused_address(app, client, network, local_server):
    """A shards index can place its shards on any other host."""
    await _seed_channel("target", owner=await _seed_user("user"))
    network.names["public.example"] = [[PUBLIC]]
    network.names["internal.example"] = [["10.0.0.1"]]
    local_server.objects["/c/linux-64/repodata_shards.msgpack.zst"] = _msgpack_zst(
        {
            "info": {"shards_base_url": f"http://internal.example:{local_server.port}/s/"},
            "shards": {"demo": b"\x01" * 32},
        }
    )
    local_server.objects["/c/noarch/repodata_shards.msgpack.zst"] = _msgpack_zst(
        {"info": {}, "shards": {}}
    )
    resp = await _preview(client, f"http://public.example:{local_server.port}/c")
    assert resp.status_code == 400
    assert "'internal.example' is not allowed" in resp.json()["detail"]
    assert set(network.connected) == {PUBLIC}


@pytest.mark.parametrize("redirected", [False, True])
async def test_browsing_refuses_shards_at_a_loopback_address(
    app, client, network, local_server, redirected
):
    """The answer is the one an upstream URL with that address gets."""
    await _seed_user("user")
    network.names["public.example"] = [[PUBLIC]]
    public = f"http://public.example:{local_server.port}"
    loopback = f"http://127.0.0.1:{local_server.port}"
    index, shards = _shards_index(
        {"demo": _shard_for("demo", [{"version": "1.0", "build": "0", "subdir": "linux-64"}])},
        f"{public}/moved/" if redirected else f"{loopback}/s/",
    )
    local_server.objects["/c/linux-64/repodata_shards.msgpack.zst"] = index
    ((digest, shard),) = shards.items()
    local_server.objects[f"/s/{digest}.msgpack.zst"] = shard
    local_server.redirects[f"/moved/{digest}.msgpack.zst"] = f"{loopback}/s/{digest}.msgpack.zst"

    direct = await _browse(client, "versions", f"{loopback}/c")
    resp = await _browse(client, "versions", f"{public}/c")
    assert resp.status_code == direct.status_code == 400
    assert resp.json() == direct.json()
    assert set(network.connected) == {PUBLIC}
    assert f"/s/{digest}.msgpack.zst" not in local_server.requests


@pytest.mark.parametrize("entry", ["Internal.example.", "10.0.0.0/8", "10.0.0.1"])
@pytest.mark.parametrize("address", ["10.0.0.1", "::ffff:10.0.0.1", "64:ff9b::a00:1"])
async def test_listed_host_or_network_is_allowed(network, local_server, allow, entry, address):
    allow(entry)
    network.names["internal.example"] = [[address]]
    network.names["other.example"] = [["192.168.0.1"]]
    await get_upstream_client().get(f"http://internal.example:{local_server.port}/")
    assert network.connected == [address]
    with pytest.raises(UpstreamNotAllowed):
        await get_upstream_client().get(f"http://other.example:{local_server.port}/")


def _repodata(packages: dict[str, dict]) -> bytes:
    return json.dumps({"packages": {}, "packages.conda": packages}).encode()


def _serve_sharded(server: _LocalServer) -> None:
    shards = {
        "demo": _shard_for(
            "demo",
            [{"version": "1.0", "build": "0", "subdir": "linux-64", "depends": ["dep >=2"]}],
        ),
        "dep": _shard_for("dep", [{"version": "2.0", "build": "0", "subdir": "linux-64"}]),
    }
    index, by_hash = _shards_index(shards)
    server.objects["/c/linux-64/repodata_shards.msgpack.zst"] = index
    server.objects["/c/noarch/repodata_shards.msgpack.zst"] = _shards_index({})[0]
    for digest, shard in by_hash.items():
        server.objects[f"/c/linux-64/{digest}.msgpack.zst"] = shard


def _serve_monolithic(server: _LocalServer) -> None:
    def record(name: str, version: str, depends: list[str]) -> dict:
        return {
            "name": name,
            "version": version,
            "build": "0",
            "build_number": 0,
            "subdir": "linux-64",
            "size": 1234,
            "depends": depends,
        }

    server.objects["/c/linux-64/repodata.json.zst"] = zstandard.compress(
        _repodata(
            {
                "demo-1.0-0.conda": record("demo", "1.0", ["dep >=2"]),
                "dep-2.0-0.conda": record("dep", "2.0", []),
            }
        )
    )
    server.objects["/c/noarch/repodata.json"] = _repodata({})


@pytest.mark.parametrize("serve", [_serve_sharded, _serve_monolithic])
async def test_preview_solves_against_a_listed_upstream(app, client, local_server, allow, serve):
    allow("127.0.0.0/8")
    await _seed_channel("target", owner=await _seed_user("user"))
    serve(local_server)
    resp = await _preview(client, f"http://127.0.0.1:{local_server.port}/c")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [p["filename"] for p in body["direct_requested"]] == ["demo-1.0-0.conda"]
    assert [p["filename"] for p in body["transitive_new"]] == ["dep-2.0-0.conda"]
    assert body["total_new_bytes"] == 1234


async def test_preview_of_a_url_that_is_no_channel(app, client, local_server, allow):
    allow("127.0.0.1")
    await _seed_channel("target", owner=await _seed_user("user"))
    resp = await _preview(client, f"http://127.0.0.1:{local_server.port}/c")
    assert resp.status_code == 422
    assert "no repodata" in resp.json()["detail"]


async def test_mirror_channel_keeps_an_unlisted_internal_address(
    app, client, local_server, tmp_path
):
    local_server.objects["/c/linux-64/demo-1.0-0.conda"] = b"package"
    storage_module.set_storage(
        storage_module.ObstoreStorage(
            storage_module.LocalStore(str(tmp_path)), supports_signing=False
        )
    )
    async with get_sessionmaker()() as session:
        url = f"http://127.0.0.1:{local_server.port}/c"
        session.add(Channel(name="mir", storage_prefix="mir", mirror_url=url))
        await session.commit()
    try:
        resp = await client.get("/mir/linux-64/demo-1.0-0.conda")
    finally:
        storage_module.reset_storage()
    assert resp.status_code == 200
    assert resp.content == b"package"


async def test_refusal_is_the_same_whether_or_not_something_listens(app, client, local_server):
    await _seed_user("user")
    open_port = await _browse(client, "search", f"http://localhost:{local_server.port}")
    closed_port = await _browse(client, "search", "http://localhost:1")
    assert open_port.status_code == closed_port.status_code == 400
    assert open_port.json() == closed_port.json()
    assert "127.0.0.1" not in open_port.text
    assert "::1" not in open_port.text


async def test_refused_import_is_not_reported_as_a_failure(app, client, monkeypatch):
    reports = []
    monkeypatch.setattr(channels_api, "report_exception", lambda *a, **kw: reports.append(a))
    await _seed_channel("target", owner=await _seed_user("user"))
    await _import(client, "http://127.0.0.1:1/c")
    assert reports == []


async def test_proxy_is_used_for_listed_hosts_only(network, local_server, allow, monkeypatch):
    """The proxy makes the connection, so an unlisted name can't be checked."""
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{local_server.port}")
    monkeypatch.setattr(httpcore, "AnyIOBackend", type(network._backend))
    network.names["public.example"] = [[PUBLIC]]
    allow("listed.example")
    for host in ("public.example", "10.0.0.1", "2130706433"):
        with pytest.raises(UpstreamNotAllowed):
            await get_upstream_client().get(f"http://{host}/x")
    assert local_server.requests == []

    local_server.redirects["http://listed.example/x"] = "http://public.example/y"
    with pytest.raises(UpstreamNotAllowed):
        await get_upstream_client().get("http://listed.example/x")
    await get_upstream_client().get(f"http://{PUBLIC}/z")
    assert local_server.requests == ["http://listed.example/x", f"http://{PUBLIC}/z"]


async def test_host_exempt_from_the_proxy_is_checked(network, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "internal.example")
    network.names["internal.example"] = [["10.0.0.1"]]
    with pytest.raises(UpstreamNotAllowed):
        await get_upstream_client().get("http://internal.example/")
    assert network.lookups == ["internal.example"]


@pytest.mark.parametrize(
    "entry",
    ["", "10.0.0.1/8", "10.0.0.0/33", "10.0.0", "300.1.1.1", "http://a.example", "*.example"],
)
def test_invalid_entry_stops_startup(monkeypatch, entry):
    monkeypatch.setenv("CONDA_SERVER_UPSTREAM__ALLOWED_INTERNAL", json.dumps([entry]))
    with pytest.raises(ValidationError, match=r"neither a host name .* nor a network"):
        Settings()


def test_setting_is_read_from_its_prefixed_variable_only(monkeypatch):
    monkeypatch.setenv("ALLOWED_INTERNAL", '["unprefixed.example"]')
    assert Settings().upstream.allowed_internal == []
    monkeypatch.setenv("CONDA_SERVER_UPSTREAM__ALLOWED_INTERNAL", '["a.example", "10.0.0.0/8"]')
    assert Settings().upstream.hosts == {"a.example"}
    assert [str(n) for n in Settings().upstream.networks] == ["10.0.0.0/8"]
