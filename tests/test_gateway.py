import unittest

from stablepay import ChainSettings, FakeChain, GatewayError, InvoiceStatus, NoCapacity, OrderConflict
from stablepay.tokens import get_token

from helpers import CHAIN_ID, MERCHANT, POOL, USDC, Env

S = InvoiceStatus
ONE = 1_000_000  # 1 USDC in base units


class PaymentFlowTest(unittest.TestCase):
    def test_exact_payment_waits_for_confirmations(self):
        env = Env(confirmations=3)
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        self.assertEqual(inv.status, S.PENDING)
        env.pay(inv, 10 * ONE)
        env.blocks(1)
        self.assertEqual(env.invoice(inv.id).status, S.CONFIRMING)
        env.blocks(1)
        self.assertEqual(env.invoice(inv.id).status, S.CONFIRMING)
        env.blocks(1)
        paid = env.invoice(inv.id)
        self.assertEqual(paid.status, S.PAID)
        self.assertEqual(paid.received_confirmed, 10 * ONE)
        self.assertIsNotNone(paid.closed_at)
        self.assertEqual(env.event_types(inv.id),
                         ["invoice.created", "transfer.detected", "invoice.confirming", "invoice.paid"])

    def test_partial_payments_add_up(self):
        env = Env()
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 4 * ONE)
        env.blocks(3)
        self.assertEqual(env.invoice(inv.id).status, S.PENDING)
        env.pay(inv, 6 * ONE)
        env.blocks(3)
        self.assertEqual(env.invoice(inv.id).status, S.PAID)

    def test_overpayment(self):
        env = Env()
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 15 * ONE)
        env.blocks(3)
        data = env.invoice(inv.id).to_dict()
        self.assertEqual(data["status"], "overpaid")
        self.assertEqual(data["excess"], "5.000000")

    def test_expiry_underpaid_and_late_payment(self):
        env = Env(ttl=600)
        empty = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        partial = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(partial, 3 * ONE)
        env.blocks(3)
        env.clock.advance(600)
        env.blocks(1)
        self.assertEqual(env.invoice(empty.id).status, S.EXPIRED)
        self.assertEqual(env.invoice(partial.id).status, S.UNDERPAID)
        env.pay(partial, 7 * ONE)  # still inside the address quarantine
        env.blocks(3)
        late = env.invoice(partial.id)
        self.assertEqual(late.status, S.PAID)
        self.assertTrue(late.late)

    def test_transfer_mined_before_the_invoice_does_not_count(self):
        # Found with a live run on Sepolia: the watcher rescans recent blocks, and
        # an older payment to a recycled address must not close a new invoice.
        env = Env(pool=POOL[:1], quarantine=0, confirmations=3)
        env.pay(POOL[0], 10 * ONE)  # someone pays the idle address...
        env.chain.mine(1)           # ...in a block the watcher has not scanned yet
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.blocks(3)
        self.assertEqual(env.invoice(inv.id).status, S.PENDING)
        self.assertEqual(len(env.store.unattributed_transfers(CHAIN_ID)), 1)
        env.pay(inv, 10 * ONE)
        env.blocks(3)
        self.assertEqual(env.invoice(inv.id).status, S.PAID)

    def test_wrong_token_or_unknown_address_is_unattributed(self):
        env = Env()
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        fake_usdc = "0x" + "ee" * 20  # a contract that merely calls itself USDC
        env.pay(inv, 10 * ONE, token=fake_usdc)
        env.blocks(3)
        self.assertEqual(env.invoice(inv.id).status, S.PENDING)  # not even fetched: not our token


