from stablepay import ChainSettings, ChainWatcher, FakeChain, Gateway, GatewayConfig, Store, get_token

CHAIN_ID = 84532
CUSTOMER = "0x" + "c0" * 20
MERCHANT = "0x" + "be" * 20
POOL = ["0x" + f"{i:040x}" for i in range(0xA1, 0xA4)]
USDC = get_token(CHAIN_ID, "USDC")


class Clock:
    def __init__(self, now: float = 1_765_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += seconds


class Env:
    """A gateway wired to a fake chain, with helpers to move time and blocks."""

    def __init__(self, mode="address_pool", confirmations=3, quarantine=3600, ttl=900, pool=None,
                 max_block_range=500, chain=None):
        self.clock = Clock()
        self.chain = chain or FakeChain(CHAIN_ID)
        self.settings = ChainSettings(CHAIN_ID, confirmations=confirmations, mode=mode,
                                      address_pool=pool or POOL, merchant_address=MERCHANT)
        self.store = Store()
        self.gateway = Gateway(self.store, GatewayConfig([self.settings], invoice_ttl=ttl,
                                                         quarantine=quarantine), clock=self.clock,
                               heads={CHAIN_ID: self.chain.block_number})
        self.watcher = ChainWatcher(self.chain, self.store, self.gateway, self.settings,
                                    max_block_range=max_block_range, clock=self.clock)
        self.watcher.poll()

    def pay(self, invoice_or_address, amount: int, token=None):
        to = invoice_or_address if isinstance(invoice_or_address, str) else invoice_or_address.pay_to
        return self.chain.transfer(token or USDC.address, CUSTOMER, to, amount)

    def blocks(self, n=1, seconds_per_block=2):
        self.chain.mine(n)
        self.clock.advance(n * seconds_per_block)
        return self.watcher.poll()

    def invoice(self, invoice_id):
        return self.gateway.get_invoice(invoice_id)

    def event_types(self, invoice_id=None):
        return [e["type"] for e in self.store.events(invoice_id)]
