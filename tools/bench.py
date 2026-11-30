"""Small localhost load test: python tools/bench.py [--clients 8] [--requests 200] [--batch 50]

Starts the server on 127.0.0.1 (ephemeral port) with a temporary database, runs
concurrent ingestion clients, then times range and aggregate queries, and stops
the server. Numbers depend heavily on the machine and disk.
"""
from __future__ import annotations

import argparse
import http.client
import json
import statistics
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from telemetry.config import Config  # noqa: E402
from telemetry.server import make_server  # noqa: E402

ADMIN = "bench-admin-key-0123456789"


def call(port, method, path, body=None, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    h = {"Authorization": f"Bearer {token}"} if token else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    t0 = time.perf_counter()
    conn.request(method, path, body=data, headers=h)
    resp = conn.getresponse()
    payload = resp.read()
    dt = time.perf_counter() - t0
    conn.close()
    return resp.status, json.loads(payload), dt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clients", type=int, default=8)
    ap.add_argument("--requests", type=int, default=200, help="requests per client")
    ap.add_argument("--batch", type=int, default=50, help="readings per request")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(db_path=str(Path(td) / "bench.db"), admin_key=ADMIN, token_secret=b"bench-secret-0123456789",
                     rate_capacity=1e9, rate_refill_per_s=1e9)
        srv = make_server(cfg)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        try:
            tokens = [call(port, "POST", "/v1/devices", {"device_id": f"bench-{i}"}, ADMIN)[1]["token"]
                      for i in range(a.clients)]
            now = time.time()

            def client(i):
                lat = []
                for j in range(a.requests):
                    rs = [{"ts": now - 3600 + (j * a.batch + k) * 0.01, "metric": "temp", "value": float(k)}
                          for k in range(a.batch)]
                    st, _, dt = call(port, "POST", "/v1/telemetry", {"readings": rs}, tokens[i])
                    assert st == 201, st
                    lat.append(dt)
                return lat

            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=a.clients) as ex:
                lats = [x for lst in ex.map(client, range(a.clients)) for x in lst]
            wall = time.perf_counter() - t0
            n_req = a.clients * a.requests
            print(f"ingest: {a.clients} clients x {a.requests} requests x {a.batch} readings")
            print(f"  {n_req / wall:.0f} requests/s, {n_req * a.batch / wall:.0f} readings/s, wall {wall:.2f} s")
            print(f"  latency median {statistics.median(lats) * 1e3:.1f} ms, "
                  f"p95 {sorted(lats)[int(0.95 * len(lats))] * 1e3:.1f} ms")
            q = [call(port, "GET", f"/v1/telemetry?metric=temp&from={now - 3600}&to={now}&limit=1000",
                      token=tokens[0])[2] for _ in range(50)]
            g = [call(port, "GET", f"/v1/telemetry/aggregate?metric=temp&from={now - 3600}&to={now}"
                      f"&bucket=60&fn=avg", token=tokens[0])[2] for _ in range(50)]
            print(f"range query (1000 rows): median {statistics.median(q) * 1e3:.1f} ms")
            print(f"aggregate ({a.requests * a.batch} rows/device, 60 s buckets): "
                  f"median {statistics.median(g) * 1e3:.1f} ms")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
