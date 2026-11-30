"""Malformed and hostile request bodies / parameters are rejected and nothing is stored."""
import socket

import pytest


@pytest.fixture
def tok(api):
    return api.register("val-dev")


def _count(api):
    return api.db_rows("SELECT COUNT(*) FROM readings")[0][0]


@pytest.mark.parametrize("raw", [
    b"{not json",
    b'{"readings": [{"ts": 1, "metric": "t", "value": NaN}]}',
    b'{"readings": [{"ts": 1, "metric": "t", "value": Infinity}]}',
    b'{"readings": [{"ts": 1, "metric": "t", "value": -Infinity}]}',
    b'[1, 2, 3]',
    b'"just a string"',
    b"\xff\xfe\x00{",
    b"",
])
def test_malformed_json_is_400(api, tok, raw):
    r = api.request("POST", "/v1/telemetry", raw=raw, token=tok, headers={"Content-Type": "application/json"})
    assert r.status == 400, r.body
    assert _count(api) == 0


def test_deeply_nested_json_is_400_not_500(api, tok):
    raw = b'{"readings":' + b"[" * 20000 + b"]" * 20000 + b"}"   # under the size cap
    r = api.request("POST", "/v1/telemetry", raw=raw, token=tok, headers={"Content-Type": "application/json"})
    assert r.status == 400, r.body


def _reading(now, **kw):
    d = {"ts": now, "metric": "temp", "value": 1.5}
    d.update(kw)
    return d


@pytest.mark.parametrize("bad", [
    {"value": True},                       # bool is not a number
    {"value": "12"},                       # string number
    {"value": None},
    {"value": 1e13},                       # out of range
    {"ts": "2024-01-01"},
    {"ts": False},
    {"metric": "Temp"},                    # uppercase
    {"metric": "t" * 40},                  # too long
    {"metric": "temp;drop"},
    {"metric": ""},
    {"extra": 1},                          # unknown field
])
def test_invalid_reading_fields_are_400(api, tok, now, bad):
    r = api.post_readings(tok, [_reading(now), _reading(now, **bad)])
    assert r.status == 400, (bad, r.body)
    assert r.body["error"] == "validation_failed"
    assert r.body["details"][0]["index"] == 1
    assert _count(api) == 0                # all-or-nothing: the valid first reading is not stored


def test_overflowing_number_literal_is_rejected(api, tok, now):
    raw = ('{"readings": [{"ts": %r, "metric": "t", "value": 1e400}]}' % now).encode()  # parses to inf
    r = api.request("POST", "/v1/telemetry", raw=raw, token=tok, headers={"Content-Type": "application/json"})
    assert r.status == 400 and r.body["details"][0]["field"] == "value"
    assert _count(api) == 0


def test_timestamp_window(api, tok, now):
    assert api.post_readings(tok, [_reading(now - 31 * 86400)]).status == 400
    assert api.post_readings(tok, [_reading(now + 3600)]).status == 400
    assert api.post_readings(tok, [_reading(now + 60)]).status == 201


def test_reading_count_limits(api, tok, now):
    assert api.post_readings(tok, []).status == 400
    assert api.post_readings(tok, [_reading(now)] * 501).status == 400
    assert api.post_readings(tok, [_reading(now)] * 500).status == 201
    assert _count(api) == 500


def test_body_must_be_exactly_readings(api, tok, now):
    r = api.request("POST", "/v1/telemetry", {"readings": [_reading(now)], "device_id": "other"}, token=tok)
    assert r.status == 400


def test_wrong_content_type_is_415(api, tok, now):
    r = api.request("POST", "/v1/telemetry", raw=b'{"readings": []}', token=tok,
                    headers={"Content-Type": "text/plain"})
    assert r.status == 415


def _raw_http(api, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", api.port), timeout=10) as s:
        s.sendall(request)
        chunks = []
        while True:
            try:
                c = s.recv(65536)
            except ConnectionResetError:
                break
            if not c:
                break
            chunks.append(c)
    return b"".join(chunks)


def test_oversized_body_is_413_without_reading_it(api, tok):
    resp = _raw_http(api, (b"POST /v1/telemetry HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                           b"Authorization: Bearer " + tok.encode() + b"\r\nContent-Length: 100000000\r\n\r\n"))
    assert resp.startswith(b"HTTP/1.0 413")


def test_missing_content_length_is_411(api, tok):
    resp = _raw_http(api, (b"POST /v1/telemetry HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                           b"Authorization: Bearer " + tok.encode() + b"\r\nConnection: close\r\n\r\n"))
    assert resp.startswith(b"HTTP/1.0 411")


def test_chunked_body_is_refused(api, tok):
    resp = _raw_http(api, (b"POST /v1/telemetry HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                           b"Authorization: Bearer " + tok.encode() + b"\r\nTransfer-Encoding: chunked\r\n\r\n"
                           b"2\r\n{}\r\n0\r\n\r\n"))
    assert resp.startswith(b"HTTP/1.0 411")


@pytest.mark.parametrize("qs", [
    "metric=temp&from=0",                          # missing to
    "metric=temp&from=10&to=5",                    # reversed
    "metric=temp&from=nan&to=5",
    "metric=temp&from=0&to=inf",
    "metric=temp&from=0&to=10&limit=0",
    "metric=temp&from=0&to=10&limit=1000000",
    "metric=temp&from=0&to=10&limit=1.5",
    "metric=temp&from=0&to=10&device_id=other",    # unknown parameter
    "metric=temp&metric=hum&from=0&to=10",         # repeated parameter
    "metric=TEMP&from=0&to=10",
])
def test_bad_query_parameters_are_400(api, tok, qs):
    assert api.request("GET", "/v1/telemetry?" + qs, token=tok).status == 400


@pytest.mark.parametrize("qs", [
    "metric=t&from=0&to=10&bucket=0",
    "metric=t&from=0&to=10&bucket=100000",
    "metric=t&from=0&to=10&bucket=10&fn=median",
    "metric=t&from=0&to=100000000&bucket=1",       # too many buckets
    "metric=t&from=0&to=10",                       # bucket required
])
def test_bad_aggregation_parameters_are_400(api, tok, qs):
    assert api.request("GET", "/v1/telemetry/aggregate?" + qs, token=tok).status == 400
