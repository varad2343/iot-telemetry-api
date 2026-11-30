"""Authentication failures over real HTTP."""
import pytest

from conftest import ADMIN_KEY

READING = [{"ts": 0, "metric": "t", "value": 1}]


@pytest.fixture
def dev(api):
    return api.register("auth-dev")


@pytest.mark.parametrize("header", [
    None,                                   # missing
    "",                                     # empty
    "Basic dXNlcjpwYXNz",                   # wrong scheme
    "Bearer",                               # no credential
    "Bearer    ",                           # blank credential
    "Bearer garbage",                       # no device prefix
    "Bearer auth-dev.wrongsecretwrongsecretwrongsecret",   # right device, wrong secret
    "Bearer nosuch-dev.abcdefabcdefabcdefabcdef",          # unknown device
    "Bearer ../../etc.passwd",              # invalid device id
    "Bearer " + "a" * 500,                  # oversized
], ids=["missing", "empty", "basic", "no-cred", "blank-cred", "no-prefix", "wrong-secret",
        "unknown-device", "bad-device-id", "oversized"])
def test_bad_device_credentials_get_401(api, dev, header, now):
    h = {} if header is None else {"Authorization": header}
    r = api.request("POST", "/v1/telemetry", {"readings": [{"ts": now, "metric": "t", "value": 1}]}, headers=h)
    assert r.status == 401, (header, r.body)
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert api.db_rows("SELECT COUNT(*) FROM readings") == [(0,)]


def test_token_with_tampered_last_char_is_rejected(api, dev, now):
    bad = dev[:-1] + ("A" if dev[-1] != "A" else "B")
    assert api.post_readings(bad, [{"ts": now, "metric": "t", "value": 1}]).status == 401


def test_device_token_is_not_an_admin_key(api, dev):
    r = api.request("POST", "/v1/devices", {"device_id": "evil-01"}, token=dev)
    assert r.status == 401
    assert api.request("GET", "/v1/devices", token=dev).status == 401
    assert api.db_rows("SELECT COUNT(*) FROM devices") == [(1,)]


def test_admin_key_is_not_a_device_token(api):
    assert api.request("GET", "/v1/telemetry?metric=t&from=0&to=1", token=ADMIN_KEY).status == 401


def test_admin_key_prefix_or_case_variant_rejected(api):
    for key in (ADMIN_KEY[:-1], ADMIN_KEY.upper(), ADMIN_KEY + "x"):
        assert api.request("POST", "/v1/devices", {"device_id": "x-123"}, token=key).status == 401


def test_repeated_auth_failures_are_throttled_per_ip(make_api, now):
    api = make_api(authfail_capacity=5, authfail_refill_per_s=0.001)
    token = api.register("victim-1")
    codes = [api.post_readings("victim-1.guess%d" % i, READING).status for i in range(8)]
    assert codes == [401] * 5 + [429] * 3
    # while locked out even the valid token is refused, and Retry-After is set
    r = api.post_readings(token, [{"ts": now, "metric": "t", "value": 1}])
    assert r.status == 429 and int(r.headers["retry-after"]) >= 1
