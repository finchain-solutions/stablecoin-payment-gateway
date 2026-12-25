"""A minimal webhook receiver that verifies signatures and handles duplicates.

    STABLEPAY_WEBHOOK_SECRET=... python examples/webhook_receiver.py

Then set "webhook": {"url": "http://127.0.0.1:9000/webhooks/stablepay", ...} in config.json.
Copy the pattern into your own backend: verify, deduplicate by event id,
act on the invoice status in the payload, and answer 2xx quickly.
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from stablepay.webhooks import SIGNATURE_HEADER, verify  # noqa: E402

SECRET = os.environ.get("STABLEPAY_WEBHOOK_SECRET", "")
seen_event_ids = set()  # use a database table with a unique key in production


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(max(0, int(self.headers.get("Content-Length") or 0)))
        if not verify(SECRET, body, self.headers.get(SIGNATURE_HEADER, "")):
            self.send_response(401)
            self.end_headers()
            return
        event = json.loads(body)
        if event["id"] not in seen_event_ids:
            seen_event_ids.add(event["id"])
            data = event["data"]
            if event["type"] in ("invoice.paid", "invoice.overpaid"):
                print(f"FULFIL order {data.get('order_id')} (invoice {data['id']}, {data['status']})", flush=True)
            elif event["type"] == "invoice.underpaid":
                print(f"CONTACT customer: invoice {data['id']} received {data['received_confirmed']}", flush=True)
            else:
                print(f"{event['type']}: {data.get('id') or data.get('tx_hash')}", flush=True)
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if len(SECRET) < 16:
        sys.exit("Set STABLEPAY_WEBHOOK_SECRET (at least 16 characters)")
    print("listening on http://127.0.0.1:9000/webhooks/stablepay", flush=True)
    HTTPServer(("127.0.0.1", 9000), Receiver).serve_forever()
