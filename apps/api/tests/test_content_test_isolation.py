"""Async content tests need socketpair without enabling real provider traffic."""

import asyncio
import socket

import pytest


def test_socketpair_works_but_local_provider_connections_stay_blocked():
    left, right = socket.socketpair()
    try:
        left.sendall(b"test")
        assert right.recv(4) == b"test"
    finally:
        left.close()
        right.close()
    with socket.socket() as client:
        with pytest.raises(ConnectionRefusedError, match="network disabled in tests"):
            client.connect(("127.0.0.1", 9))
    with socket.socket() as client:
        with pytest.raises(ConnectionRefusedError, match="network disabled in tests"):
            client.connect_ex(("127.0.0.1", 9))


def test_asyncio_self_pipe_works_with_network_guard():
    async def run():
        await asyncio.sleep(0)
        return "ok"

    assert asyncio.run(run()) == "ok"
