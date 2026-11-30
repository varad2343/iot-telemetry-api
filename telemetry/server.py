"""HTTP layer: routing, auth, rate limiting, JSON in/out. Standard library only."""
from __future__ import annotations

import json
import math
import re
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from . import auth, db
from .config import Config
from .ratelimit import RateLimiter
from .validation import (ValidationError, parse_json, parse_query, query_number, validate_agg_fn,
                         validate_metric_param, validate_readings, validate_registration,
                         validate_time_range)

LOOPBACK = "127.0.0.1"
ROTATE_RE = re.compile(r"/v1/devices/([A-Za-z0-9_-]{3,64})/rotate")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


class TelemetryServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 128

    def __init__(self, config: Config, port: int = 0) -> None:
        self.config = config
        self.device_limiter = RateLimiter(config.rate_capacity, config.rate_refill_per_s, config.monotonic)
        self.authfail_limiter = RateLimiter(config.authfail_capacity, config.authfail_refill_per_s,
                                            config.monotonic)
        db.init_db(config.db_path)
        super().__init__((LOOPBACK, port), Handler)


def make_server(config: Config, host: str = LOOPBACK, port: int = 0) -> TelemetryServer:
    """Create a server bound to the loopback interface only (this service has no TLS)."""
    if host != LOOPBACK:
        raise ValueError("this learning server only binds to 127.0.0.1 (no TLS)")
    return TelemetryServer(config, port)


