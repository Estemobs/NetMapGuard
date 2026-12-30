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
from enrich import geolocate, get_my_location

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_clients: Set[WebSocket] = set()
# Connections open right now, by id: what a client needs when it connects.
_current: Dict[str, dict] = {}
_POLL_INTERVAL = 2.0  # seconds between connection polls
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
        local = _cached_local or {"ip": "unknown", "lat": 0.0, "lon": 0.0, "city": "", "country": ""}
        snapshot = json.dumps({"type": "snapshot", "connections": list(_current.values()), "local": local})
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


async def poll_loop() -> None:
    """Background task: poll connections and broadcast updates every POLL_INTERVAL seconds."""
    global _cached_local, _current

    # Resolve local location once (may block briefly)
    logger.info("Resolving local machine location …")
    _cached_local = await asyncio.to_thread(get_my_location)
    logger.info("Local location: %s", _cached_local)

    geo_failures = 0

    while True:
        try:
            connections_raw = await asyncio.to_thread(get_connections)
            logger.debug("Polled %d raw connections", len(connections_raw))

            # Enrich each connection with geo data (cached after first call)
            enriched = []
            for conn in connections_raw:
                try:
                    geo = await asyncio.wait_for(
                        asyncio.to_thread(geolocate, conn.remote_ip),
                        timeout=1.5  # Max 1.5s per IP
                    )
                    if geo is None:
                        continue  # skip IPs we can't locate
                    entry = conn.to_dict()
                    entry["geo"] = geo
                    enriched.append(entry)
                except asyncio.TimeoutError:
                    logger.debug("Timeout geolocating IP: %s", conn.remote_ip)
                    geo_failures += 1
                    continue
                except Exception as e:
                    logger.debug("Error geolocating %s: %s", conn.remote_ip, e)
                    geo_failures += 1
                    continue

            previous, _current = _current, {e["id"]: e for e in enriched}
            added = [e for e in enriched if previous.get(e["id"]) != e]  # new or changed
            removed_ids = [conn_id for conn_id in previous if conn_id not in _current]

            if added or removed_ids:
                logger.info("Broadcasting: +%d, -%d connections", len(added), len(removed_ids))
                await _broadcast(
                    {
                        "type": "delta",
                        "added": added,
                        "removed": removed_ids,
                        "local": _cached_local,
                    }
                )

            if geo_failures > 0:
                logger.warning("Had %d geolocation failures this cycle", geo_failures)
                geo_failures = 0

        except Exception as e:
            logger.exception("Error in poll_loop: %s", e)

        await asyncio.sleep(_POLL_INTERVAL)


@app.on_event("startup")
async def startup_event() -> None:
    asyncio.create_task(poll_loop())
