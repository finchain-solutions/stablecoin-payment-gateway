import unittest

from stablepay import InvoiceStatus, compute_status, sign, verify
from stablepay.abi import (
    TRANSFER_TOPIC, address_to_topic, decode_abi_string, normalize_address, payment_uri, topic_to_address,
)
from stablepay.tokens import from_base_units, get_token, to_base_units
from stablepay.watcher import parse_transfer_log

S = InvoiceStatus


class AmountTest(unittest.TestCase):
    def test_base_units(self):
        self.assertEqual(to_base_units("12.5", 6), 12_500_000)
        self.assertEqual(to_base_units("0.000001", 6), 1)
        self.assertEqual(to_base_units(7, 6), 7_000_000)
        self.assertEqual(from_base_units(12_500_000, 6), "12.500000")

    def test_rejects_bad_amounts(self):
        for bad in ("1.0000001", "abc", "NaN", "Infinity", ""):
            with self.assertRaises(ValueError, msg=bad):
                to_base_units(bad, 6)
        with self.assertRaises(TypeError):
            to_base_units(1.5, 6)
        with self.assertRaises(TypeError):
            to_base_units(True, 6)


class AbiTest(unittest.TestCase):
    def test_addresses_and_topics(self):
        addr = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
        self.assertEqual(normalize_address(addr), addr.lower())
        topic = address_to_topic(addr)
        self.assertEqual(len(topic), 66)
        self.assertEqual(topic_to_address(topic), addr.lower())
        for bad in ("0x123", "a0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", None, "0x" + "g" * 40):
            with self.assertRaises(ValueError):
                normalize_address(bad)

    def test_decode_string(self):
        abi = "0x" + "20".rjust(64, "0") + "4".rjust(64, "0") + "55534443".ljust(64, "0")
        self.assertEqual(decode_abi_string(abi), "USDC")
        self.assertEqual(decode_abi_string("0x" + "4d4b52".ljust(64, "0")), "MKR")

    def test_payment_uri(self):
        self.assertEqual(payment_uri("0xt", 8453, "0xr", 1_000_000),
                         "ethereum:0xt@8453/transfer?address=0xr&uint256=1000000")

    def test_parse_log(self):
        usdc = get_token(84532, "USDC")
        entry = {
            "address": usdc.address.upper().replace("0X", "0x"),
            "topics": [TRANSFER_TOPIC, address_to_topic("0x" + "11" * 20), address_to_topic("0x" + "22" * 20)],
            "data": "0x%064x" % 5_000_000, "blockNumber": "0x10", "blockHash": "0xAB",
            "transactionHash": "0xCD", "logIndex": "0x2",
        }
        t = parse_transfer_log(entry, 84532, 1.0)
        self.assertEqual((t.amount, t.block_number, t.log_index), (5_000_000, 16, 2))
        self.assertEqual((t.to_address, t.tx_hash, t.token_address), ("0x" + "22" * 20, "0xcd", usdc.address))
        self.assertIsNone(parse_transfer_log({**entry, "removed": True}, 84532, 1.0))
        self.assertIsNone(parse_transfer_log({**entry, "topics": entry["topics"] + ["0x" + "0" * 64]}, 84532, 1.0))


class StatusTest(unittest.TestCase):
    def test_rules(self):
        cases = [
            ((100, 0, 0, False), S.PENDING),
            ((100, 0, 60, False), S.PENDING),
            ((100, 40, 60, False), S.CONFIRMING),
            ((100, 100, 0, False), S.PAID),
            ((100, 100, 50, False), S.PAID),
            ((100, 150, 0, False), S.OVERPAID),
            ((100, 0, 0, True), S.EXPIRED),
            ((100, 30, 0, True), S.UNDERPAID),
            ((100, 0, 100, True), S.CONFIRMING),
            ((100, 100, 0, True), S.PAID),
        ]
        for args, expected in cases:
            self.assertEqual(compute_status(*args), expected, args)


class SignatureTest(unittest.TestCase):
    SECRET = "a-very-secret-key-123"

    def test_round_trip(self):
        body = b'{"id":"evt_1"}'
        header = sign(self.SECRET, body, 1000)
        self.assertTrue(verify(self.SECRET, body, header, now=1010))

    def test_rejects_tampering_old_and_garbage(self):
        body = b'{"id":"evt_1"}'
        header = sign(self.SECRET, body, 1000)
        self.assertFalse(verify(self.SECRET, b'{"id":"evt_2"}', header, now=1000))
        self.assertFalse(verify("another-secret-key-456", body, header, now=1000))
        self.assertFalse(verify(self.SECRET, body, header, now=2000))
        for bad in ("", "t=1000", "v1=abc", "garbage", None):
            self.assertFalse(verify(self.SECRET, body, bad, now=1000))


if __name__ == "__main__":
    unittest.main()
