"""Tests for enrich module."""

import pytest
from unittest.mock import patch, MagicMock

import enrich
from enrich import clear_cache, get_my_location, known, refresh


# ── Helpers ───────────────────────────────────────────────────────────────

def _mock_response(data, status_code: int = 200, headers: dict | None = None) -> MagicMock:
    resp = MagicMock(status_code=status_code, headers=headers or {})
    resp.json.return_value = data
    resp.raise_for_status.return_value = None
    return resp


def geolocate(ip: str):
    refresh([ip])
    return known(ip)


SUCCESS_PAYLOAD = {
    "status": "success",
    "lat": 37.4,
    "lon": -122.0,
    "city": "Mountain View",
    "country": "US",
    "org": "Google LLC",
    "as": "AS15169 Google LLC",
    "query": "8.8.8.8",
}


# ── geolocate ─────────────────────────────────────────────────────────────

class TestGeolocate:
    def setup_method(self):
        clear_cache()

    def test_success(self):
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([SUCCESS_PAYLOAD])
            result = geolocate("8.8.8.8")
        assert result is not None
        assert result["lat"] == 37.4
        assert result["lon"] == -122.0
        assert result["city"] == "Mountain View"
        assert result["country"] == "US"
        assert result["org"] == "Google LLC"
        assert result["asn"] == "AS15169 Google LLC"
        assert result["ip"] == "8.8.8.8"

    def test_api_failure_returns_none(self):
        fail = {"status": "fail", "message": "reserved range", "query": "192.168.1.1"}
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([fail])
            result = geolocate("192.168.1.1")
        assert result is None

    def test_network_error_returns_none(self):
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.side_effect = ConnectionError("no network")
            result = geolocate("1.1.1.1")
        assert result is None

    def test_caching(self):
        """Second call for the same IP should NOT hit the network."""
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([SUCCESS_PAYLOAD])
            first  = geolocate("8.8.8.8")
            enrich._batch_limiter.reset()
            second = geolocate("8.8.8.8")
        assert mock_sess.request.call_count == 1
        assert first == second

    def test_cache_stores_none(self):
        """An address the provider cannot locate is not asked again, but only until a restart."""
        fail = {"status": "fail"}
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([fail])
            geolocate("0.0.0.0")
            enrich._batch_limiter.reset()
            geolocate("0.0.0.0")
        assert mock_sess.request.call_count == 1
        assert enrich._db_get("0.0.0.0") is None

    def test_clear_cache_resets(self):
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([SUCCESS_PAYLOAD])
            geolocate("8.8.8.8")
            clear_cache()
            geolocate("8.8.8.8")
        assert mock_sess.request.call_count == 2


# ── Requests to the provider ──────────────────────────────────────────────

def _row(ip: str) -> dict:
    return {**SUCCESS_PAYLOAD, "query": ip}


