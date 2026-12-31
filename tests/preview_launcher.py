"""Starts the process of an import preview with a test's patches in it.

Patches made in the test's own process don't reach that one. The
``preview_patches`` fixture puts this script in the place of the module, and
passes on the limits and names that are patched when the process starts.
"""

from __future__ import annotations

import json
import os

import httpcore

from conda_server import import_preview_process, upstream_client, upstream_limits


class _Network:
    """Stubbed names, and connections that all end at 127.0.0.1, written to a file."""

    def __init__(self, names: dict[str, list[list[str]]], connected: str) -> None:
        self._names, self._connected = names, connected
        self._backend = httpcore.AnyIOBackend()

    async def resolve(self, host: str, port: int) -> list[str]:
        answers = self._names.get(host, [[host]])
        return answers.pop(0) if len(answers) > 1 else answers[0]

    async def connect_tcp(self, host, port, *args):
        with open(self._connected, "a") as file:
            file.write(f"{host}\n")
        return await self._backend.connect_tcp("127.0.0.1", port, *args)


def main() -> None:
    patches = json.loads(os.environ["TEST_PREVIEW_PATCHES"])
    for name, value in patches["limits"].items():
        setattr(upstream_limits, name, value)
    if patches["names"] is not None:
        network = _Network(patches["names"], patches["connected"])
        upstream_client._resolve = network.resolve
        httpcore.AnyIOBackend = lambda: network
    import_preview_process.main()


if __name__ == "__main__":
    main()
