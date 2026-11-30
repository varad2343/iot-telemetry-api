"""SQL-injection and cross-device access attempts. After every attempt the schema and the
row counts must be unchanged - checking the status code alone is not enough."""
from urllib.parse import quote

import pytest

PAYLOADS = [
    "x'; DROP TABLE readings;--",
    "' OR '1'='1",
    "temp' OR 1=1 --",
    "temp\" OR \"\"=\"",
    "1; DELETE FROM devices",
    "temp UNION SELECT token_hash, 1 FROM devices",
    "avg(value)) FROM readings; DROP TABLE devices; --",
    "count(*) FROM devices --",
    "temp\x00",
    "%27%20OR%201%3D1",
]


@pytest.fixture
def world(api, now):
    """Two devices with data; returns (api, token_a, token_b, snapshot)."""
    ta = api.register("dev-a")
    tb = api.register("dev-b")
    assert api.post_readings(ta, [{"ts": now - i, "metric": "temp", "value": 100.0 + i} for i in range(5)]).status == 201
    assert api.post_readings(tb, [{"ts": now - i, "metric": "temp", "value": -1.0} for i in range(3)]).status == 201
    return api, ta, tb, _snapshot(api)


def _snapshot(api):
    tables = api.db_rows("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    counts = (api.db_rows("SELECT COUNT(*) FROM devices")[0][0], api.db_rows("SELECT COUNT(*) FROM readings")[0][0])
    hashes = api.db_rows("SELECT device_id, token_hash FROM devices ORDER BY device_id")
    return tables, counts, hashes


@pytest.mark.parametrize("payload", PAYLOADS)
def test_injection_in_device_registration(world, payload):
    api, _, _, snap = world
    r = api.admin("POST", "/v1/devices", {"device_id": payload})
    assert r.status == 400
    assert _snapshot(api) == snap


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("param", ["metric", "from", "to", "limit"])
def test_injection_in_query_parameters(world, now, payload, param):
    api, ta, _, snap = world
    params = {"metric": "temp", "from": str(now - 100), "to": str(now + 1), "limit": "10"}
    params[param] = payload
    qs = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    r = api.request("GET", "/v1/telemetry?" + qs, token=ta)
    assert r.status == 400, r.body
    assert _snapshot(api) == snap


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("param", ["fn", "bucket", "metric"])
def test_injection_in_aggregation_parameters(world, now, payload, param):
    api, ta, _, snap = world
    params = {"metric": "temp", "from": str(now - 100), "to": str(now + 1), "bucket": "60", "fn": "avg"}
    params[param] = payload
    qs = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    r = api.request("GET", "/v1/telemetry/aggregate?" + qs, token=ta)
    assert r.status == 400, r.body
    assert _snapshot(api) == snap


@pytest.mark.parametrize("payload", PAYLOADS)
def test_injection_in_reading_metric(world, now, payload):
    api, ta, _, snap = world
    r = api.post_readings(ta, [{"ts": now, "metric": payload, "value": 1}])
    assert r.status == 400
    assert _snapshot(api) == snap


def test_injection_in_rotate_path(world):
    api, _, _, snap = world
    r = api.admin("POST", "/v1/devices/dev-a'%20OR%20'1'='1/rotate")
    assert r.status == 404
    assert _snapshot(api) == snap


def test_devices_cannot_read_each_others_data(world, now):
    api, ta, tb, _ = world
    qs = f"metric=temp&from={now - 100}&to={now + 1}"
    a = api.request("GET", "/v1/telemetry?" + qs, token=ta).body["readings"]
    b = api.request("GET", "/v1/telemetry?" + qs, token=tb).body["readings"]
    assert len(a) == 5 and all(r["value"] >= 100 for r in a)
    assert len(b) == 3 and all(r["value"] == -1.0 for r in b)
    agg = api.request("GET", f"/v1/telemetry/aggregate?{qs}&bucket=3600&fn=count", token=tb).body
    assert sum(x["count"] for x in agg["buckets"]) == 3


def test_device_cannot_write_as_another_device(world, now):
    api, ta, _, _ = world
    forged = "dev-b." + ta.split(".", 1)[1]          # a's secret with b's id
    assert api.post_readings(forged, [{"ts": now, "metric": "temp", "value": 1}]).status == 401
    assert api.db_rows("SELECT COUNT(*) FROM readings r JOIN devices d ON d.id = r.device_pk "
                       "WHERE d.device_id = 'dev-b'") == [(3,)]


def test_internal_errors_do_not_leak_details(world, monkeypatch, now):
    api, ta, _, _ = world
    from telemetry import db

    def boom(*a, **k):
        raise RuntimeError("secret path C:/x/telemetry.db")

    monkeypatch.setattr(db, "query_readings", boom)
    r = api.request("GET", f"/v1/telemetry?metric=temp&from=0&to={now}", token=ta)
    assert r.status == 500 and b"secret" not in r.raw and b"Traceback" not in r.raw
