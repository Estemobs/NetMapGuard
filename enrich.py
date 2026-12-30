"""enrich.py – geolocate IPs via ip-api.com, with a persistent SQLite cache
and an optional local GeoLite2 fallback for when the API is rate-limited
or unreachable."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import sqlite3
import sys
import threading
import time
from typing import Dict, Iterable, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

_CACHE: Dict[str, Tuple[float, Optional[dict]]] = {}
_CACHE_TTL = 3600  # seconds – 1 hour

# https://ip-api.com/docs/api:batch
_BATCH_URL = "http://ip-api.com/batch?fields=status,lat,lon,city,country,org,as,query"
_BATCH_SIZE = 100  # addresses per request, set by the provider
_BATCH_INTERVAL = 4  # seconds between requests: the provider allows 15 a minute
_MY_GEO_URL = "http://ip-api.com/json/?fields=status,lat,lon,city,country,query"

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "NetMapGuard/2.1.6"})

# ---------------------------------------------------------------------------
# Persistent cache (SQLite) – survives restarts so we don't re-burn the
# ip-api.com free-tier quota every time NetMapGuard is launched.
# ---------------------------------------------------------------------------


def _user_data_dir() -> pathlib.Path:
    """Writable per-user directory for cache/config data.

    A packaged (PyInstaller) build may live in a read-only location (e.g.
    Program Files) or run from a temporary extraction dir, so it can't rely
    on writing next to its own source file the way a plain script can.
    """
    if getattr(sys, "frozen", False):
        return pathlib.Path.home() / ".netmapguard"
    return pathlib.Path(__file__).parent


_DB_PATH = _user_data_dir() / ".cache" / "geo_cache.sqlite3"
_DB_LOCK = threading.Lock()


def _db_connect() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS geo_cache (ip TEXT PRIMARY KEY, data TEXT, ts REAL)"
    )
    conn.commit()
    return conn


_DB = _db_connect()


def _db_get(ip: str) -> Optional[Tuple[float, dict]]:
    with _DB_LOCK:
        row = _DB.execute("SELECT data, ts FROM geo_cache WHERE ip = ?", (ip,)).fetchone()
    if row is None:
        return None
    data_json, ts = row
    data = json.loads(data_json)
    # Older versions also saved failed lookups, as null
    return (ts, data) if data else None


def _db_set(ip: str, result: dict, ts: float) -> None:
    with _DB_LOCK:
        _DB.execute(
            "INSERT OR REPLACE INTO geo_cache (ip, data, ts) VALUES (?, ?, ?)",
            (ip, json.dumps(result), ts),
        )
        _DB.commit()


def _db_clear() -> None:
    with _DB_LOCK:
        _DB.execute("DELETE FROM geo_cache")
        _DB.commit()


# ---------------------------------------------------------------------------
# Local GeoLite2 fallback (optional) – kicks in when ip-api.com fails or is
# rate-limited, keeping the map populated even offline / over quota.
# Requires the `geoip2` package and a GeoLite2-City.mmdb file (MaxMind
# license required, not bundled) at NETMAPGUARD_GEOIP_DB or one of the
# default locations below.
# ---------------------------------------------------------------------------

try:
    import geoip2.database
    import geoip2.errors

    _GEOIP_AVAILABLE = True
except ImportError:
    _GEOIP_AVAILABLE = False

_GEOIP_DB_ENV_VAR = "NETMAPGUARD_GEOIP_DB"
_DEFAULT_GEOIP_PATHS = [
    _user_data_dir() / "GeoLite2-City.mmdb",
    pathlib.Path.home() / ".netmapguard" / "GeoLite2-City.mmdb",
]

_geoip_reader = None
_geoip_checked = False


def _get_geoip_reader():
    """Lazily open the local GeoLite2 database, if available. Cached after first call."""
    global _geoip_reader, _geoip_checked
    if _geoip_checked:
        return _geoip_reader
    _geoip_checked = True

    if not _GEOIP_AVAILABLE:
        return None

    env_path = os.environ.get(_GEOIP_DB_ENV_VAR)
    candidates = [pathlib.Path(env_path)] if env_path else _DEFAULT_GEOIP_PATHS

    for candidate in candidates:
        if candidate.is_file():
            try:
                _geoip_reader = geoip2.database.Reader(str(candidate))
                logger.info("Local GeoLite2 fallback enabled (%s)", candidate)
            except Exception:
                logger.warning("Failed to open GeoLite2 database at %s", candidate)
            break

    return _geoip_reader


def _geolocate_local(ip: str) -> Optional[dict]:
    reader = _get_geoip_reader()
    if reader is None:
        return None
    try:
        resp = reader.city(ip)
    except (geoip2.errors.AddressNotFoundError, ValueError):
        return None
    except Exception:
        return None

    if resp.location.latitude is None or resp.location.longitude is None:
        return None

    return {
        "ip": ip,
        "lat": resp.location.latitude,
        "lon": resp.location.longitude,
        "city": resp.city.name or "",
        "country": resp.country.name or "",
        "org": "",
        "asn": "",
    }


class _Limiter:
    """Says when the next request may be sent; the delay doubles after each failure."""

    FIRST_DELAY = 5
    MAX_DELAY = 300

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._delay = 0
        self._next = 0.0

    def ready(self) -> bool:
        return time.monotonic() >= self._next

    def wait(self, seconds: float) -> None:
        self._next = max(self._next, time.monotonic() + seconds)

    def failed(self) -> None:
        self._delay = min(self._delay * 2 or self.FIRST_DELAY, self.MAX_DELAY)
        self.wait(self._delay)

    def succeeded(self) -> None:
        self._delay = 0


_batch_limiter = _Limiter()
_my_location_limiter = _Limiter()


def _request(limiter: _Limiter, method: str, url: str, **kwargs):
    """Return the decoded JSON answer, or None if there is none or it is too early to ask."""
    if not limiter.ready():
        return None
    try:
        resp = _SESSION.request(method, url, timeout=2, **kwargs)
        if resp.status_code == 429 or resp.headers.get("X-Rl") == "0":
            # Asking again before the end of the window can lead to a one-hour ban
            limiter.wait(int(resp.headers.get("X-Ttl", 60)) + 1)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.debug("ip-api.com request failed: %s", type(e).__name__)
        limiter.failed()
        return None
    return data


def _cached(ip: str) -> Optional[Tuple[float, Optional[dict]]]:
    if ip not in _CACHE:
        persisted = _db_get(ip)
        if persisted is None:
            return None
        _CACHE[ip] = persisted
    return _CACHE[ip]


def refresh(ips: Iterable[str]) -> None:
    """Look up the addresses that are not in the cache, or too old, in one request.

    Does nothing while the provider must be left alone: call it again later. Addresses the
    provider cannot locate are remembered in memory only; other failures are not remembered.
    """
    now = time.time()
    wanted = []
    for ip in dict.fromkeys(ips):
        entry = _cached(ip)
        if entry is None or now - entry[0] >= _CACHE_TTL:
            wanted.append(ip)
    wanted = wanted[:_BATCH_SIZE]
    if not wanted:
        return

    rows = _request(_batch_limiter, "POST", _BATCH_URL, json=wanted)
    if rows is None:
        return
    if not isinstance(rows, list):
        _batch_limiter.failed()
        return
    _batch_limiter.succeeded()
    _batch_limiter.wait(_BATCH_INTERVAL)

    found = {row.get("query"): row for row in rows if row.get("status") == "success"}
    for ip in wanted:
        row = found.get(ip)
        if row is None:
            old = _cached(ip)
            _CACHE[ip] = (now, old[1] if old else None)
            continue
        result = {
            "ip": ip,
            "lat": row["lat"],
            "lon": row["lon"],
            "city": row.get("city", ""),
            "country": row.get("country", ""),
            "org": row.get("org", ""),
            "asn": row.get("as", ""),
        }
        _CACHE[ip] = (now, result)
        _db_set(ip, result, now)


def known(ip: str) -> Optional[dict]:
    """Return what is known about *ip* without any network request, or None.

    An old answer is better than none. Without one, the local GeoLite2 database is used,
    if configured. Keys: lat, lon, city, country, org, asn, ip.
    """
    entry = _cached(ip)
    if entry and entry[1]:
        return entry[1]
    return _geolocate_local(ip)


def get_my_location() -> Optional[dict]:
    """Return the approximate location of this machine's public IP, or None if not known yet."""
    data = _request(_my_location_limiter, "GET", _MY_GEO_URL)
    if data is None:
        return None
    if data.get("status") != "success":
        _my_location_limiter.failed()
        return None
    return {
        "ip": data.get("query", "unknown"),
        "lat": data["lat"],
        "lon": data["lon"],
        "city": data.get("city", ""),
        "country": data.get("country", ""),
    }


def clear_cache() -> None:
    """Clear the geolocation cache (in-memory and persistent), useful for testing."""
    _CACHE.clear()
    _db_clear()
    _batch_limiter.reset()
    _my_location_limiter.reset()
