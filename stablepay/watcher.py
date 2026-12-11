"""Watches one chain for stablecoin transfers to the gateway's addresses.

Every poll rescans the last `reorg_depth` blocks (at least as many as the
required confirmations). So a transfer that disappeared in a chain
reorganisation is noticed and taken back, and one that was re-included in a
different block is updated, before it can ever count as confirmed.
"""
import logging
import time

from .abi import TRANSFER_TOPIC, address_to_topic, hex_to_int, topic_to_address
from .models import Transfer
from .rpc import RpcError
from .tokens import from_base_units, token_by_address

log = logging.getLogger(__name__)

# Errors that mean "ask for less": providers cap block ranges and result sizes.
_SPLITTABLE = ("range", "limit", "too many", "exceed", "results", "response size")
# Errors that mean "that block is not here yet": behind a load balancer, the node
# answering eth_getLogs can be a few blocks behind the one that gave us the head.
_AHEAD = ("beyond current head", "after last accepted block", "header not found",
          "unknown block", "block not found")


class _AheadOfNode(RpcError):
    pass


def parse_transfer_log(entry: dict, chain_id: int, seen_at: float):
    """Turn an eth_getLogs entry into a Transfer, or None if it is not an ERC-20 Transfer."""
    topics = entry.get("topics") or []
    if entry.get("removed") or len(topics) != 3 or topics[0].lower() != TRANSFER_TOPIC:
        return None  # ERC-721 Transfer has 4 topics; removed logs are reorged out
    data = entry.get("data") or "0x"
    if len(data) != 66:
        return None
    return Transfer(
        chain_id=chain_id,
        tx_hash=entry["transactionHash"].lower(),
        log_index=hex_to_int(entry["logIndex"]),
        block_number=hex_to_int(entry["blockNumber"]),
        block_hash=entry["blockHash"].lower(),
        token_address=entry["address"].lower(),
        from_address=topic_to_address(topics[1]),
        to_address=topic_to_address(topics[2]),
        amount=hex_to_int(data),
        seen_at=seen_at,
    )


def transfer_data(t: Transfer) -> dict:
    token = token_by_address(t.chain_id, t.token_address)
    return {
        "chain_id": t.chain_id,
        "tx_hash": t.tx_hash,
        "log_index": t.log_index,
        "block_number": t.block_number,
        "token": token.symbol if token else None,
        "token_address": t.token_address,
        "from": t.from_address,
        "to": t.to_address,
        "amount": from_base_units(t.amount, token.decimals) if token else None,
        "amount_base_units": str(t.amount),
        "invoice_id": t.invoice_id,
    }


class ChainWatcher:
    def __init__(self, rpc, store, gateway, settings, reorg_depth=None, start_block=None,
                 max_block_range=500, address_batch=100, clock=time.time):
        self.rpc = rpc
        self.store = store
        self.gateway = gateway
        self.chain_id = settings.chain_id
        self.token_addresses = settings.token_addresses
        self.reorg_depth = max(int(reorg_depth or 0), settings.confirmations)
        self.start_block = start_block
        self.max_block_range = max(1, int(max_block_range))
        self.address_batch = max(1, int(address_batch))
        self.clock = clock

    def poll(self) -> dict:
        """Scan new blocks once, reconcile reorgs and refresh affected invoices."""
        now = self.clock()
        head = self.rpc.block_number()
        cursor = self.store.get_cursor(self.chain_id)
        if cursor is None:
            if self.start_block is not None:
                from_block = int(self.start_block)
            else:
                from_block = max(0, head - self.reorg_depth + 1)
        else:
            from_block = max(0, cursor + 1 - self.reorg_depth)
        watched = sorted(self.store.busy_addresses(self.chain_id, now - self.gateway.config.quarantine))
        found = {}
        for attempt in range(10):
            if head < from_block:
                break  # the logs node has nothing new for us yet; try next poll
            try:
                found = self._scan(from_block, head, watched, now)
                break
            except _AheadOfNode:
                if attempt == 9:
                    raise
                head -= 1  # step back until the logs node has the blocks
        # A lagging RPC node must not make confirmed payments look unconfirmed.
        effective_head = max(head, cursor or 0)

        watched_set = set(watched)
        touched = set()
        stats = {"head": head, "from_block": from_block, "new": 0, "moved": 0, "removed": 0}
        with self.store.transaction():
            if from_block <= head:
                for old in self.store.transfers_in_range(self.chain_id, from_block, head):
                    if old.key not in found and old.to_address in watched_set:
                        self.store.mark_transfer_removed(old.key)
                        self.store.add_event("transfer.removed", old.invoice_id, transfer_data(old), now)
                        stats["removed"] += 1
                        if old.invoice_id:
                            touched.add(old.invoice_id)

            for t in found.values():
                existing = self.store.get_transfer(t.key)
                if existing is None:
                    t.invoice_id = self.gateway.match(t)
                    self.store.insert_transfer(t)
                    kind = "transfer.detected" if t.invoice_id else "transfer.unattributed"
                    self.store.add_event(kind, t.invoice_id, transfer_data(t), now)
                    stats["new"] += 1
                elif existing.removed or (existing.block_hash, existing.block_number) != (
                        t.block_hash, t.block_number):
                    self.store.update_transfer_block(t.key, t.block_number, t.block_hash)
                    t.invoice_id = existing.invoice_id
                    stats["moved"] += 1
                else:
                    continue
                if t.invoice_id:
                    touched.add(t.invoice_id)

            if head >= from_block and (cursor is None or head > cursor):
                self.store.set_cursor(self.chain_id, head)
            touched.update(inv.id for inv in self.store.open_invoices(self.chain_id))
            for invoice_id in sorted(touched):
                self.gateway.refresh(invoice_id, effective_head, now)
        stats["refreshed"] = len(touched)
        return stats

    def _scan(self, from_block: int, head: int, watched: list, now: float) -> dict:
        found = {}
        if not watched or from_block > head:
            return found
        for start in range(from_block, head + 1, self.max_block_range):
            end = min(head, start + self.max_block_range - 1)
            for i in range(0, len(watched), self.address_batch):
                for entry in self._get_logs(start, end, watched[i:i + self.address_batch]):
                    transfer = parse_transfer_log(entry, self.chain_id, now)
                    if transfer is not None:
                        found[transfer.key] = transfer
        return found

    def _get_logs(self, start: int, end: int, addresses: list) -> list:
        topics = [TRANSFER_TOPIC, None, [address_to_topic(a) for a in addresses]]
        try:
            return self.rpc.get_logs(start, end, self.token_addresses, topics)
        except RpcError as exc:
            message = str(exc).lower()
            if any(word in message for word in _AHEAD):
                raise _AheadOfNode(str(exc)) from exc
            if end > start and any(word in message for word in _SPLITTABLE):
                mid = (start + end) // 2
                log.debug("splitting log query %s-%s: %s", start, end, exc)
                return self._get_logs(start, mid, addresses) + self._get_logs(mid + 1, end, addresses)
            raise
