import json
import socket
import threading
import unittest
import urllib.error
import urllib.request

from stablepay import WebhookDispatcher, verify
from stablepay.api import make_server

from helpers import CHAIN_ID, Env

API_KEY = "test-api-key-0123456789"
SECRET = "test-webhook-secret-123"


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.server = make_server(self.env.gateway, "127.0.0.1", 0, API_KEY)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, body=None, key=API_KEY):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def test_create_read_and_checkout(self):
        status, body = self.request("POST", "/v1/invoices",
                                    {"amount": "19.99", "token": "USDC", "chain_id": CHAIN_ID,
                                     "order_id": "A-1", "metadata": {"customer": "42"}})
        self.assertEqual(status, 201, body)
        created = json.loads(body)
        self.assertEqual(created["amount_due"], "19.990000")
        self.assertTrue(created["payment_uri"].startswith("ethereum:0x"))
        status, body = self.request("GET", f"/v1/invoices/{created['id']}")
        self.assertEqual((status, json.loads(body)["order_id"]), (200, "A-1"))
        status, page = self.request("GET", created["checkout_path"], key=None)
        self.assertEqual(status, 200)
        self.assertIn("19.990000", page)
        self.assertIn(created["pay_to"], page)

    def test_errors(self):
        self.assertEqual(self.request("POST", "/v1/invoices", {"amount": "1"}, key=None)[0], 401)
        self.assertEqual(self.request("POST", "/v1/invoices", {"amount": "1"}, key="wrong-key-000000000")[0], 401)
        self.assertEqual(self.request("POST", "/v1/invoices", {"amount": "1"})[0], 400)
        self.assertEqual(self.request("POST", "/v1/invoices",
                                      {"amount": 1.5, "token": "USDC", "chain_id": CHAIN_ID})[0], 400)
        self.assertEqual(self.request("GET", "/v1/invoices/inv_nope")[0], 404)
        self.assertEqual(self.request("GET", "/pay/inv_nope", key=None)[0], 404)
        self.assertEqual(self.request("GET", "/health", key=None)[0], 200)
        body = {"amount": "1", "token": "USDC", "chain_id": CHAIN_ID, "order_id": "dup"}
        self.assertEqual(self.request("POST", "/v1/invoices", body)[0], 201)
        self.assertEqual(self.request("POST", "/v1/invoices", {**body, "amount": "2"})[0], 409)

    def test_checkout_escapes_html(self):
        inv = self.env.gateway.create_invoice("1", "USDC", CHAIN_ID, metadata={"x": "<script>"})
        status, page = self.request("GET", f"/pay/{inv.id}", key=None)
        self.assertEqual(status, 200)
        self.assertNotIn("<script>", page)

    def test_short_api_key_is_refused(self):
        with self.assertRaises(ValueError):
            make_server(self.env.gateway, "127.0.0.1", 0, "short")

    def test_negative_content_length_does_not_block_the_server(self):
        with socket.create_connection(self.server.server_address, timeout=5) as sock:
            sock.sendall(b"POST /v1/invoices HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
                         + API_KEY.encode() + b"\r\nContent-Length: -1\r\n\r\n")
            self.assertIn(b" 400 ", sock.recv(100))


class DispatcherTest(unittest.TestCase):
    def test_non_ascii_signature_is_refused_not_raised(self):
        self.assertFalse(verify(SECRET, b"{}", "t=1000,v1=\u00e9", now=1000))

    def test_delivers_signed_events_and_retries_with_backoff(self):
        env = Env()
        calls = []
        responses = iter([500, 200])

        def post(url, body, headers):
            calls.append((body, headers))
            status = next(responses, 200)
            return status

        dispatcher = WebhookDispatcher(env.store, "https://example.test/hook", SECRET, post=post, clock=env.clock)
        inv = env.gateway.create_invoice("1", "USDC", CHAIN_ID)
        self.assertEqual(dispatcher.deliver_due(), 0)  # first attempt gets HTTP 500
        self.assertEqual(dispatcher.deliver_due(), 0)  # not due yet
        env.clock.advance(30)
        self.assertEqual(dispatcher.deliver_due(), 1)
        body, headers = calls[-1]
        self.assertTrue(verify(SECRET, body, headers["Stablepay-Signature"], now=env.clock()))
        payload = json.loads(body)
        self.assertEqual((payload["type"], payload["data"]["id"]), ("invoice.created", inv.id))
        self.assertEqual(headers["Stablepay-Event-Id"], payload["id"])

    def test_gives_up_after_max_attempts(self):
        env = Env()

        def post(url, body, headers):
            raise ConnectionError("receiver down")

        dispatcher = WebhookDispatcher(env.store, "https://example.test/hook", SECRET, post=post,
                                       clock=env.clock, max_attempts=3)
        env.gateway.create_invoice("1", "USDC", CHAIN_ID)
        for _ in range(5):
            dispatcher.deliver_due()
            env.clock.advance(7 * 3600)
        event = env.store.events()[0]
        self.assertEqual((event["attempts"], event["failed"]), (3, 1))
        self.assertIn("receiver down", event["last_error"])

    def test_validates_settings(self):
        env = Env()
        with self.assertRaises(ValueError):
            WebhookDispatcher(env.store, "file:///etc/passwd", SECRET)
        with self.assertRaises(ValueError):
            WebhookDispatcher(env.store, "https://example.test", "short")


if __name__ == "__main__":
    unittest.main()
