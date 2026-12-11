"""A full walk-through on a simulated chain: no network, no keys, no money.

    python -m stablepay demo
"""
from .fakechain import FakeChain
from .gateway import ADDRESS_POOL, UNIQUE_AMOUNT, ChainSettings, Gateway, GatewayConfig
from .store import Store
from .tokens import get_token, to_base_units
from .watcher import ChainWatcher
from .webhooks import WebhookDispatcher, verify

CHAIN_ID = 84532  # Base Sepolia
CUSTOMER = "0x" + "c0" * 20
POOL = ["0x" + f"{i:040x}" for i in range(0xA1, 0xA5)]
MERCHANT = "0x" + "be" * 20
SECRET = "demo-webhook-secret-123"


class Clock:
    def __init__(self):
        self.now = 1_765_000_000.0

    def __call__(self):
        return self.now


def run() -> None:
    clock = Clock()
    chain = FakeChain(CHAIN_ID)
    usdc = get_token(CHAIN_ID, "USDC")
    received = []

    def receiver(url, body, headers):
        assert verify(SECRET, body, headers["Stablepay-Signature"], now=clock())
        received.append(body)
        return 200

    def setup(mode):
        settings = ChainSettings(CHAIN_ID, confirmations=3, mode=mode, address_pool=POOL,
                                 merchant_address=MERCHANT)
        store = Store()
        gateway = Gateway(store, GatewayConfig([settings], invoice_ttl=900), clock=clock,
                          heads={CHAIN_ID: chain.block_number})
        watcher = ChainWatcher(chain, store, gateway, settings, clock=clock)
        return store, gateway, watcher

    store, gateway, watcher = setup(ADDRESS_POOL)
    dispatcher = WebhookDispatcher(store, "https://merchant.example/webhooks", SECRET, post=receiver,
                                   clock=clock)
    watcher.poll()

    def step(title):
        print(f"\n== {title}")

    def tick(blocks=1, seconds=12):
        chain.mine(blocks)
        clock.now += seconds * blocks
        watcher.poll()
        dispatcher.deliver_due()

    def show(invoice_id):
        inv = gateway.get_invoice(invoice_id)
        d = inv.to_dict()
        print(f"   {inv.id[:12]}  {d['status']:<10} due {d['amount_due']} | confirmed {d['received_confirmed']}"
              f" | confirming {d['received_pending']}{' | LATE' if inv.late else ''}"
              f"{' | excess ' + d['excess'] if inv.received_confirmed > inv.amount_due else ''}")

    step("1. Exact payment: pending -> confirming -> paid after 3 confirmations")
    a = gateway.create_invoice("49.90", "USDC", CHAIN_ID, order_id="order-1")
    print(f"   pay {a.to_dict()['amount_due']} USDC to {a.pay_to}")
    print(f"   wallet link: {a.to_dict()['payment_uri']}")
    chain.transfer(usdc.address, CUSTOMER, a.pay_to, to_base_units("49.90", 6))
    for _ in range(3):
        tick()
        show(a.id)

    step("2. Same order_id again returns the same invoice (safe retries)")
    print(f"   same invoice: {gateway.create_invoice('49.90', 'USDC', CHAIN_ID, order_id='order-1').id == a.id}")

    step("3. Reorg: an unconfirmed payment disappears, then is re-included")
    b = gateway.create_invoice("120.00", "USDC", CHAIN_ID)
    chain.transfer(usdc.address, CUSTOMER, b.pay_to, to_base_units("120", 6))
    tick()
    show(b.id)
    chain.reorg(1, keep_transactions=False)
    watcher.poll()
    print("   reorg dropped the block:")
    show(b.id)
    chain.transfer(usdc.address, CUSTOMER, b.pay_to, to_base_units("120", 6))
    tick(3)
    show(b.id)

    step("4. Partial payment, then the invoice expires")
    c = gateway.create_invoice("75.00", "USDC", CHAIN_ID)
    chain.transfer(usdc.address, CUSTOMER, c.pay_to, to_base_units("50", 6))
    tick(3)
    show(c.id)
    clock.now += 900
    tick()
    show(c.id)

    step("5. ...the customer sends the rest late: credited and flagged")
    chain.transfer(usdc.address, CUSTOMER, c.pay_to, to_base_units("25", 6))
    tick(3)
    show(c.id)

    step("6. Overpayment: paid, with the excess to refund")
    d = gateway.create_invoice("10.00", "USDC", CHAIN_ID)
    chain.transfer(usdc.address, CUSTOMER, d.pay_to, to_base_units("10", 6))
    chain.transfer(usdc.address, CUSTOMER, d.pay_to, to_base_units("10", 6))
    tick(3)
    show(d.id)

    step("7. unique_amount mode: one merchant address, amounts tagged per invoice")
    store2, gateway2, watcher2 = setup(UNIQUE_AMOUNT)
    watcher2.poll()
    e = gateway2.create_invoice("25.00", "USDC", CHAIN_ID)
    print(f"   customer must send exactly {e.to_dict()['amount_due']} USDC to {e.pay_to}")
    chain.transfer(usdc.address, CUSTOMER, MERCHANT, to_base_units("25.00", 6))  # rounded: no match
    chain.transfer(usdc.address, CUSTOMER, MERCHANT, e.amount_due)
    chain.mine(3)
    watcher2.poll()
    inv = gateway2.get_invoice(e.id)
    print(f"   invoice {inv.status.value}; unattributed transfers for review: "
          f"{len(store2.unattributed_transfers(CHAIN_ID))}")

    step("8. Webhooks (signed, verified by the receiver)")
    types = [e["payload"]["type"] for e in store.events()]
    print(f"   {len(received)} delivered, e.g. {', '.join(sorted(set(types)))}")


if __name__ == "__main__":
    run()
