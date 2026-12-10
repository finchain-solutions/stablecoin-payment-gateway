"""Supported chains and stablecoin contracts.

Addresses come from the issuers' published lists (Circle for USDC, Tether for
USDT). Verify them on-chain before going live:

    python -m stablepay check-tokens --chain-id 1 --rpc-url https://...

Never accept a token because its symbol says "USDC": anyone can deploy a
contract called USDC. The gateway only counts transfers from the exact
contract addresses below (or ones you register yourself).
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .abi import normalize_address


@dataclass(frozen=True)
class Chain:
    chain_id: int
    name: str
    default_confirmations: int
    testnet: bool = False


@dataclass(frozen=True)
class Token:
    symbol: str
    chain_id: int
    address: str
    decimals: int


# Default confirmations are conservative starting points. Tune them to your
# risk: a 20 USDC coffee and a 200,000 USDC invoice deserve different waits.
CHAINS = {c.chain_id: c for c in (
    Chain(1, "Ethereum", 12),
    Chain(8453, "Base", 20),
    Chain(42161, "Arbitrum One", 20),
    Chain(137, "Polygon PoS", 64),
    Chain(11155111, "Sepolia", 3, testnet=True),
    Chain(84532, "Base Sepolia", 3, testnet=True),
)}

_TOKENS: dict = {}


def register_token(token: Token) -> Token:
    """Add or replace a token, for example a testnet deployment of your own."""
    token = Token(token.symbol.upper(), int(token.chain_id), normalize_address(token.address), int(token.decimals))
    if not 0 <= token.decimals <= 36:
        raise ValueError("decimals must be between 0 and 36")
    _TOKENS[(token.chain_id, token.symbol)] = token
    return token


# Verified on-chain (symbol and decimals) in December 2026. USDT on Arbitrum
# and Polygon now reports itself as USDT0: same address, upgraded contract.
for _token in (
    Token("USDC", 1, "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6),
    Token("USDT", 1, "0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
    Token("USDC", 8453, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6),
    Token("USDC", 42161, "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", 6),
    Token("USDT", 42161, "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", 6),
    Token("USDC", 137, "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", 6),
    Token("USDT", 137, "0xc2132D05D31c914a87C6611C10748AEb04B58e8F", 6),
    Token("USDC", 11155111, "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", 6),
    Token("USDC", 84532, "0x036CbD53842c5426634e7929541eC2318f3dCF7e", 6),
):
    register_token(_token)


def get_chain(chain_id: int) -> Chain:
    try:
        return CHAINS[int(chain_id)]
    except KeyError:
        raise ValueError(f"Unknown chain id {chain_id}") from None


def get_token(chain_id: int, symbol: str) -> Token:
    try:
        return _TOKENS[(int(chain_id), str(symbol).upper())]
    except KeyError:
        raise ValueError(f"{symbol} is not configured on chain {chain_id}") from None


def token_by_address(chain_id: int, address: str):
    address = address.lower()
    for token in _TOKENS.values():
        if token.chain_id == chain_id and token.address == address:
            return token
    return None


def tokens_on_chain(chain_id: int) -> list:
    return [t for t in _TOKENS.values() if t.chain_id == int(chain_id)]


def to_base_units(amount, decimals: int) -> int:
    """'12.5' with 6 decimals -> 12500000. Floats and extra precision are rejected."""
    if isinstance(amount, float):
        raise TypeError("Pass amounts as strings or Decimal, never float")
    if isinstance(amount, bool):
        raise TypeError("Invalid amount")
    try:
        value = Decimal(str(amount).strip())
    except InvalidOperation:
        raise ValueError(f"Invalid amount: {amount!r}") from None
    if not value.is_finite():
        raise ValueError(f"Invalid amount: {amount!r}")
    scaled = value.scaleb(decimals)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{amount} has more than {decimals} decimals")
    return int(scaled)


def from_base_units(units: int, decimals: int) -> str:
    """12500000 with 6 decimals -> '12.500000'."""
    value = Decimal(int(units)).scaleb(-decimals)
    return f"{value:.{decimals}f}"
