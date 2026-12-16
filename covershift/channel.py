"""Where outgoing texts go. Every message is also written to the messages table by the agent."""
from __future__ import annotations

import os
from typing import Protocol

import httpx


class Channel(Protocol):
    def send(self, phone: str, body: str) -> None: ...


class SimulatorChannel:
    """Default: messages only live in the database and show up in the browser phone simulator."""

    def send(self, phone: str, body: str) -> None:
        return None


class TwilioChannel:
    """Sends real SMS when TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM are set."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.sid = os.environ["TWILIO_ACCOUNT_SID"]
        self.token = os.environ["TWILIO_AUTH_TOKEN"]
        self.sender = os.environ["TWILIO_FROM"]
        self.http = client or httpx.Client(timeout=10)

    def send(self, phone: str, body: str) -> None:
        resp = self.http.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Messages.json",
            data={"To": phone, "From": self.sender, "Body": body},
            auth=(self.sid, self.token),
        )
        resp.raise_for_status()


def from_env() -> Channel:
    return TwilioChannel() if os.environ.get("TWILIO_ACCOUNT_SID") else SimulatorChannel()
