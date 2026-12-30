"""Tests for the WebSocket, on a real server."""

import json
import socket
import threading
import time

import pytest
import uvicorn
from websockets.exceptions import InvalidStatus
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
    monkeypatch.setattr(server, "_cached_local", None)
    monkeypatch.setattr(server, "refresh", lambda ips: None)
    monkeypatch.setattr(server, "known", lambda ip: GEO)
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


def test_connections_are_listed_before_their_position_is_known(live, monkeypatch):
    connections, address = live
    answered = threading.Event()
    monkeypatch.setattr(server, "_LOOKUP_WAIT", 0.05)
    monkeypatch.setattr(server, "refresh", lambda ips: answered.wait(5))
    monkeypatch.setattr(server, "known", lambda ip: GEO if answered.is_set() else None)
    with connect(f"ws://{address}/ws") as ws:
        _read(ws)
        connections.append(_conn(3))
        message = _read(ws)
        while "c3" not in [c["id"] for c in message["added"]]:
            message = _read(ws)
        assert [c["geo"] for c in message["added"] if c["id"] == "c3"] == [None]

        answered.set()
        message = _read(ws)
        assert {c["id"]: c["geo"] for c in message["added"]} == {"c1": GEO, "c2": GEO, "c3": GEO}


@pytest.mark.parametrize("origin, host, allowed", [
    (None, "127.0.0.1:8888", True),
    ("http://127.0.0.1:8888", "127.0.0.1:8888", True),
    ("http://[::1]:8888", "[::1]:8888", True),
    ("http://localhost:8888", "localhost:8888", True),
    ("http://My-PC.local:8888", "my-pc.local:8888", True),
    ("https://map.example.org", "map.example.org", True),  # allowed below
    ("https://evil.example", "127.0.0.1:8888", False),
    ("http://127.0.0.1:3000", "127.0.0.1:8888", False),  # another local app
    ("http://evil.example:8888", "evil.example:8888", False),  # its name points here
    ("null", "127.0.0.1:8888", False),
    ("http://[", "127.0.0.1:8888", False),
    ("", "", False),
])
def test_origin_allowed(monkeypatch, origin, host, allowed):
    monkeypatch.setattr(server, "_ALLOWED_ORIGINS", {"https://map.example.org"})
    assert server._origin_allowed(origin, host) is allowed


def test_websocket_refuses_another_site(live):
    _, address = live
    with connect(f"ws://{address}/ws", origin=f"http://{address}") as ws:
        assert _read(ws)["type"] == "snapshot"
    with pytest.raises(InvalidStatus) as refused:
        connect(f"ws://{address}/ws", origin="https://evil.example")
    assert refused.value.response.status_code == 403