class ReorgTest(unittest.TestCase):
    def test_dropped_transfer_is_taken_back(self):
        env = Env(confirmations=3)
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 10 * ONE)
        env.blocks(2)
        self.assertEqual(env.invoice(inv.id).status, S.CONFIRMING)
        env.chain.reorg(2, keep_transactions=False)
        env.watcher.poll()
        self.assertEqual(env.invoice(inv.id).status, S.PENDING)
        self.assertIn("transfer.removed", env.event_types(inv.id))
        env.blocks(5)
        self.assertEqual(env.invoice(inv.id).status, S.PENDING)

    def test_reincluded_transfer_moves_block_and_restarts_confirmations(self):
        env = Env(confirmations=3)
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 10 * ONE)
        env.blocks(2)
        before = env.store.transfers_for_invoice(inv.id)[0]
        env.chain.reorg(2, keep_transactions=True)  # re-included in a new block
        env.watcher.poll()
        after = env.store.transfers_for_invoice(inv.id)
        self.assertEqual(len(after), 1)
        self.assertNotEqual(after[0].block_hash, before.block_hash)
        self.assertEqual(env.invoice(inv.id).status, S.CONFIRMING)
        env.blocks(2)
        self.assertEqual(env.invoice(inv.id).status, S.PAID)

    def test_lagging_node_does_not_unconfirm_payments(self):
        env = Env(confirmations=3)
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 10 * ONE)
        env.blocks(3)
        self.assertEqual(env.invoice(inv.id).status, S.PAID)
        head = env.chain.block_number()
        env.chain.block_number = lambda: head - 2  # load-balanced RPC behind by 2 blocks
        env.watcher.poll()
        self.assertEqual(env.invoice(inv.id).status, S.PAID)


class ScanningTest(unittest.TestCase):
    def test_catch_up_in_chunks_and_split_on_provider_limits(self):
        chain = FakeChain(CHAIN_ID, max_block_range=10)
        env = Env(chain=chain, max_block_range=64)  # bigger than the provider allows: must split
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 10 * ONE)
        env.chain.mine(200)  # gateway was offline for 200 blocks
        env.watcher.poll()
        self.assertEqual(env.invoice(inv.id).status, S.PAID)
        self.assertGreater(chain.log_queries, 20)

    def test_logs_node_behind_the_head_node(self):
        chain = FakeChain(CHAIN_ID, logs_lag=4)  # seen on public load-balanced RPCs
        chain.mine(20)
        env = Env(chain=chain, confirmations=3)
        inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
        env.pay(inv, 10 * ONE)
        env.blocks(1)
        self.assertEqual(env.invoice(inv.id).status, S.PENDING)  # its block is not on the logs node yet
        env.blocks(7)
        self.assertEqual(env.invoice(inv.id).status, S.PAID)
        self.assertLessEqual(env.store.get_cursor(CHAIN_ID), chain.block_number() - 4)

    def test_address_batches(self):
        pool = ["0x" + f"{i:040x}" for i in range(1, 8)]
        env = Env(pool=pool)
        env.watcher.address_batch = 2
        invoices = [env.gateway.create_invoice("1", "USDC", CHAIN_ID) for _ in pool]
        for inv in invoices:
            env.pay(inv, ONE)
        env.blocks(3)
        self.assertTrue(all(env.invoice(i.id).status == S.PAID for i in invoices))


class AddressPoolTest(unittest.TestCase):
    def test_each_open_invoice_gets_its_own_address(self):
        env = Env()
        addresses = {env.gateway.create_invoice("1", "USDC", CHAIN_ID).pay_to for _ in POOL}
        self.assertEqual(addresses, set(POOL))
        with self.assertRaises(NoCapacity):
            env.gateway.create_invoice("1", "USDC", CHAIN_ID)

    def test_address_is_reused_only_after_quarantine(self):
        env = Env(pool=POOL[:1], quarantine=3600, ttl=600)
        first = env.gateway.create_invoice("1", "USDC", CHAIN_ID)
        env.pay(first, ONE)
        env.blocks(3)
        self.assertEqual(env.invoice(first.id).status, S.PAID)
        with self.assertRaises(NoCapacity):
            env.gateway.create_invoice("1", "USDC", CHAIN_ID)
        env.clock.advance(3601)
        second = env.gateway.create_invoice("2", "USDC", CHAIN_ID)
        self.assertEqual(second.pay_to, first.pay_to)
        env.pay(second, 2 * ONE)
        env.blocks(3)
        self.assertEqual(env.invoice(second.id).status, S.PAID)
        self.assertEqual(env.invoice(first.id).received_confirmed, ONE)  # untouched


