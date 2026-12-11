"""Minimal Ethereum JSON-RPC client (standard library only)."""
import itertools
import json
import time
import urllib.error
import urllib.request

_RETRYABLE_HTTP = {429, 500, 502, 503, 504}


class RpcError(Exception):
    """The node returned an error or could not be reached."""


class JsonRpcClient:
    def __init__(self, url: str, timeout: float = 15.0, retries: int = 3, backoff: float = 0.5):
        if not url.startswith(("https://", "http://")):
            raise ValueError("RPC URL must start with https:// or http://")
        self.url = url
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self._ids = itertools.count(1)

    def call(self, method: str, params: list):
        payload = json.dumps({"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                              "params": params}).encode()
        last_error = RpcError(f"{method}: no attempt made")
        for attempt in range(self.retries + 1):
            request = urllib.request.Request(
                self.url, data=payload, method="POST",
                headers={"Content-Type": "application/json", "User-Agent": "stablepay/0.1"},
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    body = json.loads(response.read())
            except urllib.error.HTTPError as exc:
                last_error = RpcError(f"{method}: HTTP {exc.code}")
                if exc.code not in _RETRYABLE_HTTP:
                    raise last_error from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
                last_error = RpcError(f"{method}: {type(exc).__name__}: {exc}")
            else:
                if isinstance(body, dict) and body.get("error"):
                    error = body["error"]
                    message = error.get("message", error) if isinstance(error, dict) else error
                    raise RpcError(f"{method}: {message}")
                if not isinstance(body, dict) or "result" not in body:
                    raise RpcError(f"{method}: malformed response")
                return body["result"]
            if attempt < self.retries:
                time.sleep(self.backoff * 2 ** attempt)
        raise last_error

    def get_chain_id(self) -> int:
        return int(self.call("eth_chainId", []), 16)

    def block_number(self) -> int:
        return int(self.call("eth_blockNumber", []), 16)

    def get_logs(self, from_block: int, to_block: int, addresses: list, topics: list) -> list:
        return self.call("eth_getLogs", [{
            "fromBlock": hex(from_block), "toBlock": hex(to_block),
            "address": addresses, "topics": topics,
        }])

    def eth_call(self, to: str, data: str) -> str:
        return self.call("eth_call", [{"to": to, "data": data}, "latest"])
