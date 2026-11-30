"""SQLite storage. Every statement uses bound parameters; the only interpolated SQL
fragment is the aggregate function name, taken from a fixed whitelist."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id          INTEGER PRIMARY KEY,
    device_id   TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    token_hash  TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY,
    device_pk   INTEGER NOT NULL REFERENCES devices(id),
    metric      TEXT NOT NULL,
    ts          REAL NOT NULL,
    value       REAL NOT NULL,
    received_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS readings_lookup ON readings(device_pk, metric, ts);
"""

ALLOWED_SQL_AGGS = frozenset({"AVG", "MIN", "MAX", "SUM", "COUNT"})


class DuplicateDevice(Exception):
    pass


def init_db(path: str) -> None:
    with connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


@contextmanager
def connect(path: str):
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        yield conn
    finally:
        conn.close()


def insert_device(conn, device_id: str, description: str, token_hash: str, now: float) -> None:
    try:
        conn.execute("INSERT INTO devices(device_id, description, token_hash, created_at) VALUES (?,?,?,?)",
                     (device_id, description, token_hash, now))
    except sqlite3.IntegrityError as exc:
        raise DuplicateDevice(device_id) from exc


def update_token(conn, device_id: str, token_hash: str) -> bool:
    cur = conn.execute("UPDATE devices SET token_hash = ? WHERE device_id = ?", (token_hash, device_id))
    return cur.rowcount == 1


def get_device(conn, device_id: str):
    return conn.execute("SELECT id, device_id, token_hash FROM devices WHERE device_id = ?",
                        (device_id,)).fetchone()


def list_devices(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT d.device_id, d.description, d.created_at, COUNT(r.id) FROM devices d "
        "LEFT JOIN readings r ON r.device_pk = d.id GROUP BY d.id ORDER BY d.device_id").fetchall()
    return [{"device_id": r[0], "description": r[1], "created_at": r[2], "readings": r[3]} for r in rows]


def insert_readings(conn, device_pk: int, readings, now: float) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany("INSERT INTO readings(device_pk, metric, ts, value, received_at) VALUES (?,?,?,?,?)",
                         [(device_pk, m, ts, v, now) for ts, m, v in readings])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return len(readings)


def query_readings(conn, device_pk: int, metric: str, start: float, end: float, limit: int):
    rows = conn.execute(
        "SELECT ts, value FROM readings WHERE device_pk = ? AND metric = ? AND ts >= ? AND ts < ? "
        "ORDER BY ts, id LIMIT ?", (device_pk, metric, start, end, limit)).fetchall()
    return [{"ts": ts, "value": v} for ts, v in rows]


def aggregate(conn, device_pk: int, metric: str, start: float, end: float, bucket: float, sql_fn: str):
    if sql_fn not in ALLOWED_SQL_AGGS:       # defence in depth: never interpolate anything else
        raise ValueError("aggregate function not allowed")
    rows = conn.execute(
        f"SELECT CAST((ts - ?) / ? AS INTEGER) AS b, {sql_fn}(value), COUNT(*) FROM readings "
        "WHERE device_pk = ? AND metric = ? AND ts >= ? AND ts < ? GROUP BY b ORDER BY b",
        (start, bucket, device_pk, metric, start, end)).fetchall()
    return [{"start": start + b * bucket, "value": v, "count": n} for b, v, n in rows]
