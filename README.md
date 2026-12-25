# Stablecoin Payment Gateway

[![tests](https://github.com/finchain-solutions/stablecoin-payment-gateway/actions/workflows/tests.yml/badge.svg)](https://github.com/finchain-solutions/stablecoin-payment-gateway/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.10%E2%80%933.13-blue)
![license](https://img.shields.io/badge/license-MIT-green)

Accept **USDC and USDT** on Ethereum, Base, Arbitrum and Polygon from your own
server, straight to wallets you control. No custodian, no per-transaction fee,
no third-party Python packages.

`stablepay` creates invoices, watches the chain, waits for confirmations,
survives chain reorganisations, credits partial, late and over-payments
correctly, and tells your backend through signed webhooks.

Built and maintained by [FinChain Solutions](https://finchain-solutions.com),
a senior team for payments, fintech and blockchain engineering.

```text
 your shop ──POST /v1/invoices──► stablepay ──eth_getLogs──► any EVM RPC node
     ▲                               │  SQLite: invoices, transfers, outbox
     └──── signed webhooks ◄─────────┘
 customer ──► /pay/{id} checkout ──► wallet sends USDC to the invoice address
```

## Why this exists

Reading a `Transfer` event is easy. Getting paid correctly is not. These are
the cases that break home-grown crypto checkouts, and what this project does
about each one:

| Real-world problem | What stablepay does |
|---|---|
| ERC-20 transfers carry no memo, so which order is this payment for? | Unique deposit address per invoice (`address_pool`) or a unique amount per invoice (`unique_amount`) |
| A block with the payment is reorganised away | Rescans the last N blocks each poll; the transfer is taken back and the invoice returns to `pending` |
| The same transaction is re-included in another block | Detected by tx hash and log index; confirmations restart from the new block |
| Customer pays in two parts, or pays too much | Amounts add up; `overpaid` invoices report the `excess` to refund |
| Customer pays after the invoice expired | Still credited and flagged `late`; the address stays reserved during a quarantine period |
| An old or unrelated transfer lands on a recycled address | Each invoice records the block it was created at; earlier transfers never count |
| Someone sends a fake token called "USDC" | Only exact, verified contract addresses are watched |
| Your backend retries "create invoice" | `order_id` makes creation idempotent |
| Webhook receiver is down | Transactional outbox, exponential backoff for about 2.5 days, HMAC signatures |
| RPC providers cap block ranges, or their load-balanced nodes disagree on the head | Queries split automatically; the watcher steps back until the logs node has the blocks |
| A lagging RPC node reports an older head | Confirmed payments never flip back to unconfirmed |

Two of those rows were found by running the gateway against the live Sepolia
testnet, not by guessing. Both have regression tests.

## Quick start

Requires Python 3.10 or newer. Nothing to install for the demo:

```bash
git clone https://github.com/finchain-solutions/stablecoin-payment-gateway.git
cd stablecoin-payment-gateway
python -m stablepay demo                     # full walk-through on a simulated chain
python -m unittest discover -s tests -v      # 38 tests
```

Demo output (shortened):

```text
== 1. Exact payment: pending -> confirming -> paid after 3 confirmations
   inv_8db272b1  confirming due 49.900000 | confirmed 0.000000 | confirming 49.900000
   inv_8db272b1  paid       due 49.900000 | confirmed 49.900000 | confirming 0.000000
== 3. Reorg: an unconfirmed payment disappears, then is re-included
   inv_641dc5f8  confirming due 120.000000 | confirmed 0.000000 | confirming 120.000000
   reorg dropped the block:
   inv_641dc5f8  pending    due 120.000000 | confirmed 0.000000 | confirming 0.000000
== 5. ...the customer sends the rest late: credited and flagged
   inv_f7c0e332  paid       due 75.000000 | confirmed 75.000000 | confirming 0.000000 | LATE
== 7. unique_amount mode: one merchant address, amounts tagged per invoice
   customer must send exactly 25.000917 USDC to 0xbebe...
```

### Run it on a testnet

1. Copy `config.example.json` to `config.json` and put your own receiving
   addresses in `address_pool` (addresses from a wallet you control).
2. Set secrets as environment variables, never in the file:

   ```bash
   export STABLEPAY_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
   export STABLEPAY_WEBHOOK_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
   export BASE_SEPOLIA_RPC_URL="https://base-sepolia-rpc.publicnode.com"
   export SEPOLIA_RPC_URL="https://ethereum-sepolia-rpc.publicnode.com"
   ```

3. Start the example webhook receiver and the gateway:

   ```bash
   python examples/webhook_receiver.py &
   python -m stablepay serve --config config.json
   ```

4. Create an invoice and open the checkout page:

   ```bash
   curl -s http://127.0.0.1:8080/v1/invoices \
     -H "Authorization: Bearer $STABLEPAY_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"amount": "5.00", "token": "USDC", "chain_id": 84532, "order_id": "order-1001"}'
   # then open http://127.0.0.1:8080/pay/<id> and pay with test USDC from https://faucet.circle.com
   ```

Install as a command with `pip install .` and run `stablepay serve`.

## Supported networks and tokens

| Network | Chain id | Tokens | Default confirmations |
|---|---|---|---|
| Ethereum | 1 | USDC, USDT | 12 |
| Base | 8453 | USDC | 20 |
| Arbitrum One | 42161 | USDC, USDT (USDT0) | 20 |
| Polygon PoS | 137 | USDC, USDT (USDT0) | 64 |
| Sepolia (testnet) | 11155111 | USDC | 3 |
| Base Sepolia (testnet) | 84532 | USDC | 3 |

Every contract address was checked on-chain (symbol and decimals). Check them
yourself before going live, with any RPC endpoint:

```bash
python -m stablepay check-tokens --chain-id 1 --rpc-url https://ethereum-rpc.publicnode.com
```

Add other ERC-20 tokens or chains in the config (`custom_tokens`) or with
`stablepay.register_token(...)`. Confirmation counts are conservative defaults:
tune them per chain to the size of the payments you accept.

## Matching modes

| | `address_pool` (recommended) | `unique_amount` |
|---|---|---|
| Customer sends | Any amount to a dedicated address | One exact amount, e.g. `25.000917` |
| Partial and over-payments | Credited | Land in "unattributed" for manual review |
| What you run | A pool of addresses you control, swept to treasury by your wallet tooling | One address |
| Capacity | One open invoice per address (plus quarantine) | Up to 9,999 open invoices per base amount |

## API

All `/v1` endpoints need `Authorization: Bearer <api key>`. Send amounts as
**strings**: floats are rejected on purpose.

### `POST /v1/invoices`

```json
{"amount": "49.90", "token": "USDC", "chain_id": 8453,
 "order_id": "order-1001", "ttl_seconds": 1800, "metadata": {"customer_id": "42"}}
```

Returns `201` with the invoice. Repeating the call with the same `order_id`
returns the same invoice; a different amount for that `order_id` returns `409`.

### `GET /v1/invoices/{id}`

```json
{
  "id": "inv_da7bdebe69383641d36b",
  "status": "paid",
  "chain_id": 8453,
  "token": "USDC",
  "pay_to": "0x...",
  "amount_due": "49.900000",
  "received_confirmed": "49.900000",
  "received_pending": "0.000000",
  "excess": "0.000000",
  "late": false,
  "payment_uri": "ethereum:0x8335...@8453/transfer?address=0x...&uint256=49900000",
  "expires_at": 1765001800
}
```

`payment_uri` is an [EIP-681](https://eips.ethereum.org/EIPS/eip-681) link that
wallets open as a prefilled transfer (render it as a QR code if you like).

### `GET /pay/{id}`

A small hosted checkout page (light and dark mode, refreshes while open). The
invoice id is the only secret in the URL, so ids are 80-bit random.

### Invoice statuses

| Status | Meaning | What to do |
|---|---|---|
| `pending` | Waiting for money | Wait |
| `confirming` | Enough money on-chain, not yet confirmed | Show "processing" |
| `paid` | Exact amount confirmed | Fulfil the order |
| `overpaid` | More than due confirmed | Fulfil, refund `excess` |
| `underpaid` | Expired with part of the amount | Ask for the rest, or refund |
| `expired` | Expired with nothing received | Cancel |

`paid` and `overpaid` can also carry `"late": true` when money arrived after expiry.

## Webhooks

Events: `invoice.created`, `invoice.pending`, `invoice.confirming`,
`invoice.paid`, `invoice.overpaid`, `invoice.underpaid`, `invoice.expired`,
`transfer.detected`, `transfer.unattributed`, `transfer.removed`.

Each request has a `Stablepay-Signature: t=<unix time>,v1=<hex>` header, where
`v1 = HMAC-SHA256(secret, "<t>." + raw body)`. Verify it before trusting the
body:

```python
from stablepay.webhooks import verify
if not verify(secret, raw_body, request.headers["Stablepay-Signature"]):
    return 401
```

```javascript
// Node.js
const crypto = require("crypto");
function verify(secret, rawBody, header) {
  const parts = Object.fromEntries(header.split(",").map((p) => p.split("=")));
  if (Math.abs(Date.now() / 1000 - Number(parts.t)) > 300) return false;
  const mac = crypto.createHmac("sha256", secret).update(parts.t + ".").update(rawBody).digest("hex");
  return crypto.timingSafeEqual(Buffer.from(mac), Buffer.from(parts.v1 || ""));
}
```

Delivery is **at least once** and may be **out of order**: deduplicate by the
`Stablepay-Event-Id` header and act on the invoice `status` in the payload. See
[`examples/webhook_receiver.py`](examples/webhook_receiver.py).

## How it works

1. **Create.** The gateway picks a free address (or a unique amount), records
   the current block as the invoice's `start_block`, and writes an
   `invoice.created` event in the same database transaction.
2. **Watch.** Every few seconds the watcher asks the node for `Transfer` logs of
   the accepted token contracts *to* the watched addresses, from the last
   scanned block minus the reorg window.
3. **Reconcile.** Transfers that the node no longer returns inside that window
   were reorganised away and are removed. Ones that moved block are updated.
   New ones are matched to the newest eligible invoice, or kept as unattributed.
4. **Decide.** Each affected invoice is recomputed from its transfers:
   confirmed sum, unconfirmed sum, expiry. The rule lives in one function,
   `compute_status`, with a table-driven test.
5. **Notify.** The webhook dispatcher sends due events, signs them, and retries
   with backoff.

```text
stablepay/
  tokens.py      chains, verified token contracts, amount conversion
  abi.py         Transfer topic, address and topic encoding, EIP-681 links
  models.py      Invoice, Transfer, compute_status
  store.py       SQLite schema and queries, transactional outbox
  gateway.py     invoice creation, matching modes, status updates
  watcher.py     log scanning, reorg handling, provider quirks
  webhooks.py    signing, verification, delivery with retries
  rpc.py         JSON-RPC client with retries
  api.py         HTTP API and checkout page
  fakechain.py   in-memory chain with reorgs, used by tests and the demo
  cli.py         demo, serve, check-tokens
```

## Production checklist

This is a solid base, not a turnkey payment company. Before real money:

- **Keys.** The gateway only needs addresses, never private keys. Generate the
  pool from a hardware wallet, a multisig (Safe) or an MPC provider, and sweep
  funds to treasury with your own tooling.
- **RPC.** Use two paid RPC providers and alert when they disagree.
- **Confirmations.** Size them to the payment value. For large amounts wait for
  L1 finality on rollups.
- **TLS and access.** Run behind a reverse proxy with HTTPS; keep the API on a
  private network; rotate the API key and webhook secret.
- **Compliance.** Screen sender addresses against sanctions lists, and check
  your licensing duties (for example MiCA in the EU) before accepting payments.
- **Operations.** Monitor `transfer.unattributed` events, webhook failures and
  the gap between chain head and scan cursor. Back up the SQLite file, or port
  `store.py` to PostgreSQL.

Not included yet: native ETH payments, Solana and Tron (where much USDT lives),
refund execution, sanctions screening, multi-instance locking. Pull requests are
welcome.

## Need it built for your business?

FinChain Solutions builds stablecoin payment gateways, payout platforms and
treasury tooling end to end: multi-chain support, MPC custody, compliance
screening, accounting exports and audits.
[finchain-solutions.com](https://finchain-solutions.com)

## License

MIT
