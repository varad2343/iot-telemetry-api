# iot-telemetry-api

A REST service for device telemetry built **only on the Python standard library**: `http.server`, `sqlite3`, `hmac`, `hashlib`, `secrets` and `json`. Runtime dependencies are zero. pytest is the only test dependency.

> **This is a learning project and is not production-ready.** It speaks plain HTTP with **no TLS**, so bearer tokens cross the wire in clear text. That is why it only ever binds to `127.0.0.1`. If you expose it beyond the loopback interface, put it behind a TLS-terminating reverse proxy and rethink the items under Limitations first.

## Features

- **Device registration (admin).** `POST /v1/devices` returns a per-device bearer token exactly once. Only `HMAC-SHA256(server_secret, token)` is stored. `POST /v1/devices/{id}/rotate` replaces the token and invalidates the old one, and `GET /v1/devices` lists devices with reading counts.
- **Token authentication.** Uses `Authorization: Bearer <device_id>.<secret>` with constant-time comparison (`hmac.compare_digest`). The admin key is compared via fixed-length HMAC digests.
- **Validated ingestion.** `POST /v1/telemetry` accepts `{"readings":[{"ts","metric","value"}, ...]}` with 1 to 500 readings, stored all-or-nothing in one transaction. It checks:
  - **Body limits:** strict UTF-8 JSON that is a top-level object; a 64 KiB body cap (413); a required `Content-Length` (411, chunked bodies refused); `Content-Type: application/json` (415).
  - **Values:** no `NaN`/`Infinity`, deeply nested JSON gets a 400 rather than a 500, no booleans posing as numbers, `|value| <= 1e12`.
  - **Fields:** exact field sets; a metric-name whitelist regex; a timestamp window from 30 days in the past to 5 minutes in the future.
- **Queries.** Both endpoints only ever return the authenticated device's own data.
  - `GET /v1/telemetry?metric=&from=&to=&limit=`: range query, with `from` inclusive, `to` exclusive and results sorted by time.
  - `GET /v1/telemetry/aggregate?metric=&from=&to=&bucket=&fn=`: time-bucketed `avg|min|max|sum|count`.
  - Unknown or repeated query parameters are rejected.
- **SQL injection resistance.** Every value is a bound parameter. The only interpolated SQL fragment, the aggregate function name, comes from a fixed whitelist and is checked again in the DB layer.
- **Rate limiting.** There are two thread-safe token buckets with an injectable clock:
  - per device: 20 burst, 10/s by default, returns 429 with `Retry-After`;
  - per client IP: every failed authentication consumes a token, and the IP is locked out (429) when the bucket is empty, which slows token guessing.
- **Safe error handling.**
  - Internal errors return a generic 500 without tracebacks.
  - Responses carry `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
  - Each request has a socket timeout.
  - `make_server` refuses any bind address other than `127.0.0.1`.

## How to run

```sh
pip install -r requirements.txt        # pytest only; the service itself needs nothing

# the one command: all tests over real localhost HTTP (exit code != 0 on any failure)
python -m pytest

# inject 5 bugs one at a time and confirm the suite catches each
python tools/mutation_check.py

# small load test (starts and stops its own server on 127.0.0.1)
python tools/bench.py
```

Run the server by hand:

```sh
export TELEMETRY_ADMIN_KEY='change-me-admin-key-123'
export TELEMETRY_TOKEN_SECRET='change-me-token-secret-456'
python -m telemetry --db telemetry.db --port 8080     # binds 127.0.0.1 only; Ctrl+C to stop

curl -s -X POST localhost:8080/v1/devices -H "Authorization: Bearer $TELEMETRY_ADMIN_KEY" \
     -H 'Content-Type: application/json' -d '{"device_id":"pump-01"}'
# -> {"device_id":"pump-01","token":"pump-01.<secret>"}
curl -s -X POST localhost:8080/v1/telemetry -H "Authorization: Bearer pump-01.<secret>" \
     -H 'Content-Type: application/json' -d "{\"readings\":[{\"ts\":$(date +%s),\"metric\":\"temp\",\"value\":21.5}]}"
NOW=$(date +%s)   # aggregate queries allow at most 10 000 buckets
curl -s "localhost:8080/v1/telemetry/aggregate?metric=temp&from=$((NOW-86400))&to=$((NOW+60))&bucket=3600&fn=avg" \
     -H "Authorization: Bearer pump-01.<secret>"
