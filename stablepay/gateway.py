"""Invoice creation, matching incoming transfers to invoices, and status updates.

Two ways to know which invoice a transfer pays, because ERC-20 transfers carry
no memo field:

* address_pool:  every open invoice gets its own deposit address from a pool
                 you control. Any amount to that address belongs to the
                 invoice, so partial and over-payments are handled.
* unique_amount: one merchant address; each invoice asks for a slightly
                 different amount (100.000137 USDC). Simple to run, but the
                 customer must send the exact amount; anything else ends up
                 as an unattributed transfer for manual review.
"""
import secrets
import time
from dataclasses import dataclass, field

from .abi import normalize_address
from .models import Invoice, InvoiceStatus, OPEN_STATUSES, compute_status
from .tokens import get_chain, get_token, to_base_units

ADDRESS_POOL = "address_pool"
UNIQUE_AMOUNT = "unique_amount"


class GatewayError(Exception):
    status = 400


class OrderConflict(GatewayError):
    status = 409


class NoCapacity(GatewayError):
    status = 503


@dataclass
class ChainSettings:
    chain_id: int
    confirmations: int | None = None
    mode: str = ADDRESS_POOL
    tokens: tuple = ("USDC",)
    address_pool: tuple = ()
    merchant_address: str | None = None
    max_amount_tag: int = 9999  # unique_amount: tag up to 0.009999 for 6-decimal tokens

    def __post_init__(self):
        self.chain_id = int(self.chain_id)
        chain = get_chain(self.chain_id)
        if self.confirmations is None:
            self.confirmations = chain.default_confirmations
        if int(self.confirmations) < 1:
            raise ValueError("confirmations must be at least 1")
        self.confirmations = int(self.confirmations)
        self.tokens = tuple(str(t).upper() for t in self.tokens)
        if not self.tokens:
            raise ValueError("at least one token is required")
        for symbol in self.tokens:
            get_token(self.chain_id, symbol)
        if self.mode == ADDRESS_POOL:
            pool = tuple(normalize_address(a) for a in self.address_pool)
            if not pool:
                raise ValueError("address_pool mode needs at least one address")
            if len(set(pool)) != len(pool):
                raise ValueError("address_pool contains duplicates")
            self.address_pool = pool
        elif self.mode == UNIQUE_AMOUNT:
            if not self.merchant_address:
                raise ValueError("unique_amount mode needs merchant_address")
            self.merchant_address = normalize_address(self.merchant_address)
            if int(self.max_amount_tag) < 1:
                raise ValueError("max_amount_tag must be at least 1")
        else:
            raise ValueError(f"Unknown mode {self.mode!r}; use {ADDRESS_POOL!r} or {UNIQUE_AMOUNT!r}")

    @property
    def token_addresses(self) -> list:
        return [get_token(self.chain_id, s).address for s in self.tokens]


@dataclass
class GatewayConfig:
    chains: dict = field(default_factory=dict)
    invoice_ttl: float = 30 * 60
    # After an invoice closes, its address (or amount) stays reserved and
    # watched for this long, so late payments are still attributed to it.
    quarantine: float = 24 * 3600

    def __post_init__(self):
        if isinstance(self.chains, (list, tuple)):
            self.chains = {c.chain_id: c for c in self.chains}


