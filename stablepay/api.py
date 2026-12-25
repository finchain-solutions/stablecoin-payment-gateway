"""HTTP API and a minimal hosted checkout page (standard library only).

    POST /v1/invoices        create an invoice        (Authorization: Bearer <api key>)
    GET  /v1/invoices/{id}   read an invoice          (Authorization: Bearer <api key>)
    GET  /pay/{id}           checkout page for the customer (public; ids are unguessable)
    GET  /health             liveness check

Put it behind a TLS-terminating reverse proxy in production.
"""
import hmac
import html
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .gateway import GatewayError
from .tokens import get_chain

log = logging.getLogger(__name__)
MAX_BODY = 64 * 1024

CHECKOUT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}<title>Pay {amount} {token}</title>
<style>
:root {{ color-scheme: light dark; --fg:#111; --muted:#666; --bg:#fff; --card:#f5f6f8; --accent:#2f6fed; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg:#eee; --muted:#9aa; --bg:#111418; --card:#1b2027; --accent:#6c9bff; }} }}
body {{ font: 16px/1.5 system-ui, sans-serif; background: var(--bg); color: var(--fg); margin: 0; }}
main {{ max-width: 460px; margin: 40px auto; padding: 0 16px; }}
.card {{ background: var(--card); border-radius: 12px; padding: 20px; }}
.label {{ color: var(--muted); font-size: 13px; margin-top: 14px; }}
.value {{ font-family: ui-monospace, monospace; word-break: break-all; }}
.amount {{ font-size: 28px; font-weight: 600; }}
.status {{ display: inline-block; padding: 2px 10px; border-radius: 99px; background: var(--accent); color: #fff; font-size: 13px; }}
.warn {{ font-size: 14px; color: var(--muted); margin-top: 16px; }}
a.button {{ display: block; text-align: center; margin-top: 18px; padding: 12px; border-radius: 8px; background: var(--accent); color: #fff; text-decoration: none; }}
</style></head>
<body><main><div class="card">
<span class="status">{status}</span>
<div class="label">Amount</div><div class="amount">{amount} {token}</div>
<div class="label">Network</div><div>{network}</div>
<div class="label">Send to</div><div class="value">{pay_to}</div>
<div class="label">Token contract</div><div class="value">{token_address}</div>
<div class="label">Received</div><div>{received} {token} confirmed, {pending} {token} confirming</div>
<div class="label">Expires</div><div>{expires}</div>
<a class="button" href="{uri}">Open in wallet</a>
<p class="warn">Send only {token} on {network}, exactly {amount}. Tokens sent on another network or from another contract will not be credited automatically.</p>
</div></main></body></html>
"""


def render_checkout(invoice) -> str:
    data = invoice.to_dict()
    chain = get_chain(invoice.chain_id)
    esc = html.escape
    return CHECKOUT_PAGE.format(
        refresh='<meta http-equiv="refresh" content="15">' if invoice.is_open else "",
        status=esc(data["status"]), amount=esc(data["amount_due"]), token=esc(invoice.token),
        network=esc(chain.name + (" (testnet)" if chain.testnet else "")), pay_to=esc(invoice.pay_to),
        token_address=esc(invoice.token_address), received=esc(data["received_confirmed"]),
        pending=esc(data["received_pending"]),
        expires=esc(time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(invoice.expires_at))),
        uri=esc(data["payment_uri"], quote=True),
    )


def build_handler(gateway, api_key: str):
    expected_key = api_key.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "stablepay/1.0"
        sys_version = ""

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        def _send(self, status: int, body, content_type="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _authorised(self) -> bool:
            header = self.headers.get("Authorization", "")
            token = header[7:].encode() if header.startswith("Bearer ") else b""
            if hmac.compare_digest(token, expected_key):
                return True
            self._send(401, {"error": "Missing or wrong API key"})
            return False

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/health":
                return self._send(200, {"ok": True})
            if path.startswith("/pay/"):
                invoice = gateway.get_invoice(path[len("/pay/"):])
                if invoice is None:
                    return self._send(404, b"Invoice not found", "text/plain; charset=utf-8")
                return self._send(200, render_checkout(invoice).encode(), "text/html; charset=utf-8")
            if path.startswith("/v1/invoices/"):
                if not self._authorised():
                    return None
                invoice = gateway.get_invoice(path[len("/v1/invoices/"):])
                if invoice is None:
                    return self._send(404, {"error": "Invoice not found"})
                return self._send(200, invoice.to_dict())
            return self._send(404, {"error": "Not found"})

        def do_POST(self):
            if urlsplit(self.path).path != "/v1/invoices":
                return self._send(404, {"error": "Not found"})
            if not self._authorised():
                return None
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "Bad Content-Length"})
            if length < 0:  # rfile.read(-1) would wait until the client disconnects
                return self._send(400, {"error": "Bad Content-Length"})
            if length > MAX_BODY:
                return self._send(413, {"error": "Body too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return self._send(400, {"error": "Body must be JSON"})
            if not isinstance(body, dict):
                return self._send(400, {"error": "Body must be a JSON object"})
            missing = [k for k in ("amount", "token", "chain_id") if k not in body]
            if missing:
                return self._send(400, {"error": f"Missing fields: {', '.join(missing)}"})
            try:
                invoice = gateway.create_invoice(
                    amount=body["amount"], token=body["token"], chain_id=body["chain_id"],
                    order_id=body.get("order_id"), ttl=body.get("ttl_seconds"),
                    metadata=body.get("metadata"),
                )
            except GatewayError as exc:
                return self._send(exc.status, {"error": str(exc)})
            data = invoice.to_dict()
            data["checkout_path"] = f"/pay/{invoice.id}"
            return self._send(201, data)

    return Handler


def make_server(gateway, host: str, port: int, api_key: str) -> ThreadingHTTPServer:
    if not api_key or len(api_key) < 16:
        raise ValueError("API key must be at least 16 characters")
    return ThreadingHTTPServer((host, port), build_handler(gateway, api_key))
