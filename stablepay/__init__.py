"""stablepay: a self-hosted USDC/USDT payment gateway for EVM chains.

Invoices, deposit-address or unique-amount matching, confirmation tracking,
reorg handling, late/partial/over-payments and signed webhooks, using only
the Python standard library.
"""
from .fakechain import FakeChain
from .gateway import (
    ADDRESS_POOL, UNIQUE_AMOUNT, ChainSettings, Gateway, GatewayConfig, GatewayError, NoCapacity,
    OrderConflict,
)
from .models import Invoice, InvoiceStatus, Transfer, compute_status
from .rpc import JsonRpcClient, RpcError
from .store import Store
from .tokens import CHAINS, Token, get_token, register_token
from .watcher import ChainWatcher
from .webhooks import WebhookDispatcher, sign, verify

__version__ = "0.1.0"

__all__ = [
    "ADDRESS_POOL", "UNIQUE_AMOUNT", "CHAINS", "ChainSettings", "ChainWatcher", "FakeChain", "Gateway",
    "GatewayConfig", "GatewayError", "Invoice", "InvoiceStatus", "JsonRpcClient", "NoCapacity",
    "OrderConflict", "RpcError", "Store", "Token", "Transfer", "WebhookDispatcher", "compute_status",
    "get_token", "register_token", "sign", "verify",
]
