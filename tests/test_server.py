"""Tests for the WebSocket, on a real server."""

import json
import socket
import threading
import time

import pytest
import uvicorn
from websockets.sync.client import connect

import server
from capture import Connection

GEO = {"ip": "8.8.8.8", "lat": 37.4, "lon": -122.0, "city": "", "country": "", "org": "", "asn": ""}


def _conn(port: int) -> Connection:
    return Connection(
        id=f"c{port}", local_ip="192.168.1.5", local_port=port, remote_ip="8.8.8.8",
        remote_port=443, proto="TCP", pid=1, process="test", status="ESTABLISHED",
    )


@pytest.fixture
def live(monkeypatch):
    """Runs the app with a fake list of open connections; yields (that list, the server address)."""
    connections = [_conn(1), _conn(2)]
    monkeypatch.setattr(server, "_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(server, "_current", {})
    monkeypatch.setattr(server, "get_connections", lambda: list(connections))
    monkeypatch.setattr(server, "geolocate", lambda ip: GEO)
    monkeypatch.setattr(server, "get_my_location", lambda: {"ip": "203.0.113.1", "lat": 48.8, "lon": 2.3})

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 5
    while not (srv.started and server._current):
        assert time.time() < deadline, "the server did not start"
        time.sleep(0.02)
    yield connections, f"127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(5)


def _read(ws) -> dict:
    return json.loads(ws.recv(timeout=3))


def test_late_client_gets_the_open_connections_then_the_changes(live):
    connections, address = live
    with connect(f"ws://{address}/ws") as first, connect(f"ws://{address}/ws") as second:
        for ws in (first, second):
            message = _read(ws)
            assert message["type"] == "snapshot"
            assert message["local"]["ip"] == "203.0.113.1"
            assert [c["id"] for c in message["connections"]] == ["c1", "c2"]

        connections[:] = [_conn(2), _conn(3)]
        for ws in (first, second):
            message = _read(ws)
            assert message["type"] == "delta"
            assert [c["id"] for c in message["added"]] == ["c3"]
            assert message["removed"] == ["c1"]
