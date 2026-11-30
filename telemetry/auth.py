"""Token issue and verification.

Device tokens look like ``<device_id>.<43 random url-safe chars>``. Only
HMAC-SHA256(server_secret, token) is stored, so a leaked database does not
reveal usable tokens. Comparisons use hmac.compare_digest.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from . import db
from .validation import valid_device_id


def new_token(device_id: str) -> str:
    return f"{device_id}.{secrets.token_urlsafe(32)}"


def hash_token(secret: bytes, token: str) -> str:
    return hmac.new(secret, token.encode("utf-8"), hashlib.sha256).hexdigest()


def bearer(header_value: str | None) -> str | None:
    """Extract the credential from 'Authorization: Bearer <token>'."""
    if not header_value:
        return None
    scheme, _, cred = header_value.partition(" ")
    cred = cred.strip()
    if scheme.lower() != "bearer" or not cred or len(cred) > 200 or not cred.isascii():
        return None
    return cred


def check_admin(secret: bytes, admin_key: str, presented: str | None) -> bool:
    if presented is None:
        return False
    # compare fixed-length digests so the comparison time does not depend on key length
    return hmac.compare_digest(hash_token(secret, presented), hash_token(secret, admin_key))


def authenticate_device(conn, secret: bytes, presented: str | None):
    """Return (device_pk, device_id) or None."""
    if presented is None or "." not in presented:
        return None
    device_id, _, _ = presented.partition(".")
    if not valid_device_id(device_id):
        return None
    row = db.get_device(conn, device_id)
    if row is None:
        hmac.compare_digest(hash_token(secret, presented), "0" * 64)  # similar work on unknown ids
        return None
    pk, dev_id, stored = row
    if not hmac.compare_digest(hash_token(secret, presented), stored):
        return None
    return pk, dev_id