class Gateway:
    def __init__(self, store, config: GatewayConfig, clock=time.time, heads=None):
        """heads: optional {chain_id: callable returning the current block number},
        used to pin each new invoice to the chain's head at creation time."""
        self.store = store
        self.config = config
        self.clock = clock
        self.heads = heads or {}

    def _start_block(self, chain_id: int) -> int:
        cursor = self.store.get_cursor(chain_id)
        start = cursor + 1 if cursor is not None else 0
        head_of = self.heads.get(chain_id)
        if head_of is not None:
            try:
                start = max(start, int(head_of()) + 1)
            except Exception:  # node unreachable: the scan cursor is still a safe lower bound
                pass
        return start

    def settings(self, chain_id) -> ChainSettings:
        try:
            return self.config.chains[int(chain_id)]
        except (KeyError, ValueError, TypeError):
            raise GatewayError(f"Chain {chain_id} is not enabled") from None

    # -- invoices ---------------------------------------------------------
    def create_invoice(self, amount, token, chain_id, order_id=None, ttl=None, metadata=None) -> Invoice:
        settings = self.settings(chain_id)
        token = str(token).upper()
        if token not in settings.tokens:
            raise GatewayError(f"{token} is not accepted on chain {settings.chain_id}")
        tk = get_token(settings.chain_id, token)
        try:
            requested = to_base_units(amount, tk.decimals)
        except (TypeError, ValueError) as exc:
            raise GatewayError(str(exc)) from None
        if requested <= 0:
            raise GatewayError("Amount must be positive")
        ttl = self.config.invoice_ttl if ttl is None else ttl
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 60 <= ttl <= 7 * 24 * 3600:
            raise GatewayError("ttl_seconds must be a number between 60 and 604800")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise GatewayError("metadata must be an object")
        if order_id is not None:
            order_id = str(order_id)
            if not 1 <= len(order_id) <= 200:
                raise GatewayError("order_id must be 1 to 200 characters")

        # Only money mined after this block can pay the invoice: an older transfer
        # to a recycled address (or a reused amount) belongs to someone else.
        start_block = self._start_block(settings.chain_id)
        now = self.clock()
        with self.store.transaction():
            if order_id is not None:
                existing = self.store.get_invoice_by_order(order_id)
                if existing is not None:
                    same = (existing.chain_id, existing.token, existing.amount_requested) == (
                        settings.chain_id, token, requested)
                    if same:
                        return existing  # idempotent retry from the merchant's backend
                    raise OrderConflict(f"order_id {order_id!r} already has a different invoice")

            closed_after = now - self.config.quarantine
            if settings.mode == ADDRESS_POOL:
                pay_to = self._free_address(settings, closed_after)
                amount_due = requested
            else:
                pay_to = settings.merchant_address
                amount_due = requested + self._free_tag(settings, tk.address, requested, closed_after)

            invoice = Invoice(
                id="inv_" + secrets.token_hex(10), order_id=order_id, chain_id=settings.chain_id,
                token=token, token_address=tk.address, decimals=tk.decimals, pay_to=pay_to,
                amount_requested=requested, amount_due=amount_due, mode=settings.mode,
                created_at=now, expires_at=now + ttl, metadata=metadata,
                start_block=start_block,
            )
            self.store.insert_invoice(invoice)
            self.store.add_event("invoice.created", invoice.id, invoice.to_dict(), now)
        return invoice

    def get_invoice(self, invoice_id: str):
        return self.store.get_invoice(invoice_id)

    def _free_address(self, settings: ChainSettings, closed_after: float) -> str:
        busy = self.store.busy_addresses(settings.chain_id, closed_after)
        for address in settings.address_pool:
            if address not in busy:
                return address
        raise NoCapacity("All deposit addresses are in use; add more addresses to the pool")

    def _free_tag(self, settings, token_address, requested, closed_after) -> int:
        busy = self.store.busy_amounts(settings.chain_id, token_address, settings.merchant_address,
                                       closed_after)
        free = [tag for tag in range(1, settings.max_amount_tag + 1) if requested + tag not in busy]
        if not free:
            raise NoCapacity("No free amount tag for this amount; try again later")
        return secrets.choice(free)

    # -- matching and status ----------------------------------------------
    def match(self, transfer):
        """Return the id of the invoice a transfer pays, or None."""
        settings = self.config.chains.get(transfer.chain_id)
        if settings is None:
            return None
        amount = transfer.amount if settings.mode == UNIQUE_AMOUNT else None
        invoice = self.store.latest_invoice_for(
            transfer.chain_id, transfer.to_address, transfer.token_address, transfer.seen_at,
            transfer.block_number, amount)
        return invoice.id if invoice else None

    def refresh(self, invoice_id: str, head: int, now: float):
        """Recompute an invoice from its transfers; emit an event if the status moved."""
        invoice = self.store.get_invoice(invoice_id)
        if invoice is None:
            return None
        required = self.settings(invoice.chain_id).confirmations
        confirmed = pending = 0
        late = False
        for t in self.store.transfers_for_invoice(invoice_id):
            if head - t.block_number + 1 >= required:
                confirmed += t.amount
            else:
                pending += t.amount
            late = late or t.seen_at > invoice.expires_at
        status = compute_status(invoice.amount_due, confirmed, pending, now >= invoice.expires_at)

        before = (invoice.status, invoice.received_confirmed, invoice.received_pending, invoice.late)
        if before == (status, confirmed, pending, late):
            return invoice
        old_status = invoice.status
        invoice.status, invoice.received_confirmed, invoice.received_pending, invoice.late = (
            status, confirmed, pending, late)
        if status in OPEN_STATUSES:
            invoice.closed_at = None
        elif invoice.closed_at is None:
            invoice.closed_at = now
        with self.store.transaction():
            self.store.update_invoice(invoice)
            if status != old_status:
                self.store.add_event(f"invoice.{status.value}", invoice.id, invoice.to_dict(), now)
        return invoice


__all__ = [
    "ADDRESS_POOL", "UNIQUE_AMOUNT", "ChainSettings", "Gateway", "GatewayConfig", "GatewayError",
    "InvoiceStatus", "NoCapacity", "OrderConflict",
]
