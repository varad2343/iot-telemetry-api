"""Fixtures: a real server on 127.0.0.1:<ephemeral port>, stopped after each test."""
from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
from dataclasses import dataclass

import pytest

from telemetry.config import Config
from telemetry.server import make_server

ADMIN_KEY = "test-admin-key-0123456789"
TOKEN_SECRET = b"test-token-secret-0123456789"


@dataclass
class Response:
    status: int
    headers: dict
    body: dict | None
    raw: bytes


class Api:
    def __init__(self, port: int, db_path: str, config: Config) -> None:
        self.port, self.db_path, self.config = port, db_path, config

    def request(self, method: str, path: str, body=None, token: str | None = None,
                headers: dict | None = None, raw: bytes | None = None) -> Response:
        h = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            payload = resp.read()
        finally:
            conn.close()
        parsed = json.loads(payload) if payload else None
        return Response(resp.status, {k.lower(): v for k, v in resp.getheaders()}, parsed, payload)

    def admin(self, method: str, path: str, body=None) -> Response:
        return self.request(method, path, body=body, token=ADMIN_KEY)

    def register(self, device_id: str) -> str:
        r = self.admin("POST", "/v1/devices", {"device_id": device_id})
        assert r.status == 201, r
        return r.body["token"]

    def post_readings(self, token: str, readings: list) -> Response:
        return self.request("POST", "/v1/telemetry", {"readings": readings}, token=token)

    def db_rows(self, sql: str, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def advance(self, dt: float) -> None:
        with self._lock:
            self.t += dt


@pytest.fixture
def make_api(tmp_path):
    """Factory: make_api(**config_overrides) -> Api bound to a fresh server + database."""
    started = []

    def factory(**overrides) -> Api:
        db_path = str(tmp_path / f"t{len(started)}.db")
        cfg = Config(db_path=db_path, admin_key=ADMIN_KEY, token_secret=TOKEN_SECRET, **overrides)
        srv = make_server(cfg)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        started.append((srv, t))
        return Api(srv.server_address[1], db_path, cfg)

    yield factory
    for srv, t in started:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)
        assert not t.is_alive(), "server thread did not stop"


@pytest.fixture
def api(make_api) -> Api:
    return make_api()


@pytest.fixture
def now() -> float:
    return time.time()
