"""Everything about SMS: where outgoing texts go, and proof that incoming ones came from Twilio.

Twilio signs each webhook: base64(HMAC-SHA1(auth_token, url + every POST field
name and value, sorted by name)) in the X-Twilio-Signature header. Without that
check, anyone who finds the webhook URL could text "YES" as any caregiver.
Every outgoing message is also written to the messages table by the agent.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
from collections.abc import Mapping
from typing import Protocol

import httpx

from .config import log


def signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def is_valid(auth_token: str, url: str, params: Mapping[str, str], header: str | None) -> bool:
    if not header:
        return False
    return hmac.compare_digest(signature(auth_token, url, params), header)

logger = logging.getLogger("covershift.sms")


class Channel(Protocol):
    def send(self, phone: str, body: str) -> None: ...


class SimulatorChannel:
    """Demo: messages only live in the database and show up in the browser phone simulator."""

    def send(self, phone: str, body: str) -> None:
        return None


class SendFailed(RuntimeError):
    pass


class TwilioChannel:
    """Real SMS through Twilio's REST API.

    Retries rate limits and server errors with backoff. If a text still cannot be
    sent, it raises, the agent step fails, and the callout goes to a human, which is
    safer than believing a caregiver was offered a shift they never saw.
    """

    def __init__(self, sid: str, token: str, sender: str, client: httpx.Client | None = None,
                 attempts: int = 3, backoff: float = 0.5) -> None:
        self.url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
        self.auth = (sid, token)
        self.sender = sender
        self.http = client or httpx.Client(timeout=10)
        self.attempts, self.backoff = attempts, backoff

    def send(self, phone: str, body: str) -> None:
        for attempt in range(1, self.attempts + 1):
            try:
                resp = self.http.post(self.url, data={"To": phone, "From": self.sender, "Body": body}, auth=self.auth)
            except httpx.TransportError as exc:
                error = f"network: {exc.__class__.__name__}"
            else:
                if resp.status_code < 300:
                    log(logger, logging.INFO, "sms sent", sid=resp.json().get("sid"))
                    return
                if resp.status_code != 429 and resp.status_code < 500:
                    raise SendFailed(f"twilio rejected the message: {resp.status_code} {resp.text[:200]}")
                error = f"http {resp.status_code}"
            log(logger, logging.WARNING, "sms send retry", attempt=attempt, error=error)
            if attempt < self.attempts:
                time.sleep(self.backoff * 2 ** (attempt - 1))
        raise SendFailed(f"could not send after {self.attempts} attempts")