class TestRefresh:
    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch):
        clear_cache()
        self.now = 1000.0
        monkeypatch.setattr(enrich.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(enrich.time, "time", lambda: self.now)
        self.session = MagicMock()
        monkeypatch.setattr(enrich, "_SESSION", self.session)
        monkeypatch.setattr(enrich, "_get_geoip_reader", lambda: None)

    @property
    def calls(self) -> int:
        return self.session.request.call_count

    def test_groups_the_addresses(self):
        ips = [f"8.8.{i // 250}.{i % 250}" for i in range(120)]
        self.session.request.side_effect = lambda *a, json, **k: _mock_response(
            [_row(ip) for ip in reversed(json)])
        refresh(ips)
        assert self.calls == 1
        assert [known(ip)["ip"] for ip in ips[:100]] == ips[:100]
        assert known(ips[100]) is None
        refresh(ips)
        assert self.calls == 1  # too early
        self.now += enrich._BATCH_INTERVAL
        refresh(ips)
        assert self.calls == 2
        assert known(ips[119])["ip"] == ips[119]

    def test_failure_is_retried_after_an_increasing_delay(self):
        self.session.request.side_effect = ConnectionError("no network")
        sent_at = []
        for _ in range(1000):
            before = self.calls
            refresh(["8.8.8.8"])
            if self.calls > before:
                sent_at.append(self.now)
            self.now += 1
        assert [b - a for a, b in zip(sent_at, sent_at[1:])] == [5, 10, 20, 40, 80, 160, 300, 300]

        self.now += 300
        self.session.request.side_effect = None
        self.session.request.return_value = _mock_response([_row("8.8.8.8")])
        refresh(["8.8.8.8"])
        assert known("8.8.8.8")["city"] == "Mountain View"

    @pytest.mark.parametrize("status, headers", [(429, {"X-Ttl": "42"}), (200, {"X-Rl": "0", "X-Ttl": "42"})])
    def test_waits_as_long_as_the_provider_asks(self, status, headers):
        resp = _mock_response([_row("8.8.8.8")], status, headers)
        if status == 429:
            resp.raise_for_status.side_effect = RuntimeError("429")
        self.session.request.return_value = resp
        refresh(["8.8.8.8"])
        self.now += 42
        refresh(["1.1.1.1"])
        assert self.calls == 1
        self.now += 1
        refresh(["1.1.1.1"])
        assert self.calls == 2

    def test_old_position_is_kept_when_the_refresh_fails(self):
        self.session.request.return_value = _mock_response([_row("8.8.8.8")])
        refresh(["8.8.8.8"])
        self.now += enrich._CACHE_TTL
        self.session.request.side_effect = ConnectionError("no network")
        refresh(["8.8.8.8"])
        assert self.calls == 2
        assert known("8.8.8.8")["city"] == "Mountain View"

        self.now += enrich._Limiter.FIRST_DELAY
        self.session.request.side_effect = None
        self.session.request.return_value = _mock_response([{"status": "fail", "query": "8.8.8.8"}])
        refresh(["8.8.8.8"])
        assert self.calls == 3
        assert known("8.8.8.8")["city"] == "Mountain View"

    def test_failures_saved_by_older_versions_are_ignored(self):
        enrich._db_set("8.8.8.8", None, self.now)
        self.session.request.return_value = _mock_response([_row("8.8.8.8")])
        refresh(["8.8.8.8"])
        assert known("8.8.8.8")["city"] == "Mountain View"


# ── get_my_location ───────────────────────────────────────────────────────

class TestGetMyLocation:
    def setup_method(self):
        clear_cache()

    def test_success(self):
        payload = {
            "status": "success",
            "lat": 48.8,
            "lon": 2.3,
            "city": "Paris",
            "country": "France",
            "query": "203.0.113.1",
        }
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response(payload)
            result = get_my_location()
        assert result["lat"] == 48.8
        assert result["city"] == "Paris"
        assert result["ip"] == "203.0.113.1"

    def test_error_returns_none(self):
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.side_effect = TimeoutError()
            result = get_my_location()
        assert result is None


# ── Persistent (SQLite) cache ────────────────────────────────────────────

class TestPersistentCache:
    def setup_method(self):
        clear_cache()

    def test_survives_in_memory_cache_eviction(self):
        """A lookup persisted to SQLite is served without hitting the network,
        even if the in-memory dict cache no longer has it (e.g. after restart)."""
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([SUCCESS_PAYLOAD])
            geolocate("8.8.8.8")

        # Simulate a process restart: the in-memory cache is gone, but the
        # SQLite-backed cache is not.
        enrich._CACHE.clear()

        with patch("enrich._SESSION") as mock_sess:
            result = geolocate("8.8.8.8")
        assert mock_sess.request.call_count == 0
        assert result["city"] == "Mountain View"

    def test_clear_cache_wipes_sqlite_too(self):
        with patch("enrich._SESSION") as mock_sess:
            mock_sess.request.return_value = _mock_response([SUCCESS_PAYLOAD])
            geolocate("8.8.8.8")

        clear_cache()
        assert enrich._db_get("8.8.8.8") is None


# ── GeoLite2 local fallback ───────────────────────────────────────────────

class TestGeoipFallback:
    def setup_method(self):
        clear_cache()

    def test_falls_back_to_local_geoip_when_api_fails(self):
        fake_city = MagicMock()
        fake_city.location.latitude = 37.4
        fake_city.location.longitude = -122.0
        fake_city.city.name = "Mountain View"
        fake_city.country.name = "United States"

        fake_reader = MagicMock()
        fake_reader.city.return_value = fake_city

        with patch("enrich._SESSION") as mock_sess, \
             patch("enrich._get_geoip_reader", return_value=fake_reader):
            mock_sess.request.side_effect = ConnectionError("no network")
            result = geolocate("8.8.8.8")

        assert result is not None
        assert result["lat"] == 37.4
        assert result["city"] == "Mountain View"
        assert result["country"] == "United States"

    def test_no_fallback_available_returns_none(self):
        with patch("enrich._SESSION") as mock_sess, \
             patch("enrich._get_geoip_reader", return_value=None):
            mock_sess.request.side_effect = ConnectionError("no network")
            result = geolocate("8.8.8.8")
        assert result is None