```

## Tests

Each test starts a fresh server on `127.0.0.1` with an ephemeral port and a temporary SQLite file. It talks to the server with `http.client` or raw sockets, then shuts it down and joins the thread. The fixture asserts that the thread has stopped.

| File | What it covers |
|---|---|
| `test_api.py` | Registration, hash-only token storage, ingestion, range semantics, aggregation vs a Python reference for all 5 functions, token rotation, 404/405 |
| `test_auth.py` | 10 malformed or wrong credential variants (401 + `WWW-Authenticate`), a tampered token, admin/device key confusion, per-IP lockout after failed attempts |
| `test_validation_http.py` | Malformed JSON, NaN/Infinity, `1e400`, 20 000-deep nesting, booleans, wrong types, timestamp window, batch size limits, 411/413/415, chunked bodies, bad query/aggregation parameters |
| `test_injection.py` | 10 SQL-injection payloads in every input. After each one, the table list, row counts and stored token hashes must be unchanged. Also covers cross-device read denial, forged-device writes and no internal detail in 500 responses |
| `test_concurrency.py` | 16 threads × 25 requests × 4 readings, with exact per-device row counts; 12 simultaneous registrations of one id (exactly one 201); a burst of 60 requests against a 30-token bucket (exactly 30 × 201 and 30 × 429); `Retry-After` |
| `test_units.py` | Token bucket, bearer parsing, keyed hashing, config checks, JSON and query parsing, DB-layer SQL function whitelist |

## Measured results

All measurements are from Windows 11 x86-64 with Python 3.12.10.

- **Test suite:** `185 passed`, about 18 s per run. The suite passed 3 consecutive runs with no flaky failures.
- **Bug-injection check (`python tools/mutation_check.py`):** all 5 injected bugs were caught, and the clean tree passed after restoring.

  | Injected bug | Caught by |
  |---|---|
  | Device secret never compared | 5 tests, incl. `test_auth::test_bad_device_credentials_get_401[wrong-secret]`, `test_rotate_token_invalidates_old_one` |
  | Device filter removed from the range query (data leak) | `test_injection::test_devices_cannot_read_each_others_data` |
  | Rate limiter off-by-one (`>= 0` instead of `>= 1`) | 5 tests, incl. `test_concurrency::test_rate_limit_is_exact_under_concurrency` |
  | Booleans accepted as numbers | `test_validation_http::test_invalid_reading_fields_are_400[bad0]` |
  | Range end inclusive instead of exclusive | `test_api::test_ingest_then_query_range` |

- **Load test (`python tools/bench.py`):** this is one run on a laptop, so expect large variation between machines and disks.

  | Measurement | Result |
  |---|---|
  | Ingestion: 8 clients × 200 requests × 50 readings | 107 requests/s, 5346 readings/s |
  | Ingestion latency | median 36.8 ms, p95 205.9 ms |
  | Range query returning 1000 rows | median 8.7 ms |
  | Aggregate over 10 000 rows in 60 s buckets | median 14.0 ms |

## Limitations

- **For learning only, with no TLS.** Tokens and data travel in clear text. The server binds to `127.0.0.1` only and has no host option.
- **Not a hardened HTTP server.** `http.server` is used with a thread per connection and HTTP/1.0 (no keep-alive). Each request has a socket timeout, but there is no protection against many slow clients exhausting threads.
- **Weak brute-force protection.** It is per IP and in memory, so it resets on restart, cannot be shared across processes, and treats every client behind a NAT as one. The per-device limiter is also in memory.
- **SQLite limits concurrency.** Writes are serialised (WAL mode and a 15 s busy timeout). Throughput is bounded by a single writer and the local disk.
- **Admin model is minimal.** There is one shared admin key, no roles, no audit log and no device deletion. Token rotation is the only way to revoke a device.
- **No data lifecycle management.** There is no retention policy, pagination cursor or downsampling. Range queries are capped by `limit`, up to 10 000 rows.
- **Timestamps are trusted.** They are client-supplied unix seconds, checked only against the server clock window, and duplicates are stored as separate readings.
- **CI not yet run.** The GitHub Actions workflow (ubuntu) is included but has not been run.
