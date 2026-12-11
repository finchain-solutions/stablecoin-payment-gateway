"""Command line: `python -m stablepay demo | serve | check-tokens`."""
import argparse
import logging
import sys
import threading
import time

from .abi import DECIMALS_SELECTOR, SYMBOL_SELECTOR, decode_abi_string
from .api import make_server
from .config import ConfigError, load_config
from .gateway import Gateway
from .rpc import JsonRpcClient, RpcError
from .store import Store
from .tokens import get_chain, tokens_on_chain
from .watcher import ChainWatcher
from .webhooks import WebhookDispatcher

log = logging.getLogger("stablepay")


def serve(config_path: str) -> int:
    try:
        cfg = load_config(config_path)
    except (ConfigError, OSError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    store = Store(cfg.database)
    heads = {}
    gateway = Gateway(store, cfg.gateway, heads=heads)
    watchers = []
    for chain_id, settings in cfg.gateway.chains.items():
        runtime = cfg.chains[chain_id]
        rpc = JsonRpcClient(runtime.rpc_url)
        heads[chain_id] = JsonRpcClient(runtime.rpc_url, timeout=5, retries=0).block_number
        actual = rpc.get_chain_id()
        if actual != chain_id:
            print(f"RPC for chain {chain_id} reports chain id {actual}; refusing to start", file=sys.stderr)
            return 2
        watchers.append(ChainWatcher(rpc, store, gateway, settings, reorg_depth=runtime.reorg_depth,
                                     start_block=runtime.start_block,
                                     max_block_range=runtime.max_block_range))
        log.info("watching %s (%s) for %s, %s confirmations, mode %s", get_chain(chain_id).name,
                 chain_id, ", ".join(settings.tokens), settings.confirmations, settings.mode)

    dispatcher = None
    if cfg.webhook_url:
        dispatcher = WebhookDispatcher(store, cfg.webhook_url, cfg.webhook_secret)

    server = make_server(gateway, cfg.api_host, cfg.api_port, cfg.api_key)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("API listening on http://%s:%s", cfg.api_host, cfg.api_port)

    try:
        while True:
            for watcher in watchers:
                try:
                    stats = watcher.poll()
                    if stats["new"] or stats["moved"] or stats["removed"]:
                        log.info("chain %s: %s", watcher.chain_id, stats)
                except Exception:
                    log.exception("poll failed for chain %s", watcher.chain_id)
            if dispatcher is not None:
                try:
                    dispatcher.deliver_due()
                except Exception:
                    log.exception("webhook delivery failed")
            time.sleep(cfg.poll_interval)
    except KeyboardInterrupt:
        log.info("shutting down")
        server.shutdown()
    return 0


def check_tokens(chain_id: int, rpc_url: str) -> int:
    """Ask the chain itself whether the configured contracts are what we think."""
    rpc = JsonRpcClient(rpc_url)
    try:
        actual = rpc.get_chain_id()
    except RpcError as exc:
        print(f"RPC error: {exc}", file=sys.stderr)
        return 2
    if actual != chain_id:
        print(f"RPC reports chain id {actual}, expected {chain_id}", file=sys.stderr)
        return 2
    ok = True
    for token in tokens_on_chain(chain_id):
        try:
            symbol = decode_abi_string(rpc.eth_call(token.address, SYMBOL_SELECTOR))
            decimals = int(rpc.eth_call(token.address, DECIMALS_SELECTOR), 16)
        except (RpcError, ValueError) as exc:
            print(f"FAIL  {token.symbol:<5} {token.address}  {exc}")
            ok = False
            continue
        # USDT on Arbitrum and Polygon was upgraded in place to USDT0 ("USD₮0").
        normalized = symbol.replace("₮", "T").upper()
        good = normalized.startswith(token.symbol) and decimals == token.decimals
        ok = ok and good
        print(f"{'OK  ' if good else 'FAIL'}  {token.symbol:<5} {token.address}  on-chain: {symbol}, "
              f"{decimals} decimals")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="stablepay", description="Self-hosted USDC/USDT payment gateway")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="run a simulated walk-through")
    p_serve = sub.add_parser("serve", help="run the API, chain watchers and webhooks")
    p_serve.add_argument("--config", default="config.json")
    p_check = sub.add_parser("check-tokens", help="verify token contracts on-chain")
    p_check.add_argument("--chain-id", type=int, required=True)
    p_check.add_argument("--rpc-url", required=True)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "demo":
        from .demo import run
        run()
        return 0
    if args.command == "serve":
        return serve(args.config)
    return check_tokens(args.chain_id, args.rpc_url)


if __name__ == "__main__":
    sys.exit(main())
