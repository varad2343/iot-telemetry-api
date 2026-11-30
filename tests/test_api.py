"""Happy paths over real HTTP: registration, ingestion, range queries, aggregation."""
import math
import statistics

import pytest


def test_health(api):
    r = api.request("GET", "/v1/health")
    assert r.status == 200 and r.body == {"status": "ok"}
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_server_listens_on_loopback_only(make_api):
    from telemetry.config import Config
    from telemetry.server import make_server

    with pytest.raises(ValueError):
        make_server(Config(db_path=":memory:", admin_key="x" * 16, token_secret=b"y" * 16), host="0.0.0.0")


def test_register_returns_token_once_and_stores_only_a_hash(api):
    r = api.admin("POST", "/v1/devices", {"device_id": "pump-01", "description": "north pump"})
    assert r.status == 201
    token = r.body["token"]
    assert token.startswith("pump-01.") and len(token) > 40
    (stored,) = api.db_rows("SELECT token_hash FROM devices WHERE device_id = 'pump-01'")[0]
    assert token not in stored and len(stored) == 64
    dup = api.admin("POST", "/v1/devices", {"device_id": "pump-01"})
    assert dup.status == 409


def test_list_devices_reports_counts(api, now):
    t = api.register("dev-a")
    api.register("dev-b")
    assert api.post_readings(t, [{"ts": now, "metric": "temp", "value": 1.0}]).status == 201
    r = api.admin("GET", "/v1/devices")
    assert r.status == 200
    assert [(d["device_id"], d["readings"]) for d in r.body["devices"]] == [("dev-a", 1), ("dev-b", 0)]


def test_ingest_then_query_range(api, now):
    token = api.register("sensor-1")
    base = now - 1000
    readings = [{"ts": base + i, "metric": "temp", "value": 20 + i / 10} for i in range(100)]
    readings += [{"ts": base + i, "metric": "humidity", "value": 50.0} for i in range(10)]
    r = api.post_readings(token, readings)
    assert r.status == 201 and r.body == {"accepted": 110}

    q = api.request("GET", f"/v1/telemetry?metric=temp&from={base + 10}&to={base + 20}", token=token)
    assert q.status == 200
    ts = [row["ts"] for row in q.body["readings"]]
    assert ts == [base + i for i in range(10, 20)]          # from inclusive, to exclusive, sorted
    assert q.body["readings"][0]["value"] == pytest.approx(21.0)

    lim = api.request("GET", f"/v1/telemetry?metric=temp&from={base}&to={now}&limit=7", token=token)
    assert len(lim.body["readings"]) == 7


@pytest.mark.parametrize("fn", ["avg", "min", "max", "sum", "count"])
def test_aggregation_matches_reference(api, now, fn):
    token = api.register("agg-dev")
    start = math.floor(now) - 600
    values = {start + i * 7.5: float((i * 37) % 11) for i in range(80)}   # 600 s of data
    assert api.post_readings(token, [{"ts": t, "metric": "load", "value": v}
                                     for t, v in values.items()]).status == 201
    r = api.request("GET", f"/v1/telemetry/aggregate?metric=load&from={start}&to={start + 600}"
                           f"&bucket=60&fn={fn}", token=token)
    assert r.status == 200, r.body
    ref = {}
    for t, v in values.items():
        ref.setdefault(int((t - start) // 60), []).append(v)
    funcs = {"avg": statistics.fmean, "min": min, "max": max, "sum": sum, "count": len}
    got = {round((b["start"] - start) / 60): (b["value"], b["count"]) for b in r.body["buckets"]}
    assert sorted(got) == sorted(ref)
    for k, vs in ref.items():
        assert got[k][0] == pytest.approx(funcs[fn](vs))
        assert got[k][1] == len(vs)


def test_aggregation_default_fn_is_avg_and_empty_range_is_empty(api, now):
    token = api.register("agg-2")
    api.post_readings(token, [{"ts": now - 5, "metric": "v", "value": 2.0},
                              {"ts": now - 4, "metric": "v", "value": 4.0}])
    r = api.request("GET", f"/v1/telemetry/aggregate?metric=v&from={now - 10}&to={now}&bucket=3600", token=token)
    assert r.body["fn"] == "avg" and r.body["buckets"][0]["value"] == pytest.approx(3.0)
    e = api.request("GET", f"/v1/telemetry/aggregate?metric=v&from={now - 100}&to={now - 50}&bucket=10",
                    token=token)
    assert e.status == 200 and e.body["buckets"] == []


def test_rotate_token_invalidates_old_one(api, now):
    old = api.register("rot-1")
    r = api.admin("POST", "/v1/devices/rot-1/rotate")
    assert r.status == 200
    new = r.body["token"]
    reading = [{"ts": now, "metric": "t", "value": 1}]
    assert api.post_readings(old, reading).status == 401
    assert api.post_readings(new, reading).status == 201
    assert api.admin("POST", "/v1/devices/nope-404/rotate").status == 404


def test_unknown_route_and_wrong_method(api):
    assert api.request("GET", "/v1/nothing").status == 404
    r = api.request("DELETE", "/v1/telemetry")
    assert r.status == 405 and r.headers["allow"] == "GET, POST"