class Handler(BaseHTTPRequestHandler):
    server: TelemetryServer
    server_version = "telemetry/0.1"
    sys_version = ""

    # ------------------------------------------------------------ plumbing
    def setup(self) -> None:
        self.timeout = self.server.config.request_timeout_s
        super().setup()

    def log_message(self, fmt: str, *args) -> None:
        if self.server.config.log_requests:
            super().log_message(fmt, *args)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def _send(self, status: int, payload, headers: dict | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _routes(self):
        return {
            "/v1/health": {"GET": self.health},
            "/v1/devices": {"POST": self.register_device, "GET": self.list_devices},
            "/v1/telemetry": {"POST": self.ingest, "GET": self.query},
            "/v1/telemetry/aggregate": {"GET": self.aggregate},
        }

    def _dispatch(self, method: str) -> None:
        self._body_read = False
        try:
            parts = urlsplit(self.path)
            self.query_string = parts.query
            routes = self._routes()
            m = ROTATE_RE.fullmatch(parts.path)
            if m:
                table = {"POST": lambda: self.rotate_token(m.group(1))}
            else:
                table = routes.get(parts.path)
            if table is None:
                raise ApiError(404, "not_found", "no such endpoint")
            handler = table.get(method)
            if handler is None:
                raise ApiError(405, "method_not_allowed", "method not allowed",
                               {"Allow": ", ".join(sorted(table))})
            status, payload = handler()
            self._send(status, payload)
        except ApiError as e:
            self._drain_body()
            self._send(e.status, {"error": e.code, "message": e.message}, e.headers)
        except ValidationError as e:
            self._drain_body()
            self._send(400, {"error": "validation_failed", "details": e.details})
        except Exception:  # never leak internals to the client
            if self.server.config.log_requests:
                traceback.print_exc(file=sys.stderr)
            self._drain_body()
            self._send(500, {"error": "internal", "message": "internal server error"})
        self.close_connection = True

    def _drain_body(self) -> None:
        # Read an unread (small) request body before replying, so closing the socket with
        # unread data does not reset the connection before the client sees the error.
        if self._body_read:
            return
        self._body_read = True
        raw = self.headers.get("Content-Length", "")
        if raw.isdigit() and int(raw) <= self.server.config.max_body_bytes:
            try:
                self.rfile.read(int(raw))
            except OSError:
                pass

    # ------------------------------------------------------------ helpers
    def _read_json(self) -> dict:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")
        if self.headers.get("Transfer-Encoding"):
            raise ApiError(411, "length_required", "chunked bodies are not supported")
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise ApiError(411, "length_required", "Content-Length is required")
        if not raw.isdigit():
            raise ApiError(400, "bad_request", "invalid Content-Length")
        length = int(raw)
        self._body_read = True
        if length > self.server.config.max_body_bytes:
            raise ApiError(413, "payload_too_large", f"body exceeds {self.server.config.max_body_bytes} bytes")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ApiError(400, "bad_request", "incomplete body")
        return parse_json(body)

    def _retry_after(self, seconds: float) -> dict:
        return {"Retry-After": str(3600 if math.isinf(seconds) else max(1, math.ceil(seconds)))}

    def _guard_authfail(self) -> str:
        ip = self.client_address[0]
        if self.server.authfail_limiter.peek(ip) < 1.0:
            raise ApiError(429, "too_many_auth_failures", "too many failed authentication attempts",
                           self._retry_after(1.0 / max(self.server.config.authfail_refill_per_s, 1e-9)))
        return ip

    def _unauthorized(self, ip: str):
        self.server.authfail_limiter.acquire(ip)
        return ApiError(401, "unauthorized", "missing or invalid bearer token",
                        {"WWW-Authenticate": 'Bearer realm="telemetry"'})

    def _require_admin(self) -> None:
        ip = self._guard_authfail()
        cfg = self.server.config
        if not auth.check_admin(cfg.token_secret, cfg.admin_key, auth.bearer(self.headers.get("Authorization"))):
            raise self._unauthorized(ip)

    def _require_device(self, conn) -> tuple[int, str]:
        ip = self._guard_authfail()
        dev = auth.authenticate_device(conn, self.server.config.token_secret,
                                       auth.bearer(self.headers.get("Authorization")))
        if dev is None:
            raise self._unauthorized(ip)
        allowed, retry = self.server.device_limiter.acquire(dev[1])
        if not allowed:
            raise ApiError(429, "rate_limited", "device request rate exceeded", self._retry_after(retry))
        return dev

    # ------------------------------------------------------------ endpoints
    def health(self):
        return 200, {"status": "ok"}

    def register_device(self):
        self._require_admin()
        device_id, desc = validate_registration(self._read_json())
        token = auth.new_token(device_id)
        cfg = self.server.config
        with db.connect(cfg.db_path) as conn:
            try:
                db.insert_device(conn, device_id, desc, auth.hash_token(cfg.token_secret, token), cfg.wall_clock())
            except db.DuplicateDevice:
                raise ApiError(409, "conflict", "device_id already registered")
        return 201, {"device_id": device_id, "token": token}

    def list_devices(self):
        self._require_admin()
        parse_query(self.query_string, set(), set())
        with db.connect(self.server.config.db_path) as conn:
            return 200, {"devices": db.list_devices(conn)}

    def rotate_token(self, device_id: str):
        self._require_admin()
        token = auth.new_token(device_id)
        cfg = self.server.config
        with db.connect(cfg.db_path) as conn:
            if not db.update_token(conn, device_id, auth.hash_token(cfg.token_secret, token)):
                raise ApiError(404, "not_found", "unknown device")
        return 200, {"device_id": device_id, "token": token}

    def ingest(self):
        cfg = self.server.config
        with db.connect(cfg.db_path) as conn:
            pk, _ = self._require_device(conn)
            now = cfg.wall_clock()
            readings = validate_readings(self._read_json(), now, cfg.max_readings, cfg.max_age_s,
                                         cfg.max_future_skew_s)
            n = db.insert_readings(conn, pk, readings, now)
        return 201, {"accepted": n}

    def query(self):
        cfg = self.server.config
        with db.connect(cfg.db_path) as conn:
            pk, device_id = self._require_device(conn)
            p = parse_query(self.query_string, {"metric", "from", "to", "limit"}, {"metric", "from", "to"})
            metric = validate_metric_param(p)
            start, end = validate_time_range(p)
            limit = query_number(p, "limit", default=1000, lo=1, hi=cfg.max_query_rows, integer=True)
            rows = db.query_readings(conn, pk, metric, start, end, limit)
        return 200, {"device_id": device_id, "metric": metric, "from": start, "to": end, "readings": rows}

    def aggregate(self):
        cfg = self.server.config
        with db.connect(cfg.db_path) as conn:
            pk, device_id = self._require_device(conn)
            p = parse_query(self.query_string, {"metric", "from", "to", "bucket", "fn"},
                            {"metric", "from", "to", "bucket"})
            metric = validate_metric_param(p)
            start, end = validate_time_range(p)
            bucket = query_number(p, "bucket", lo=1, hi=86400)
            sql_fn = validate_agg_fn(p)
            if (end - start) / bucket > cfg.max_buckets:
                raise ValidationError([{"field": "bucket", "msg": f"at most {cfg.max_buckets} buckets"}])
            rows = db.aggregate(conn, pk, metric, start, end, bucket, sql_fn)
        return 200, {"device_id": device_id, "metric": metric, "fn": p.get("fn", "avg"),
                     "bucket": bucket, "buckets": rows}
