"""An in-memory EVM chain for tests and the demo: mine blocks, send token
transfers, and trigger reorgs. It answers the same calls as JsonRpcClient."""
import hashlib

from .abi import TRANSFER_TOPIC, address_to_topic
from .rpc import RpcError


def _hash(text: str) -> str:
    return "0x" + hashlib.sha256(text.encode()).hexdigest()


class FakeChain:
    def __init__(self, chain_id: int = 84532, max_block_range: int | None = None, logs_lag: int = 0):
        self.chain_id = chain_id
        self.max_block_range = max_block_range  # simulate provider limits
        self.logs_lag = logs_lag  # simulate a load-balanced RPC whose logs node is behind
        self.log_queries = 0
        self._blocks = []
        self._mempool = []
        self._nonce = 0
        self._fork = 0
        self.mine()  # genesis

    # -- chain control ----------------------------------------------------
    def transfer(self, token: str, sender: str, to: str, amount: int) -> str:
        """Queue a token transfer; it lands in the next mined block."""
        self._nonce += 1
        tx_hash = _hash(f"tx:{self._nonce}")
        self._mempool.append({"tx": tx_hash, "token": token.lower(), "from": sender.lower(),
                              "to": to.lower(), "amount": int(amount)})
        return tx_hash

    def mine(self, blocks: int = 1) -> int:
        for _ in range(blocks):
            number = len(self._blocks)
            txs, self._mempool = self._mempool, []
            self._blocks.append({"number": number, "hash": _hash(f"block:{number}:{self._fork}"), "txs": txs})
        return self.block_number()

    def reorg(self, depth: int, keep_transactions: bool = True) -> None:
        """Replace the last `depth` blocks. Their transactions are re-included
        in the first new block, or dropped if keep_transactions is False."""
        dropped = self._blocks[-depth:]
        del self._blocks[-depth:]
        self._fork += 1
        if keep_transactions:
            self._mempool = [tx for block in dropped for tx in block["txs"]] + self._mempool
        self.mine(depth)

    # -- JSON-RPC surface -------------------------------------------------
    def get_chain_id(self) -> int:
        return self.chain_id

    def block_number(self) -> int:
        return len(self._blocks) - 1

    def get_logs(self, from_block: int, to_block: int, addresses: list, topics: list) -> list:
        self.log_queries += 1
        if self.max_block_range and to_block - from_block + 1 > self.max_block_range:
            raise RpcError("eth_getLogs: block range limit exceeded")
        logs_head = self.block_number() - self.logs_lag
        if to_block > logs_head:
            raise RpcError(f"eth_getLogs: block range extends beyond current head block: "
                           f"requested {to_block}, head {logs_head}")
        tokens = {a.lower() for a in addresses}
        recipients = {t.lower() for t in topics[2]} if len(topics) > 2 and topics[2] else None
        logs = []
        for block in self._blocks[from_block:to_block + 1]:
            for index, tx in enumerate(block["txs"]):
                to_topic = address_to_topic(tx["to"])
                if tx["token"] not in tokens or (recipients is not None and to_topic not in recipients):
                    continue
                logs.append({
                    "address": tx["token"],
                    "topics": [TRANSFER_TOPIC, address_to_topic(tx["from"]), to_topic],
                    "data": "0x%064x" % tx["amount"],
                    "blockNumber": hex(block["number"]),
                    "blockHash": block["hash"],
                    "transactionHash": tx["tx"],
                    "logIndex": hex(index),
                    "removed": False,
                })
        return logs