class UniqueAmountTest(unittest.TestCase):
    def test_tagged_amounts_match_exactly(self):
        env = Env(mode="unique_amount")
        a = env.gateway.create_invoice("25", "USDC", CHAIN_ID)
        b = env.gateway.create_invoice("25", "USDC", CHAIN_ID)
        self.assertEqual(a.pay_to, MERCHANT)
        self.assertNotEqual(a.amount_due, b.amount_due)
        self.assertTrue(25 * ONE < a.amount_due <= 25 * ONE + 9999)
        env.pay(MERCHANT, b.amount_due)
        env.pay(MERCHANT, 25 * ONE)  # customer rounded the amount
        env.blocks(3)
        self.assertEqual(env.invoice(a.id).status, S.PENDING)
        self.assertEqual(env.invoice(b.id).status, S.PAID)
        unattributed = env.store.unattributed_transfers(CHAIN_ID)
        self.assertEqual([t.amount for t in unattributed], [25 * ONE])
        self.assertIn("transfer.unattributed", env.event_types())

    def test_runs_out_of_tags(self):
        env = Env(mode="unique_amount")
        env.settings.max_amount_tag = 2
        env.gateway.create_invoice("1", "USDC", CHAIN_ID)
        env.gateway.create_invoice("1", "USDC", CHAIN_ID)
        with self.assertRaises(NoCapacity):
            env.gateway.create_invoice("1", "USDC", CHAIN_ID)


class ValidationTest(unittest.TestCase):
    def test_order_id_is_idempotent(self):
        env = Env()
        a = env.gateway.create_invoice("10", "USDC", CHAIN_ID, order_id="o-1")
        self.assertEqual(env.gateway.create_invoice("10.00", "usdc", CHAIN_ID, order_id="o-1").id, a.id)
        with self.assertRaises(OrderConflict):
            env.gateway.create_invoice("11", "USDC", CHAIN_ID, order_id="o-1")

    def test_rejects_bad_input(self):
        env = Env()
        bad = [
            dict(amount="0", token="USDC", chain_id=CHAIN_ID),
            dict(amount="-1", token="USDC", chain_id=CHAIN_ID),
            dict(amount=10.5, token="USDC", chain_id=CHAIN_ID),
            dict(amount="1.0000001", token="USDC", chain_id=CHAIN_ID),
            dict(amount="1", token="DAI", chain_id=CHAIN_ID),
            dict(amount="1", token="USDC", chain_id=1),
            dict(amount="1", token="USDC", chain_id=CHAIN_ID, ttl=5),
            dict(amount="1", token="USDC", chain_id=CHAIN_ID, metadata=[1]),
        ]
        for kwargs in bad:
            with self.assertRaises(GatewayError, msg=kwargs):
                env.gateway.create_invoice(**kwargs)

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            ChainSettings(CHAIN_ID, mode="address_pool", address_pool=())
        with self.assertRaises(ValueError):
            ChainSettings(CHAIN_ID, mode="address_pool", address_pool=(POOL[0], POOL[0].upper().replace("0X", "0x")))
        with self.assertRaises(ValueError):
            ChainSettings(CHAIN_ID, mode="unique_amount")
        with self.assertRaises(ValueError):
            ChainSettings(CHAIN_ID, mode="magic", address_pool=POOL)
        self.assertEqual(ChainSettings(1, address_pool=POOL).confirmations, 12)
        self.assertEqual(ChainSettings(1, tokens=("USDT",), address_pool=POOL).token_addresses,
                         [get_token(1, "USDT").address])

    def test_state_and_events_survive_restart(self):
        import os
        import tempfile
        from stablepay import Store
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gw.db")
            env = Env()
            env.store = Store(path)
            env.gateway.store = env.watcher.store = env.store
            inv = env.gateway.create_invoice("10", "USDC", CHAIN_ID)
            env.pay(inv, 10 * ONE)
            env.blocks(3)
            reopened = Store(path)
            self.assertEqual(reopened.get_invoice(inv.id).status, S.PAID)
            self.assertEqual(reopened.get_cursor(CHAIN_ID), env.chain.block_number())
            self.assertIn("invoice.paid", [e["type"] for e in reopened.events(inv.id)])
            env.store._db.close()
            reopened._db.close()


if __name__ == "__main__":
    unittest.main()
