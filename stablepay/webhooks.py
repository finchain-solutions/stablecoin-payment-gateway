"""Signed webhooks with retries.

Every request carries a header like:

    Stablepay-Signature: t=1733900000,v1=5f2b...

where v1 = HMAC-SHA256(secret, f"{t}." + raw_body). Receivers must verify it
with `verify()` (or the same few lines in their language), reject old
timestamps, and treat events as at-least-once: the same event id can arrive
twice, and events for one invoice can arrive out of order. Each event carries
the full invoice snapshot, so act on its `status`, not on arrival order.
"""
import hashlib
import hmac
import logging
import time
import urllib.error
import urllib.request

SIGNATURE_HEADER = "Stablepay-Signature"
EVENT_ID_HEADER = "Stablepay-Event-Id"

log = logging.getLogger(__name__)


def _key(secret) -> bytes:
    return secret.encode() if isinstance(secret, str) else bytes(secret)


def sign(secret, body: bytes, timestamp: int) -> str:
    mac = hmac.new(_key(secret), f"{int(timestamp)}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={int(timestamp)},v1={mac}"


def verify(secret, body: bytes, header: str, tolerance: float = 300, now: float | None = None) -> bool:
    """True if the signature header matches the body and is fresh."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp = int(parts["t"])
        received = parts["v1"]
    except (AttributeError, KeyError, ValueError):
        return False
    now = time.time() if now is None else now
    if abs(now - timestamp) > tolerance:
        return False
    expected = sign(secret, body, timestamp).split("v1=", 1)[1]
    return hmac.compare_digest(expected.encode(), received.encode())  # str would fail on non-ASCII headers


def http_post(url: str, body: bytes, headers: dict, timeout: float = 10.0) -> int:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


class WebhookDispatcher:
    def __init__(self, store, url: str, secret, post=http_post, clock=time.time, max_attempts: int = 15):
        if not url.startswith(("https://", "http://")):
            raise ValueError("Webhook URL must start with https:// or http://")
        if not secret or len(_key(secret)) < 16:
            raise ValueError("Webhook secret must be at least 16 characters")
        self.store = store
        self.url = url
        self.secret = secret
        self.post = post
        self.clock = clock
        self.max_attempts = max_attempts

    @staticmethod
    def backoff(attempts: int) -> float:
        """30s, 1m, 2m, 4m ... capped at 6h. 15 attempts span about 2.5 days."""
        return min(30 * 2 ** (attempts - 1), 6 * 3600)

    def deliver_due(self, limit: int = 50) -> int:
        delivered = 0
        for event in self.store.due_events(self.clock(), limit):
            now = self.clock()
            body = event["payload"].encode()
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "stablepay-webhooks/1.0",
                SIGNATURE_HEADER: sign(self.secret, body, int(now)),
                EVENT_ID_HEADER: event["id"],
            }
            try:
                status = self.post(self.url, body, headers)
                error = None if 200 <= status < 300 else f"HTTP {status}"
            except Exception as exc:  # network errors, timeouts, anything the receiver does
                error = f"{type(exc).__name__}: {exc}"
            if error is None:
                self.store.mark_event_delivered(event["id"], now)
                delivered += 1
                continue
            attempts = event["attempts"] + 1
            failed = attempts >= self.max_attempts
            self.store.mark_event_retry(event["id"], attempts, now + self.backoff(attempts), error, failed)
            log.warning("webhook %s attempt %s failed: %s%s", event["id"], attempts, error,
                        " (giving up)" if failed else "")
        return delivered
