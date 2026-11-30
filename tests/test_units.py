"""Unit tests for the pieces under the HTTP layer."""
import math

import pytest

from conftest import FakeClock
from telemetry import auth, db
from telemetry.config import Config
from telemetry.ratelimit import RateLimiter
from telemetry.validation import ValidationError, parse_json, parse_query, validate_readings


def test_bucket_refills_and_caps():
    clk = FakeClock(0.0)
    rl = RateLimiter(3, 1.0, clk)
    assert [rl.acquire("k")[0] for _ in range(4)] == [True, True, True, False]
    clk.advance(1.5)
    assert rl.acquire("k")[0] and not rl.acquire("k")[0]
    clk.advance(100)
    assert rl.peek("k") == 3.0             # capped at capacity


def test_retry_after_estimate():
    clk = FakeClock(0.0)
    rl = RateLimiter(1, 0.5, clk)
    rl.acquire("k")
    allowed, retry = rl.acquire("k")
    assert not allowed and retry == pytest.approx(2.0)
    assert RateLimiter(1, 0, clk).acquire("z") == (True, 0.0)


def test_bucket_with_no_refill_reports_infinite_retry():
    rl = RateLimiter(1, 0, FakeClock())
    rl.acquire("k")
    assert rl.acquire("k") == (False, math.inf)


def test_token_hashing_is_keyed():
    assert auth.hash_token(b"k" * 16, "a.b") != auth.hash_token(b"j" * 16, "a.b")
    assert len(auth.hash_token(b"k" * 16, "a.b")) == 64


@pytest.mark.parametrize("header,expected", [
    ("Bearer abc", "abc"), ("bearer abc", "abc"), ("Bearer  abc ", "abc"),
    ("Basic abc", None), ("Bearer", None), (None, None), ("Bearer café", None),
])
def test_bearer_parsing(header, expected):
    assert auth.bearer(header) == expected


def test_config_rejects_weak_secrets():
    with pytest.raises(ValueError):
        Config(db_path="x", admin_key="short", token_secret=b"x" * 16)
    with pytest.raises(ValueError):
        Config(db_path="x", admin_key="x" * 16, token_secret=b"short")


def test_parse_json_rejects_nan_and_non_objects():
    for raw in (b"NaN", b'{"a": NaN}', b"[]", b"null"):
        with pytest.raises(ValidationError):
            parse_json(raw)


def test_validate_readings_returns_normalised_tuples():
    out = validate_readings({"readings": [{"ts": 10, "metric": "t", "value": 2}]}, 10.0, 5, 100, 5)
    assert out == [(10.0, "t", 2.0)] and isinstance(out[0][2], float)


def test_parse_query_rejects_unknown_and_repeated():
    assert parse_query("a=1&b=2", {"a", "b"}, {"a"}) == {"a": "1", "b": "2"}
    for qs in ("a=1&c=3", "a=1&a=2", "b=2", "a=1&&&"):
        with pytest.raises(ValidationError):
            parse_query(qs, {"a", "b"}, {"a"})


def test_aggregate_refuses_unlisted_sql_function(tmp_path):
    path = str(tmp_path / "u.db")
    db.init_db(path)
    with db.connect(path) as conn:
        with pytest.raises(ValueError):
            db.aggregate(conn, 1, "t", 0, 10, 1, "AVG(value)); DROP TABLE readings; --")
        assert conn.execute("SELECT COUNT(*) FROM readings").fetchone() == (0,)
