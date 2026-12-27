"""Read-only public-data smoke check. No key, account request, POST or order send.
Run: python3 python/offline_check.py
"""
import importlib.util
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

spec = importlib.util.spec_from_file_location("race_bot_public_check", Path(__file__).with_name("main.py"))
assert spec is not None and spec.loader is not None
bot = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bot
spec.loader.exec_module(bot)


def main() -> int:
    original = bot.request_json
    hosts = {"gamma-api.polymarket.com", "clob.polymarket.com", "data-api.polymarket.com"}
    calls = []

    def public_only(url, **kwargs):
        if (urlsplit(url).hostname not in hosts or kwargs.get("key")
                or kwargs.get("method", "GET") != "GET" or kwargs.get("payload") is not None):
            raise AssertionError("Offline check forbids authenticated/trading calls")
        calls.append(urlsplit(url).hostname)
        return original(url, **kwargs)

    setattr(bot, "request_json", public_only)
    now = time.time()
    contracts = bot.find_contracts()
    eligible = sorted((c for c in contracts.values() if c.symbol.endswith("_YES.POLYMARKET")
                       and c.ends_at > bot.RACE_END + 3600 and c.volume >= 1000), key=lambda c: -c.volume)[:60]
    books = bot.fetch_books([c.token for c in eligible])
    liquid = [c for c in eligible if c.token in books and bot.liquid(books[c.token])]
    samples = []
    history_errors = []
    # Instrument increments below are explicit test inputs, NOT an authenticated discovery result.
    for c in liquid[:4]:
        book = books[c.token]
        try:
            history = bot.fetch_history(c.token)
        except Exception as exc:
            history_errors.append({"symbol": c.symbol, "error": type(exc).__name__})
            continue
        signal = bot.compute_signal(history, book, now)
        instrument = {"symbol": c.symbol, "price_increment": str(book.tick),
                      "qty_increment": "0.01", "min_qty": "1"}
        order = bot.size_order(instrument, book, "buy", 40)
        if order:
            assert float(order["qty"]) * float(order["limit_price"]) <= 40 + 1e-9
            assert order["asset_class"] == "prediction"
            assert float(order["limit_price"]) > book.ask
        samples.append({"symbol": c.symbol, "mid": book.mid, "spread": book.spread,
                        "history_points": len(history), "signal_ready": signal.ready,
                        "buy_signal": signal.buy, "z": round(signal.z, 3),
                        "sized_with_test_increments": order is not None})
    result = {"public_contract_sides": len(contracts), "late_liquid_volume_candidates": len(eligible),
              "fresh_two_sided_books": len(books), "entry_eligible_books": len(liquid),
              "public_get_requests": len(calls), "samples": samples, "history_errors": history_errors,
              "authenticated_discovery_tested": False, "orders_placed": 0}
    print(json.dumps(result, indent=2))
    return 0 if books and samples else 1


if __name__ == "__main__":
    raise SystemExit(main())
