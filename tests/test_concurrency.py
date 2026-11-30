"""Concurrent clients against one server: exact row counts, no lost writes, exact rate limits."""
import threading
from concurrent.futures import ThreadPoolExecutor

from conftest import FakeClock


def test_parallel_ingestion_loses_nothing(make_api, now):
    api = make_api(rate_capacity=10_000, rate_refill_per_s=10_000)
    tokens = [api.register(f"par-{i:02d}") for i in range(8)]
    per_request, requests_per_device = 4, 25

    def worker(idx):
        tok = tokens[idx % len(tokens)]
        codes = []
        for j in range(requests_per_device):
            rs = [{"ts": now - j - k / 10, "metric": "m", "value": idx * 1000 + j} for k in range(per_request)]
            codes.append(api.post_readings(tok, rs).status)
        return codes

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(worker, range(16)))
    assert all(c == 201 for codes in results for c in codes)
    total = 16 * requests_per_device * per_request
    assert api.db_rows("SELECT COUNT(*) FROM readings") == [(total,)]
    per_dev = dict(api.db_rows("SELECT d.device_id, COUNT(*) FROM readings r JOIN devices d "
                               "ON d.id = r.device_pk GROUP BY d.device_id"))
    assert per_dev == {f"par-{i:02d}": total // 8 for i in range(8)}


def test_concurrent_duplicate_registration_has_one_winner(api):
    barrier = threading.Barrier(12)

    def reg(_):
        barrier.wait()
        return api.admin("POST", "/v1/devices", {"device_id": "race-dev"}).status

    with ThreadPoolExecutor(max_workers=12) as ex:
        codes = sorted(ex.map(reg, range(12)))
    assert codes == [201] + [409] * 11
    assert api.db_rows("SELECT COUNT(*) FROM devices") == [(1,)]


def test_rate_limit_is_exact_under_concurrency(make_api, now):
    clock = FakeClock()                       # frozen clock: no refill during the burst
    api = make_api(rate_capacity=30, rate_refill_per_s=1, monotonic=clock)
    tok = api.register("burst-1")
    other = api.register("burst-2")
    barrier = threading.Barrier(20)

    def hit(i):
        barrier.wait()
        return api.post_readings(tok, [{"ts": now, "metric": "m", "value": i}]).status

    with ThreadPoolExecutor(max_workers=20) as ex:
        codes = list(ex.map(hit, range(60)))
    assert codes.count(201) == 30 and codes.count(429) == 30
    assert api.db_rows("SELECT COUNT(*) FROM readings") == [(30,)]
    # limits are per device
    assert api.post_readings(other, [{"ts": now, "metric": "m", "value": 0}]).status == 201
    # tokens come back with time
    clock.advance(2.0)
    assert [api.post_readings(tok, [{"ts": now, "metric": "m", "value": 0}]).status for _ in range(3)] == \
        [201, 201, 429]


def test_429_carries_retry_after(make_api, now):
    clock = FakeClock()
    api = make_api(rate_capacity=1, rate_refill_per_s=0.25, monotonic=clock)
    tok = api.register("ra-1")
    assert api.post_readings(tok, [{"ts": now, "metric": "m", "value": 0}]).status == 201
    r = api.post_readings(tok, [{"ts": now, "metric": "m", "value": 0}])
    assert r.status == 429 and r.headers["retry-after"] == "4"
