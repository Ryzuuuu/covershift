"""Check that a webhook really came from Twilio.

Twilio signs each request: base64(HMAC-SHA1(auth_token, url + every POST field
name and value, sorted by name)) in the X-Twilio-Signature header. Without this
check, anyone who finds the webhook URL could text "YES" as any caregiver.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping


def signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def is_valid(auth_token: str, url: str, params: Mapping[str, str], header: str | None) -> bool:
    if not header:
        return False
    return hmac.compare_digest(signature(auth_token, url, params), header)
