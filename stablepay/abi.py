"""The small part of the EVM ABI a stablecoin gateway needs."""
import re

# keccak256("Transfer(address,address,uint256)")
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SYMBOL_SELECTOR = "0x95d89b41"    # symbol()
DECIMALS_SELECTOR = "0x313ce567"  # decimals()

_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


def normalize_address(value) -> str:
    """Validate an EVM address and return it in lowercase."""
    if not isinstance(value, str) or not _ADDRESS.match(value.strip()):
        raise ValueError(f"Not an EVM address: {value!r}")
    return value.strip().lower()


def address_to_topic(address: str) -> str:
    """Left-pad an address to a 32-byte log topic."""
    return "0x" + "0" * 24 + normalize_address(address)[2:]


def topic_to_address(topic: str) -> str:
    if not isinstance(topic, str) or len(topic) != 66:
        raise ValueError(f"Not an address topic: {topic!r}")
    return "0x" + topic[-40:].lower()


def hex_to_int(value: str) -> int:
    return int(value, 16)


def decode_abi_string(data: str) -> str:
    """Decode the return value of symbol()/name(): ABI string or legacy bytes32."""
    raw = bytes.fromhex(data[2:] if data.startswith("0x") else data)
    if len(raw) == 32:
        return raw.rstrip(b"\0").decode("utf-8", "replace")
    if len(raw) < 64:
        raise ValueError("Return data too short for a string")
    offset = int.from_bytes(raw[0:32], "big")
    length = int.from_bytes(raw[offset:offset + 32], "big")
    return raw[offset + 32:offset + 32 + length].decode("utf-8", "replace")


def payment_uri(token_address: str, chain_id: int, to: str, amount_base_units: int) -> str:
    """EIP-681 link that wallets open as a prefilled token transfer."""
    return f"ethereum:{token_address}@{chain_id}/transfer?address={to}&uint256={amount_base_units}"
