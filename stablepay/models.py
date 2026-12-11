"""Invoices, on-chain transfers and the rule that turns one into a status."""
from dataclasses import dataclass, field
from enum import Enum

from .abi import payment_uri
from .tokens import from_base_units


class InvoiceStatus(str, Enum):
    PENDING = "pending"        # waiting for money
    CONFIRMING = "confirming"  # enough money seen, waiting for confirmations
    PAID = "paid"              # exact amount confirmed
    OVERPAID = "overpaid"      # more than due confirmed: refund the excess
    UNDERPAID = "underpaid"    # expired with only part of the amount
    EXPIRED = "expired"        # expired with nothing received


OPEN_STATUSES = frozenset({InvoiceStatus.PENDING, InvoiceStatus.CONFIRMING})


def compute_status(amount_due: int, confirmed: int, pending: int, expired: bool) -> InvoiceStatus:
    """The whole payment decision in one place.

    confirmed: sum of transfers with enough confirmations.
    pending:   sum of transfers that are on-chain but not confirmed yet.
    Money that arrives after expiry still counts (the invoice is flagged late),
    because the customer did pay and the merchant has to deal with it.
    """
    if confirmed > amount_due:
        return InvoiceStatus.OVERPAID
    if confirmed == amount_due:
        return InvoiceStatus.PAID
    if confirmed + pending >= amount_due:
        return InvoiceStatus.CONFIRMING
    if expired:
        return InvoiceStatus.UNDERPAID if confirmed + pending > 0 else InvoiceStatus.EXPIRED
    return InvoiceStatus.PENDING


@dataclass
class Invoice:
    id: str
    chain_id: int
    token: str
    token_address: str
    decimals: int
    pay_to: str
    amount_requested: int  # base units the merchant asked for
    amount_due: int        # base units the customer must send (may include a tag)
    mode: str
    created_at: float
    expires_at: float
    start_block: int = 0   # transfers mined before this block never count for the invoice
    order_id: str | None = None
    status: InvoiceStatus = InvoiceStatus.PENDING
    received_confirmed: int = 0
    received_pending: int = 0
    late: bool = False
    closed_at: float | None = None
    metadata: dict = field(default_factory=dict)

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    def to_dict(self) -> dict:
        def fmt(units):
            return from_base_units(units, self.decimals)

        return {
            "id": self.id,
            "order_id": self.order_id,
            "status": self.status.value,
            "chain_id": self.chain_id,
            "token": self.token,
            "token_address": self.token_address,
            "pay_to": self.pay_to,
            "amount_requested": fmt(self.amount_requested),
            "amount_due": fmt(self.amount_due),
            "amount_due_base_units": str(self.amount_due),
            "received_confirmed": fmt(self.received_confirmed),
            "received_pending": fmt(self.received_pending),
            "excess": fmt(max(0, self.received_confirmed - self.amount_due)),
            "late": self.late,
            "mode": self.mode,
            "start_block": self.start_block,
            "created_at": int(self.created_at),
            "expires_at": int(self.expires_at),
            "closed_at": int(self.closed_at) if self.closed_at is not None else None,
            "payment_uri": payment_uri(self.token_address, self.chain_id, self.pay_to, self.amount_due),
            "metadata": self.metadata,
        }


@dataclass
class Transfer:
    chain_id: int
    tx_hash: str
    log_index: int
    block_number: int
    block_hash: str
    token_address: str
    from_address: str
    to_address: str
    amount: int
    seen_at: float
    invoice_id: str | None = None
    removed: bool = False

    @property
    def key(self) -> tuple:
        return (self.chain_id, self.tx_hash, self.log_index)
