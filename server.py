"""server.py – FastAPI application: serves the UI and streams data via WebSocket."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import pathlib
import sys
from typing import Dict, Set
from urllib.parse import urlsplit

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from capture import get_connections
from enrich import get_my_location, known, refresh

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_clients: Set[WebSocket] = set()
# Connections open right now, by id: what a client needs when it connects.
_current: Dict[str, dict] = {}
_POLL_INTERVAL = 2.0  # seconds between connection polls
_LOOKUP_WAIT = 1.5  # seconds given to the geolocation before sending the list without it
# Extra addresses the page may be opened from, such as "https://map.example.org"
_ALLOWED_ORIGINS: Set[str] = set()

# When packaged with PyInstaller, bundled data (static/) is extracted to
# sys._MEIPASS rather than sitting next to this file.
_BASE_DIR = pathlib.Path(getattr(sys, "_MEIPASS", pathlib.Path(__file__).parent))
STATIC_DIR = _BASE_DIR / "static"

# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

app = FastAPI(title="NetMapGuard", version="2.1.6")

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=FileResponse)
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/healthz")
async def health() -> dict:
    return {"status": "ok"}


def _is_local_name(host: str) -> bool:
    """True for names that a website cannot register: IP addresses, "my-pc", "my-pc.local"."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return "." not in host or host.endswith(".local")


def _origin_allowed(origin: str | None, host: str | None) -> bool:
    """Browsers let any site open a WebSocket here: only accept the page served by this app.

    Comparing Origin with Host is not enough: a site can point its own domain name at this
    machine, and both headers then carry that name. Such names have to be listed explicitly.
    """
    if origin is None:
        return True  # not a browser
    if origin.lower() in _ALLOWED_ORIGINS:
        return True
    try:
        parts = urlsplit(origin.lower())
        return bool(parts.hostname) and parts.netloc == (host or "").lower() and _is_local_name(parts.hostname)
    except ValueError:
        return False


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    origin = websocket.headers.get("origin")
    if not _origin_allowed(origin, websocket.headers.get("host")):
        logger.warning("Refused a connection from %r; use --allow-origin if this is your own address", origin)
        await websocket.close(code=1008)
        return
    await websocket.accept()
    logger.info("Client connected: %s (total %d)", websocket.client, len(_clients) + 1)
    try:
        # Everything known so far; the changes then come from the broadcaster. Nothing may be
        # awaited between building this message and registering the client, or it could miss one.
        snapshot = json.dumps({"type": "snapshot", "connections": list(_current.values()), "local": _cached_local})
        _clients.add(websocket)
        await websocket.send_text(snapshot)
        while True:
            try:
                # Listen for client msg with 10s timeout 
                await asyncio.wait_for(websocket.receive_text(), timeout=10)
            except asyncio.TimeoutError:
                # Send heartbeat to keep connection alive
                await websocket.send_text(json.dumps({"type": "ping"}))
    except (WebSocketDisconnect, Exception) as e:
        logger.debug("WebSocket error: %s", type(e).__name__)
    finally:
        _clients.discard(websocket)
        logger.info("Client disconnected (total %d)", len(_clients))


# ---------------------------------------------------------------------------
# Background broadcaster
# ---------------------------------------------------------------------------

_cached_local: dict | None = None


async def _broadcast(message: dict) -> None:
    """Send *message* to all connected WebSocket clients."""
    if not _clients:
        return
    text = json.dumps(message)
    dead: Set[WebSocket] = set()
    for ws in list(_clients):
        try:
            await ws.send_text(text)
        except Exception:
            dead.add(ws)
    _clients.difference_update(dead)


def _look_up(ips: Set[str]) -> None:
    """Ask the network for the missing positions, this machine's included."""
    global _cached_local
    refresh(ips)
    if _cached_local is None:
        _cached_local = get_my_location()
        if _cached_local:
            logger.info("Local location: %s", _cached_local)


async def poll_loop() -> None:
    """Background task: poll connections and broadcast updates every POLL_INTERVAL seconds."""
    global _current

    lookup: asyncio.Task | None = None
    sent_local: dict | None = None

    while True:
        try:
            connections_raw = await asyncio.to_thread(get_connections)
            logger.debug("Polled %d raw connections", len(connections_raw))

            # A slow or missing network must not hold back the list: after a short wait, the
            # connections go out without their position, which follows in a later update.
            ips = {conn.remote_ip for conn in connections_raw}
            if lookup is None or lookup.done():
                lookup = asyncio.create_task(asyncio.to_thread(_look_up, ips))
            await asyncio.wait({lookup}, timeout=_LOOKUP_WAIT)
            if lookup.done() and lookup.exception():
                logger.warning("Geolocation failed: %r", lookup.exception())

            positions = await asyncio.to_thread(lambda: {ip: known(ip) for ip in ips})
            enriched = [{**conn.to_dict(), "geo": positions[conn.remote_ip]} for conn in connections_raw]

            previous, _current = _current, {e["id"]: e for e in enriched}
            added = [e for e in enriched if previous.get(e["id"]) != e]  # new or changed
            removed_ids = [conn_id for conn_id in previous if conn_id not in _current]

            if added or removed_ids or sent_local != _cached_local:
                sent_local = _cached_local
                logger.info("Broadcasting: +%d, -%d connections", len(added), len(removed_ids))
                await _broadcast(
                    {
                        "type": "delta",
                        "added": added,
                        "removed": removed_ids,
                        "local": _cached_local,
                    }
                )

        except Exception as e:
            logger.exception("Error in poll_loop: %s", e)

        await asyncio.sleep(_POLL_INTERVAL)


@app.on_event("startup")
async def startup_event() -> None:
    asyncio.create_task(poll_loop())
