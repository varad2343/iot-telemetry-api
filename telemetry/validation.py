"""Input validation. Everything from the network is untrusted until it passes here."""
from __future__ import annotations

import json
import math
import re
from urllib.parse import parse_qsl

DEVICE_ID_RE = re.compile(r"[A-Za-z0-9_-]{3,64}")
METRIC_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
AGG_FUNCS = {"avg": "AVG", "min": "MIN", "max": "MAX", "sum": "SUM", "count": "COUNT"}
MAX_ABS_VALUE = 1e12


class ValidationError(Exception):
    def __init__(self, details: list[dict]) -> None:
        super().__init__("validation failed")
        self.details = details[:20]


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def parse_json(body: bytes):
    """Strict JSON: UTF-8 only, no NaN/Infinity, top level must be an object."""
    try:
        text = body.decode("utf-8")
        obj = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:  # RecursionError: deep nesting
        raise ValidationError([{"field": "body", "msg": f"malformed JSON: {exc.__class__.__name__}"}])
    if not isinstance(obj, dict):
        raise ValidationError([{"field": "body", "msg": "top-level JSON value must be an object"}])
    return obj


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def valid_device_id(v) -> bool:
    return isinstance(v, str) and DEVICE_ID_RE.fullmatch(v) is not None


def valid_metric(v) -> bool:
    return isinstance(v, str) and METRIC_RE.fullmatch(v) is not None


def validate_registration(obj: dict) -> tuple[str, str]:
    errs = []
    unknown = set(obj) - {"device_id", "description"}
    if unknown:
        errs.append({"field": "body", "msg": f"unknown fields: {sorted(unknown)}"})
    device_id = obj.get("device_id")
    if not valid_device_id(device_id):
        errs.append({"field": "device_id", "msg": "must match [A-Za-z0-9_-]{3,64}"})
    desc = obj.get("description", "")
    if not isinstance(desc, str) or len(desc) > 200 or any(ord(c) < 32 for c in desc):
        errs.append({"field": "description", "msg": "string of at most 200 printable characters"})
    if errs:
        raise ValidationError(errs)
    return device_id, desc


def validate_readings(obj: dict, now: float, max_readings: int, max_age_s: float,
                      max_future_s: float) -> list[tuple[float, str, float]]:
    if set(obj) != {"readings"}:
        raise ValidationError([{"field": "body", "msg": "body must be exactly {\"readings\": [...]}"}])
    readings = obj["readings"]
    if not isinstance(readings, list) or not 1 <= len(readings) <= max_readings:
        raise ValidationError([{"field": "readings", "msg": f"must be a list of 1..{max_readings} items"}])
    out, errs = [], []
    for i, r in enumerate(readings):
        if not isinstance(r, dict) or set(r) != {"ts", "metric", "value"}:
            errs.append({"index": i, "field": "reading", "msg": "must have exactly ts, metric, value"})
            continue
        ts, metric, value = r["ts"], r["metric"], r["value"]
        if not is_number(ts) or not math.isfinite(ts) or not (now - max_age_s <= ts <= now + max_future_s):
            errs.append({"index": i, "field": "ts", "msg": "unix seconds within the accepted window"})
        if not valid_metric(metric):
            errs.append({"index": i, "field": "metric", "msg": "must match [a-z][a-z0-9_]{0,31}"})
        if not is_number(value) or not math.isfinite(value) or abs(value) > MAX_ABS_VALUE:
            errs.append({"index": i, "field": "value", "msg": f"finite number with |value| <= {MAX_ABS_VALUE:g}"})
        if not errs:
            out.append((float(ts), metric, float(value)))
    if errs:
        raise ValidationError(errs)
    return out


def parse_query(qs: str, allowed: set[str], required: set[str]) -> dict[str, str]:
    try:
        pairs = parse_qsl(qs, keep_blank_values=True, strict_parsing=bool(qs), max_num_fields=20)
    except ValueError:
        raise ValidationError([{"field": "query", "msg": "malformed query string"}])
    out: dict[str, str] = {}
    errs = []
    for k, v in pairs:
        if k not in allowed:
            errs.append({"field": k[:40], "msg": "unknown query parameter"})
        elif k in out:
            errs.append({"field": k, "msg": "repeated query parameter"})
        else:
            out[k] = v
    for k in sorted(required - set(out)):
        errs.append({"field": k, "msg": "required"})
    if errs:
        raise ValidationError(errs)
    return out


def query_number(params: dict, name: str, default=None, lo=-math.inf, hi=math.inf, integer=False):
    if name not in params:
        if default is None:
            raise ValidationError([{"field": name, "msg": "required"}])
        return default
    raw = params[name]
    try:
        v = int(raw) if integer else float(raw)
    except ValueError:
        raise ValidationError([{"field": name, "msg": "must be a number"}])
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValidationError([{"field": name, "msg": f"must be within [{lo}, {hi}]"}])
    return v


def validate_time_range(params: dict) -> tuple[float, float]:
    start = query_number(params, "from")
    end = query_number(params, "to")
    if not start < end:
        raise ValidationError([{"field": "to", "msg": "'to' must be greater than 'from'"}])
    return start, end


def validate_metric_param(params: dict) -> str:
    m = params.get("metric")
    if not valid_metric(m):
        raise ValidationError([{"field": "metric", "msg": "must match [a-z][a-z0-9_]{0,31}"}])
    return m


def validate_agg_fn(params: dict) -> str:
    fn = params.get("fn", "avg")
    if fn not in AGG_FUNCS:
        raise ValidationError([{"field": "fn", "msg": f"one of {sorted(AGG_FUNCS)}"}])
    return AGG_FUNCS[fn]
