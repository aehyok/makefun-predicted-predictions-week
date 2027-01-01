"""Credential-free offline checks; every trading call is an in-memory fake.
Run: python3 -m unittest discover -s python -p 'test_*.py' -v
"""
from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("race_bot", Path(__file__).with_name("main.py"))
assert spec is not None and spec.loader is not None
bot = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bot
spec.loader.exec_module(bot)
NOW = bot.RACE_START + 3600
SYMBOL = "EXAMPLE_YES.POLYMARKET"
INSTRUMENT = {"symbol": SYMBOL, "asset_class": "prediction", "instrument_type": "binary",
              "resolution_status": "open", "status": "active", "tradable": True,
              "close_only": False, "multiplier": "1", "price_increment": "0.001",
              "qty_increment": "0.01", "min_qty": "1", "quote_currency": "USD"}
BOOK = bot.Book(0.499, 0.501, 10000, 10000, 0.001, NOW)
CONTRACT = bot.Contract(SYMBOL, "123", 100000, bot.RACE_END + 86400, "event-a")
# Leave one tick of headroom so successful carry buys still clear the yield floor.
CARRY_BOOK = replace(BOOK, bid=0.996, ask=0.997)
CARRY_CONTRACT = replace(CONTRACT, ends_at=NOW + 86400)


def points(price=0.5):
    return [[NOW - i * 900, price + (0.001 if i % 2 else -0.001)] for i in range(24, 0, -1)]


class FakeAPI:
    def __init__(self):
        self.base = "https://offline.invalid"
        self.orders = []
        self.calls = []
        self.fills = []
        self.position_items = []
        self.instruments = {SYMBOL: dict(INSTRUMENT)}
        self.refuse = False
        self.timeout_after_accept = False
        self.account = {"agent_id": "offline-agent", "equity": "1000", "cash": "1000", "buying_power": "1000"}

    def pages(self, path, **kwargs):
        if path.startswith("/v1/fills"):
            after = int(path.rsplit("after=", 1)[1])
            return [f for f in self.fills if f["seq"] > after]
        if path.startswith("/v1/orders"):
            return [o for o in self.orders if o["status"] in {"accepted", "partially_filled"}]
        return list(self.instruments.values())

    def call(self, path, method="GET", payload=None):
        self.calls.append((path, method, payload))
        if path == "/v1/account":
            return dict(self.account)
        if path == "/v1/positions":
            return {"items": self.position_items}
        if path.startswith("/v1/instruments/"):
            return dict(self.instruments[path.rsplit("/", 1)[1]])
        if path.startswith("/v1/orders?"):
            cid = path.split("client_order_id=")[-1]
            return {"items": [o for o in self.orders if o["client_order_id"] == cid], "has_more": False}
        if path == "/v1/orders" and method == "POST":
            assert payload is not None
            if self.refuse:
                raise bot.APIError(422)
            if not any(o["client_order_id"] == payload["client_order_id"] for o in self.orders):
                self.orders.append({**payload, "id": f"ord_local_{len(self.orders)}", "status": "accepted",
                                    "filled_qty": "0", "accepted_at": "2026-12-26T23:47:00Z"})
            if self.timeout_after_accept:
                self.timeout_after_accept = False
                raise TimeoutError()
            return {"order": self.orders[-1]}
        if path.startswith("/v1/orders/"):
            order = next(o for o in self.orders if o["id"] == path.rsplit("/", 1)[1])
            if method == "DELETE":
                order["cancel_requested"] = True
            return dict(order)
        raise AssertionError("Unexpected fake endpoint")


class PureTests(unittest.TestCase):
    def test_mapping_and_binary_outcomes(self):
        m = {"slug": "test-question", "active": True, "acceptingOrders": True,
             "enableOrderBook": True, "outcomes": '["Yes","No"]',
             "clobTokenIds": '["123","456"]', "endDate": "2027-01-10T00:00:00Z"}
        rows = bot.market_contracts([m, {"slug": "bad", "outcomes": "invalid json"}])
        self.assertEqual(rows["TEST_QUESTION_YES.POLYMARKET"].token, "123")
        self.assertFalse(bot.market_contracts([{**m, "outcomes": '["Team A","Team B"]'}]))
        self.assertFalse(bot.market_contracts([{**m, "umaResolutionStatus": "disputed"}]))
        self.assertLessEqual(len(bot.contract_symbol("long" * 60, "YES", "123")), 64)

    def test_books_missing_crossed_stale_and_bad_levels(self):
        doc = {"bids": [{"price": "0.499", "size": "10"}, {"price": "nan", "size": "20"}],
               "asks": [{"price": "0.501", "size": "20"}], "tick_size": "0.001",
               "timestamp": str(NOW * 1000)}
        b = bot.parse_book(doc, NOW)
        self.assertAlmostEqual(b.mid, 0.5)
        for change in ({"asks": []}, {"timestamp": "0"}, {"tick_size": "nan"},
                       {"asks": [{"price": "0.49", "size": "10"}]}):
            self.assertIsNone(bot.parse_book({**doc, **change}, NOW))
        self.assertFalse(bot.liquid(replace(BOOK, bid=0.4, ask=0.6)))
        self.assertFalse(bot.liquid(replace(BOOK, bid=0.019, ask=0.021)))

    def test_signal_mean_reversion_and_warmup(self):
        self.assertFalse(bot.compute_signal(points()[:10], BOOK, NOW).ready)
        self.assertFalse(bot.compute_signal(points(), BOOK, NOW).buy)
        dip = replace(BOOK, bid=0.454, ask=0.456)
        self.assertTrue(bot.compute_signal(points(), dip, NOW).buy)
        self.assertFalse(bot.compute_signal(points(), BOOK, NOW).exit)  # Recovery must cover the exit fee.
        self.assertTrue(bot.compute_signal(points(), replace(BOOK, bid=0.514, ask=0.516), NOW).exit)
        crash = replace(BOOK, bid=0.399, ask=0.401)
        self.assertFalse(bot.compute_signal(points(), crash, NOW).buy)
        self.assertFalse(bot.compute_signal(points(), BOOK, NOW + 10000).ready)

    def test_sizing_cash_ticks_depth_and_never_short(self):
        # At exactly $1, rounding down leaves less than the deliberate $1 entry minimum.
        self.assertIsNone(bot.size_order(INSTRUMENT, BOOK, "buy", 1))
        for budget in (1.01, 2.5, 40, 249):
            order = bot.size_order(INSTRUMENT, BOOK, "buy", budget)
            self.assertIsNotNone(order)
            self.assertLessEqual(Decimal(order["qty"]) * Decimal(order["limit_price"]), Decimal(str(budget)))
            self.assertEqual(Decimal(order["limit_price"]) % Decimal("0.001"), 0)
            self.assertGreater(float(order["limit_price"]), BOOK.ask)
            self.assertLessEqual(float(order["qty"]), BOOK.ask_qty * 0.1)
        sell = bot.size_order(INSTRUMENT, BOOK, "sell", 40, "1.23456789")
        self.assertEqual(sell["qty"], "1.23456789")
        self.assertLess(float(sell["limit_price"]), BOOK.bid)
        self.assertIsNone(bot.size_order(INSTRUMENT, BOOK, "sell", 40, "0"))
        self.assertIsNone(bot.size_order(INSTRUMENT, BOOK, "buy", -1))
        self.assertIsNone(bot.size_order(INSTRUMENT, BOOK, "buy", float("nan")))

    def test_nondividing_ticks_and_sparse_history(self):
        instrument = {**INSTRUMENT, "price_increment": "0.003"}
        order = bot.size_order(instrument, replace(BOOK, tick=0.01), "buy", 40)
        self.assertEqual(Decimal(order["limit_price"]) % Decimal("0.003"), 0)
        sparse = [p for i, p in enumerate(points()) if i not in range(10, 15)]
        self.assertFalse(bot.compute_signal(sparse, BOOK, NOW).ready)

    def test_empty_legacy_history_falls_back_to_data_api(self):
        responses = [{"history": []}, {"data": [{"timestamp": NOW - 900, "price": 0.5}]}]
        with patch.object(bot, "fetch_json", side_effect=responses) as fetch, patch.object(bot.time, "time", return_value=NOW):
            self.assertEqual(len(bot.fetch_history("123")), 1)
            self.assertIn("data-api.polymarket.com", fetch.call_args.args[0])

    def test_selection_status_enddate_and_diversification(self):
        self.assertEqual(bot.select_contracts({SYMBOL: CONTRACT}, {SYMBOL: INSTRUMENT}, {"123": BOOK}), [SYMBOL])
        self.assertFalse(bot.select_contracts({SYMBOL: replace(CONTRACT, ends_at=bot.RACE_END)},
                                              {SYMBOL: INSTRUMENT}, {"123": BOOK}))
        for change in ({"asset_class": "crypto"}, {"close_only": True}, {"resolution_status": "disputed"}):
            self.assertFalse(bot.instrument_ok({**INSTRUMENT, **change}))

    def test_pagination_uses_after_not_instrument_cursor(self):
        api = bot.API("https://offline.invalid", "")
        paths = []
        def call(path):
            paths.append(path)
            return {"items": [{"id": len(paths)}], "has_more": len(paths) == 1, "next_cursor": 12}
        api.call = call
        self.assertEqual(len(api.pages("/v1/fills?limit=500&after=0")), 2)
        self.assertEqual(paths[-1], "/v1/fills?limit=500&after=12")

    def test_exact_prediction_fee_and_carry_yield(self):
        expected = Decimal("377.61") * Decimal("0.294") * Decimal("0.706") * Decimal("0.05")
        self.assertEqual(expected, Decimal("3.918912102"))
        self.assertAlmostEqual(377.61 * bot.prediction_fee_per_share(0.294), float(expected), places=12)
        for p in (0.001, 0.294, 0.5, 0.960, 0.985, 0.996, 0.999):
            with self.subTest(p=p):
                d = Decimal(str(p))
                cost = d + Decimal("0.05") * d * (1 - d)
                self.assertAlmostEqual(bot.carry_net_yield(p), float((1 - cost) / cost), places=12)
        for p in (-1.0, 0.0, 1.0, 2.0):
            self.assertEqual(bot.prediction_fee_per_share(p), 0.0)
            self.assertEqual(bot.carry_net_yield(p), -1.0)
        self.assertEqual(bot.CARRY_MIN_ASK, 0.985)
        self.assertEqual([bot.carry_tier_cap(p) for p in (0.940, 0.959, 0.960, 0.984, 0.985, 0.995, 0.996, 0.999, 1.0)],
                         [0.0, 0.0, 0.0, 0.0, 0.07, 0.07, 0.10, 0.10, 0.0])

    def test_carry_min_ask_boundary_rejects_984_and_accepts_985(self):
        self.assertEqual(bot.CARRY_MIN_ASK, 0.985)
        for ask, eligible, cap in ((0.984, False, 0.0), (0.985, True, bot.CARRY_TIER2_CAP)):
            with self.subTest(ask=ask):
                book = replace(CARRY_BOOK, bid=ask - 0.001, ask=ask)
                self.assertEqual(bot.carry_eligible(CARRY_CONTRACT, book, NOW), eligible)
                self.assertEqual(bot.carry_tier_cap(ask), cap)

    def test_boundary_clamping_both_sides_preserves_budget_and_odd_lots(self):
        buy = bot.size_order(INSTRUMENT, replace(CARRY_BOOK, bid=0.998, ask=0.999), "buy", 100)
        self.assertEqual(Decimal(buy["limit_price"]), Decimal("0.999"))
        self.assertLessEqual(Decimal(buy["qty"]) * Decimal(buy["limit_price"]), 100)
        low = replace(BOOK, bid=0.001, ask=0.002)
        sell = bot.size_order(INSTRUMENT, low, "sell", 100, "1.23456789")
        self.assertEqual(Decimal(sell["limit_price"]), Decimal("0.001"))
        self.assertEqual(sell["qty"], "1.23456789")
        for order in (buy, sell):
            self.assertTrue(0 < Decimal(order["limit_price"]) < 1)
        normal = bot.size_order(INSTRUMENT, BOOK, "buy", 40)
        self.assertEqual(Decimal(normal["limit_price"]), Decimal("0.502"))

    def test_fee_hurdle_rejects_midprice_dip_and_accepts_net_edge(self):
        mid30 = replace(BOOK, bid=0.299, ask=0.301)
        self.assertAlmostEqual(2 * bot.prediction_fee_per_share(mid30.mid), 0.021)
        self.assertFalse(bot.compute_signal(points(0.315), mid30, NOW).buy)
        self.assertFalse(bot.compute_signal(points(0.334), mid30, NOW).buy)
        self.assertTrue(bot.compute_signal(points(0.335), mid30, NOW).buy)
        self.assertFalse(bot.compute_signal(points(0.391), mid30, NOW).buy)
        self.assertFalse(bot.compute_signal(points(0.30), mid30, NOW).exit)
        self.assertTrue(bot.compute_signal(points(0.289), mid30, NOW).exit)

    def test_carry_selection_yes_no_event_diversification_and_score(self):
        no = "EXAMPLE_NO.POLYMARKET"
        other = "OTHER_NO.POLYMARKET"
        contracts = {SYMBOL: CARRY_CONTRACT,
                     no: replace(CARRY_CONTRACT, symbol=no, token="456", volume=200000),
                     other: replace(CARRY_CONTRACT, symbol=other, token="789", event="event-b")}
        instruments = {s: {**INSTRUMENT, "symbol": s} for s in contracts}
        books = {"123": CARRY_BOOK, "456": CARRY_BOOK,
                 "789": replace(CARRY_BOOK, bid=0.989, ask=0.990)}
        picks = bot.select_carry_contracts(contracts, instruments, books, NOW)
        self.assertEqual(picks, [other, no])
        self.assertEqual(len({contracts[s].event for s in picks}), len(picks))
        self.assertEqual(bot.select_contracts({s: replace(c, ends_at=CONTRACT.ends_at)
                                               for s, c in contracts.items()}, instruments,
                                              {"123": BOOK, "456": BOOK, "789": replace(BOOK, bid=0.849, ask=0.851)}),
                         [other, no])

    def test_carry_net_yield_floor_rejects_999_and_accepts_998(self):
        self.assertEqual(bot.CARRY_MIN_NET_YIELD, 0.0015)
        for ask, expected_bps, eligible in ((0.999, 9.51, False), (0.998, 19.04, True)):
            with self.subTest(ask=ask):
                book = replace(CARRY_BOOK, bid=ask - 0.001, ask=ask)
                self.assertAlmostEqual(bot.carry_net_yield(ask) * 10000, expected_bps, places=2)
                self.assertEqual(bot.carry_eligible(CARRY_CONTRACT, book, NOW), eligible)

    def test_carry_selection_all_eligibility_filters(self):
        def select(c=CARRY_CONTRACT, b=CARRY_BOOK, i=INSTRUMENT):
            return bot.select_carry_contracts({SYMBOL: c}, {SYMBOL: i}, {"123": b}, NOW)
        self.assertEqual(select(), [SYMBOL])
        for c in (CONTRACT, replace(CARRY_CONTRACT, volume=4999),
                  replace(CARRY_CONTRACT, ends_at=NOW + 1800),
                  replace(CARRY_CONTRACT, ends_at=bot.RACE_END - 21600 + 1)):
            with self.subTest(contract=c):
                self.assertFalse(select(c=c))
        self.assertEqual(select(c=replace(CARRY_CONTRACT, ends_at=bot.RACE_END - 21600)), [SYMBOL])
        self.assertEqual(select(b=replace(CARRY_BOOK, ask=0.985, bid=0.984)), [SYMBOL])
        for b in (replace(CARRY_BOOK, ask=0.984, bid=0.983),
                  replace(CARRY_BOOK, ask=0.9995), replace(CARRY_BOOK, bid=0.919),
                  replace(CARRY_BOOK, bid=0.98), replace(CARRY_BOOK, ask_qty=49)):
            with self.subTest(book=b):
                self.assertFalse(select(b=b))
        self.assertFalse(select(i={**INSTRUMENT, "close_only": True}))
        with patch.object(bot, "carry_net_yield", return_value=0.0007):
            self.assertFalse(select())
        self.assertFalse(bot.select_carry_contracts({SYMBOL: CARRY_CONTRACT}, {SYMBOL: INSTRUMENT}, {}, NOW))

    def test_carry_selection_max_twenty_eight_events(self):
        self.assertEqual(bot.CARRY_MAX_PICKS, 28)
        contracts = {f"EVENT_{i}_{'YES' if i % 2 else 'NO'}.POLYMARKET":
                     replace(CARRY_CONTRACT, symbol=f"EVENT_{i}_{'YES' if i % 2 else 'NO'}.POLYMARKET",
                             token=str(i), event=str(i), volume=5000 + i) for i in range(32)}
        instruments = {s: {**INSTRUMENT, "symbol": s} for s in contracts}
        picks = bot.select_carry_contracts(contracts, instruments,
                                           {c.token: CARRY_BOOK for c in contracts.values()}, NOW)
        self.assertEqual(len(picks), 28)
        self.assertEqual(picks[0], "EVENT_31_YES.POLYMARKET")
        self.assertEqual(picks[-1], "EVENT_4_NO.POLYMARKET")

    def test_carry_twelve_hour_stability_rejects_range_and_recovered_dip(self):
        self.assertEqual(bot.CARRY_STABILITY_SEC, 12 * 3600)
        self.assertEqual(bot.CARRY_MAX_12H_RANGE, 0.030)
        book = replace(CARRY_BOOK, bid=0.984, ask=0.986)
        # These samples predate the six-hour crash window, isolating the new gates.
        cases = (([[NOW - 8 * 3600, 0.960], [NOW - 7 * 3600, 0.999]], True),
                 ([[NOW - 8 * 3600, 0.950], [NOW - 7 * 3600, 0.951]], True),
                 ([[NOW - 8 * 3600, 0.975], [NOW - 7 * 3600, 0.990]], False),
                 ([], False))
        for history, expected in cases:
            with self.subTest(history=history):
                self.assertEqual(bot.carry_falling(history, book, NOW), expected)

    def test_carry_twelve_hour_stability_window_and_strict_dip_boundary(self):
        low = CARRY_BOOK.mid - bot.CARRY_MAX_12H_RANGE
        self.assertFalse(bot.carry_falling([[NOW - 43200, low]], CARRY_BOOK, NOW))
        self.assertTrue(bot.carry_falling([[NOW - 43200, low - 0.000001]], CARRY_BOOK, NOW))
        self.assertTrue(bot.carry_falling([[NOW, low - 0.000001]], CARRY_BOOK, NOW))
        self.assertFalse(bot.carry_falling([[NOW - 43201, 0.1], [NOW + 1, 0.1]], CARRY_BOOK, NOW))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = bot.Store(Path(self.temp.name) / "state.json")
        self.api = FakeAPI()
        self.runner = bot.Bot(self.api, self.store, "1234abcd")
        self.runner.contracts = {SYMBOL: CONTRACT}
        self.runner.instruments = {SYMBOL: dict(INSTRUMENT)}
        self.runner.picks = [SYMBOL]
        self.runner.next_discovery = NOW + 10000
        self.store.data.update(history={SYMBOL: points()}, started=NOW - 10000)
        self.quiet = redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.clock = patch.object(bot.time, "time", return_value=NOW)
        self.clock.start()
        self.network = patch.object(bot, "request_json", side_effect=AssertionError("Unit tests forbid network requests"))
        self.network.start()

    def tearDown(self):
        self.network.stop()
        self.clock.stop()
        self.quiet.__exit__(None, None, None)
        self.store.lock.close()
        self.temp.cleanup()

    def cycle(self, book=BOOK):
        with patch.object(bot, "fetch_books", return_value={"123": book}):
            return self.runner.run_step()

    def add_candidate(self, symbol=SYMBOL, *, carry=True, event="event-a", token="123", book=None):
        c = replace(CARRY_CONTRACT if carry else CONTRACT, symbol=symbol, event=event, token=token)
        self.runner.contracts[symbol] = c
        self.runner.instruments[symbol] = {**INSTRUMENT, "symbol": symbol}
        self.api.instruments[symbol] = {**INSTRUMENT, "symbol": symbol}
        picks = self.runner.carry_picks if carry else self.runner.picks
        if symbol not in picks:
            picks.append(symbol)
        b = book or (CARRY_BOOK if carry else BOOK)
        self.store.data["history"][symbol] = points(b.mid)
        return b

    def hold_position(self, symbol=SYMBOL, *, qty="100", cost="0.999", engine="carry"):
        p = {"symbol": symbol, "asset_class": "prediction", "qty": qty, "avg_cost": cost}
        self.api.position_items.append(p)
        self.store.data.setdefault("pos_engine", {})[symbol] = engine
        return p

    def run_books(self, books):
        with patch.object(bot, "fetch_books", return_value=books):
            return self.runner.run_step()

    def no_floor(self):
        self.store.data["fill_ids"] = [str(i) for i in range(bot.TARGET_FILLS)]

    def test_default_disables_mr_dip_entries_but_keeps_carry_and_mr_exits(self):
        self.assertIs(bot.ENABLE_MEAN_REVERSION, False)
        self.no_floor()
        dip = replace(BOOK, bid=0.454, ask=0.456)
        self.assertTrue(bot.compute_signal(points(), dip, NOW).buy)
        self.assertEqual(self.cycle(dip), "hold")
        self.assertFalse(self.api.orders)
        self.assertNotIn("pending", self.store.data)
        self.assertNotIn(SYMBOL, self.store.data["pos_engine"])

        carry = "CARRY_NO.POLYMARKET"
        self.add_candidate(carry, event="carry-event", token="456")
        self.assertEqual(self.run_books({"123": dip, "456": CARRY_BOOK}), "carry_buy")
        self.assertEqual(len(self.api.orders), 1)
        order = self.api.orders[0]
        self.assertEqual((order["symbol"], order["side"]), (carry, "buy"))
        self.assertEqual(self.store.data["pos_engine"][carry], "carry")
        order.update(status="filled", filled_qty=order["qty"])
        self.hold_position(carry, qty=order["qty"], cost=order["limit_price"])
        self.api.account.update(cash="900", buying_power="900")

        self.hold_position(qty="10", cost="0.457", engine="mr")
        recovered = replace(BOOK, bid=0.514, ask=0.516)
        self.assertTrue(bot.compute_signal(points(), recovered, NOW).exit)
        self.assertEqual(self.run_books({"123": recovered, "456": CARRY_BOOK}), "order_attempt")
        self.assertEqual(len(self.api.orders), 2)
        self.assertEqual((self.api.orders[1]["symbol"], self.api.orders[1]["side"]), (SYMBOL, "sell"))
        self.assertEqual(Decimal(self.api.orders[1]["qty"]), Decimal("10"))
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "mr")
        self.assertNotIn("floor_attempts", self.store.data)

    def test_disabled_mr_still_allows_participation_fallback_on_dip(self):
        self.assertIs(bot.ENABLE_MEAN_REVERSION, False)
        dip = replace(BOOK, bid=0.454, ask=0.456)
        self.assertTrue(bot.compute_signal(points(), dip, NOW).buy)
        self.assertEqual(self.cycle(dip), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "floor")
        self.assertEqual(self.store.data["floor_attempts"], 1)
        order = self.api.orders[0]
        self.assertLessEqual(Decimal(order["qty"]) * Decimal(order["limit_price"]), Decimal("2.5"))

    def test_sequence_is_persisted_and_clock_rollback_safe(self):
        first = self.store.next_id("1234abcd")
        self.store.lock.close()
        restarted = bot.Store(self.store.path)
        try:
            with patch.object(bot.time, "time_ns", return_value=1):
                second = restarted.next_id("1234abcd")
            self.assertGreater(int(second.split(".")[-1]), int(first.split(".")[-1]))
        finally:
            restarted.lock.close()

    def test_fill_count_deduplicated_and_in_window_only(self):
        self.api.fills = [{"seq": i, "id": f"f{i}", "asset_class": "prediction", "symbol": SYMBOL,
                           "qty": "1", "filled_at": "2026-12-27T00:00:00Z"} for i in range(1, 4)]
        self.api.fills.append({**self.api.fills[0], "seq": 4, "id": "old", "filled_at": "2026-12-01T00:00:00Z"})
        self.runner.sync_fills()
        self.runner.sync_fills()
        self.assertEqual(len(self.store.data["fill_ids"]), 3)

    def test_probe_is_small_tagged_and_accepted_is_not_a_fill(self):
        self.assertEqual(self.cycle(), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        order = self.api.orders[0]
        self.assertRegex(order["client_order_id"], r"^mf1\.1234abcd\.[0-9]+$")
        self.assertEqual(order["asset_class"], "prediction")
        self.assertLessEqual(float(order["qty"]) * float(order["limit_price"]), 2.5)
        self.assertFalse(self.store.data["fill_ids"])

    def test_timeout_reconciles_without_a_second_order(self):
        self.api.timeout_after_accept = True
        self.cycle()
        self.assertIn("pending", self.store.data)
        self.cycle()
        self.assertNotIn("pending", self.store.data)
        self.assertEqual(sum(method == "POST" for _, method, _ in self.api.calls), 1)

    def test_refusal_and_floor_attempt_budget(self):
        self.api.refuse = True
        self.cycle()
        self.assertNotIn("pending", self.store.data)
        self.assertEqual(self.store.data["floor_attempts"], 1)
        self.store.data["floor_attempts"] = bot.MAX_FLOOR_ATTEMPTS
        self.store.data["last_order"] = {}
        self.store.data["last_floor"] = 0
        self.cycle()
        self.assertEqual(sum(method == "POST" for _, method, _ in self.api.calls), 1)

    def test_twelve_fills_stop_probes(self):
        self.store.data["fill_ids"] = [str(i) for i in range(12)]
        self.cycle()
        self.assertFalse(self.api.orders)

    def test_cash_exposure_and_missing_books_block_buys(self):
        self.api.account["cash"] = "0"
        self.cycle()
        self.assertFalse(self.api.orders)
        self.api.account["cash"] = "1000"
        self.api.position_items = [{"symbol": "OTHER_YES.POLYMARKET", "asset_class": "prediction",
                                    "qty": "400", "avg_cost": "0.5"}]
        self.cycle()
        self.assertFalse(self.api.orders)

    def test_stale_cancel_and_bind_is_untouched(self):
        self.api.orders = [{"id": "ord_local", "symbol": SYMBOL, "asset_class": "prediction",
                            "client_order_id": "mf1.1234abcd.1", "status": "accepted",
                            "accepted_at": "2026-12-26T23:47:00Z"},
                           {"id": "bind", "symbol": "BTC-USD", "asset_class": "crypto",
                            "client_order_id": "mf1:binding", "status": "accepted"}]
        self.cycle()
        self.assertTrue(self.api.orders[0].get("cancel_requested"))
        self.assertFalse(self.api.orders[1].get("cancel_requested"))
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def pending(self, side="buy", created=NOW):
        payload = bot.size_order(INSTRUMENT, BOOK, side, 2.5, "10")
        payload["client_order_id"] = "mf1.1234abcd.100"
        self.store.data["pending"] = {"payload": payload, "created": created,
                                      "reason": "mean_reversion", "attempted": True}

    def test_pending_sell_cannot_turn_into_short(self):
        self.pending("sell")
        self.cycle()
        self.assertIn("pending", self.store.data)
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_provably_unsent_unsafe_intent_can_be_discarded(self):
        self.pending("sell")
        self.store.data["pending"]["attempted"] = False
        self.cycle()
        self.assertNotIn("pending", self.store.data)
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_previous_commit_intent_is_not_resubmitted_under_new_commit(self):
        self.pending()
        self.store.data["pending"]["payload"]["client_order_id"] = "mf1.87654321.100"
        self.cycle()
        self.assertIn("pending", self.store.data)
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_no_pending_replay_before_window_or_after_deadline(self):
        for when in (bot.RACE_START - 1, bot.RACE_END + 1):
            self.pending(created=when)
            with patch.object(bot.time, "time", return_value=when):
                self.cycle()
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_quarantined_intent_does_not_block_cancel_housekeeping(self):
        self.pending(created=NOW - 10000)
        self.api.orders = [{"id": "ord_local", "symbol": SYMBOL, "asset_class": "prediction",
                            "client_order_id": "mf1.1234abcd.1", "status": "accepted",
                            "accepted_at": "2026-12-26T23:47:00Z"}]
        self.cycle()
        self.assertTrue(self.api.orders[0].get("cancel_requested"))
        self.assertIn("pending", self.store.data)

    def test_account_mismatch_fails_closed(self):
        self.runner.check_identity(self.api.account)
        self.api.account["agent_id"] = "another-offline-agent"
        self.pending()
        with self.assertRaises(RuntimeError):
            self.cycle()
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_flat_clears_participation_timer(self):
        self.store.data["floor_positions"] = {SYMBOL: NOW - 3600}
        self.store.data["fill_ids"] = [str(i) for i in range(12)]
        self.cycle()
        self.assertNotIn(SYMBOL, self.store.data["floor_positions"])

    def test_unknown_small_holding_blocks_new_event_risk(self):
        self.api.position_items = [{"symbol": "UNKNOWN_YES.POLYMARKET", "asset_class": "prediction",
                                    "qty": "1", "avg_cost": "0.5"}]
        self.assertEqual(self.cycle(), "risk_paused")
        self.assertFalse(self.api.orders)

    def test_loop_survives_http_timeout_and_other_cycle_errors(self):
        output = io.StringIO()
        with patch.object(self.runner, "run_step", side_effect=[bot.APIError(429), TimeoutError(), RuntimeError(), "hold"]), \
                patch.object(bot.time, "sleep", side_effect=[None, None, None, KeyboardInterrupt()]), \
                redirect_stdout(output):
            with self.assertRaises(KeyboardInterrupt):
                bot.run_loop(self.runner)
        cycles = [json.loads(line) for line in output.getvalue().splitlines() if json.loads(line)["event"] == "cycle"]
        self.assertEqual(len(cycles), 4)
        self.assertEqual(cycles[-1]["result"], "hold")
        self.assertTrue(all("+00:00" in row["utc"] for row in cycles))

    def test_once_exits_after_one_mocked_cycle(self):
        with patch.object(self.runner, "run_step", return_value="hold") as cycle:
            self.assertEqual(bot.run_loop(self.runner, once=True), 0)
            cycle.assert_called_once()

    def test_cumulative_probe_spend_limit_survives_restart_state(self):
        self.store.data["floor_spent"] = 40
        self.cycle()
        self.assertFalse(self.api.orders)

    def test_participation_exit_works_without_optional_opened_at(self):
        self.store.data["floor_positions"] = {SYMBOL: NOW - 2000}
        self.api.position_items = [{"symbol": SYMBOL, "asset_class": "prediction", "qty": "5", "avg_cost": "0.47"}]
        self.cycle(replace(BOOK, bid=0.469, ask=0.471))
        self.assertEqual(self.api.orders[0]["side"], "sell")

    def test_carry_orders_diversify_over_independent_events(self):
        self.no_floor()
        self.add_candidate()
        second = "OTHER_NO.POLYMARKET"
        self.add_candidate(second, event="event-b", token="456")
        books = {"123": CARRY_BOOK, "456": CARRY_BOOK}
        self.assertEqual(self.run_books(books), "carry_buy")
        self.assertEqual(len(self.api.orders), 1)
        first = self.api.orders[0]
        self.assertEqual(first["symbol"], SYMBOL)
        self.assertGreaterEqual(float(first["qty"]) * float(first["limit_price"]), 50)
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "carry")
        self.assertEqual(json.loads(self.store.path.read_text())["pos_engine"][SYMBOL], "carry")
        # Only a confirmed position, never expected fill proceeds, enables this next snapshot.
        first.update(status="filled", filled_qty=first["qty"])
        self.hold_position(qty=first["qty"])
        self.api.account.update(cash="900", buying_power="900")
        self.assertEqual(self.run_books(books), "carry_buy")
        self.assertEqual(len(self.api.orders), 2)
        self.assertEqual(self.api.orders[1]["symbol"], second)
        self.assertEqual(self.store.data["pos_engine"][second], "carry")
        self.assertTrue(all(bot.TAG_RE.fullmatch(o["client_order_id"]) for o in self.api.orders))

    def test_carry_blocks_other_side_of_held_event(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        no = "EXAMPLE_NO.POLYMARKET"
        self.add_candidate(no, token="456")
        self.assertEqual(self.run_books({"123": CARRY_BOOK, "456": CARRY_BOOK}), "hold")
        self.assertFalse(self.api.orders)

    def test_carry_same_symbol_top_up_obeys_headroom_and_cooldown(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position(qty="20")
        self.store.data["last_order"] = {SYMBOL: NOW - 599}
        self.assertEqual(self.cycle(CARRY_BOOK), "hold")
        self.store.data["last_order"][SYMBOL] = NOW - 600
        self.assertEqual(self.cycle(CARRY_BOOK), "carry_buy")
        order = self.api.orders[0]
        self.assertLessEqual(float(order["qty"]) * float(order["limit_price"]), 100 - 19.98 + 1e-9)

    def test_carry_never_tops_up_noncarry_holding(self):
        self.no_floor()
        self.add_candidate()
        # Suppress ordinary MR exit to isolate attempted relabelling of a carry candidate.
        self.hold_position(qty="20", engine="mr")
        with patch.object(bot, "size_order", wraps=bot.size_order) as size:
            self.cycle(CARRY_BOOK)
        self.assertTrue(all(call.args[2] != "buy" for call in size.call_args_list))
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "mr")

    def test_carry_tail_budget_and_total_cap(self):
        self.no_floor()
        self.add_candidate()
        old = "OLDER_YES.POLYMARKET"
        low = replace(CARRY_BOOK, bid=0.939, ask=0.940)
        self.add_candidate(old, event="old", token="456", book=low)
        self.hold_position(old, qty="106.4", cost="0.94")
        # ~10% * 6% consumes all the 0.6% tail allowance, despite abundant cash.
        self.assertEqual(self.run_books({"123": CARRY_BOOK, "456": low}), "hold")
        self.assertFalse(self.api.orders)
        self.api.position_items[0].update(qty="407", avg_cost="0.985")
        tight = replace(CARRY_BOOK, bid=0.984, ask=0.985)
        self.assertEqual(self.run_books({"123": CARRY_BOOK, "456": tight}), "hold")
        self.assertFalse(self.api.orders)
        self.api.position_items[0].update(qty="995", avg_cost="0.999")
        self.assertEqual(self.run_books({"123": CARRY_BOOK, "456": CARRY_BOOK}), "hold")
        self.assertFalse(self.api.orders)

    def test_carry_deploys_up_to_99_percent_without_exceeding_risk_caps(self):
        self.no_floor()
        self.assertEqual(bot.CARRY_TOTAL_CAP, 0.99)
        self.assertEqual(bot.CARRY_TAIL_BUDGET, 0.006)
        equity = Decimal("100000")
        deployed = Decimal("0")
        self.api.account.update(equity=str(equity), cash=str(equity), buying_power=str(equity))
        deep = replace(CARRY_BOOK, ask_qty=1000000)
        books = {}
        for i in range(11):
            symbol = f"CARRY_{i}_YES.POLYMARKET"
            token = str(1000 + i)
            self.add_candidate(symbol, event=f"carry-{i}", token=token, book=deep)
            books[token] = deep
        for i in range(10):
            with self.subTest(entry=i):
                self.assertEqual(self.run_books(books), "carry_buy")
                self.assertEqual(len(self.api.orders), i + 1)
                order = self.api.orders[-1]
                notional = Decimal(order["qty"]) * Decimal(order["limit_price"])
                self.assertLessEqual(notional, equity * Decimal("0.10"))
                deployed += notional
                self.assertLessEqual(deployed, equity * Decimal("0.99"))
                tail_weight = max(Decimal("0.001"), 1 - Decimal(order["limit_price"]))
                self.assertLessEqual(deployed / equity * tail_weight, Decimal("0.006"))
                # Confirm fills only in the fake venue before releasing its open-order block.
                order.update(status="filled", filled_qty=order["qty"])
                self.hold_position(order["symbol"], qty=order["qty"], cost=order["limit_price"])
                cash = str(equity - deployed)
                self.api.account.update(cash=cash, buying_power=cash)
        self.assertLess(equity * Decimal("0.99") - deployed, Decimal("0.01"))
        self.assertEqual(self.run_books(books), "hold")
        self.assertEqual(len(self.api.orders), 10)

    def test_carry_budget_preserves_each_tier_cap_and_top_up_headroom(self):
        self.assertEqual((bot.CARRY_TIER1_CAP, bot.CARRY_TIER2_CAP, bot.CARRY_TIER3_CAP),
                         (0.10, 0.07, 0.025))
        equity = 100000
        for ask, cap in ((0.998, 0.10), (0.990, 0.07), (0.985, 0.07)):
            with self.subTest(ask=ask):
                book = replace(CARRY_BOOK, bid=ask - 0.001, ask=ask)
                self.add_candidate(book=book)
                books = {"123": book}
                budget = self.runner.buy_budget(SYMBOL, "carry", {}, {}, books, equity, equity, NOW)
                self.assertAlmostEqual(budget, equity * cap)
                self.assertLessEqual(budget / equity * (1 - ask), bot.CARRY_TAIL_BUDGET)
                position = self.hold_position(cost=str(ask))
                positions = {SYMBOL: position}
                for current, expected in ((equity * cap - 60, 60), (equity * cap, 0)):
                    position["qty"] = str(current / ask)
                    self.assertAlmostEqual(self.runner.buy_budget(
                        SYMBOL, "carry", positions, {SYMBOL: current}, books, equity, equity, NOW), expected)

    def test_carry_tail_budget_partially_limits_new_weight(self):
        self.no_floor()
        self.api.account.update(equity="100000", cash="100000", buying_power="100000")
        entry = replace(CARRY_BOOK, bid=0.984, ask=0.985)
        self.add_candidate(book=entry)
        old = "OLDER_NO.POLYMARKET"
        low = replace(CARRY_BOOK, bid=0.939, ask=0.940)
        self.add_candidate(old, event="old", token="456", book=low)
        self.hold_position(old, qty="10000", cost="0.94")
        self.store.data["last_order"] = {old: NOW}
        self.assertEqual(self.run_books({"123": entry, "456": low}), "carry_buy")
        order = self.api.orders[0]
        added = float(order["qty"]) * float(order["limit_price"])
        tail_used = 9400 / 100000 * 0.06
        self.assertLessEqual(added, 100000 * (bot.CARRY_TAIL_BUDGET - tail_used) / (1 - entry.ask) + 1e-9)
        self.assertGreaterEqual(added, bot.CARRY_MIN_ORDER_USD)

    def test_carry_no_micro_fills_even_when_displayed_notional_passes(self):
        self.no_floor()
        self.add_candidate()
        for book in (replace(CARRY_BOOK, ask_qty=100), replace(CARRY_BOOK, ask_qty=500)):
            with self.subTest(depth=book.ask_qty):
                self.assertTrue(bot.carry_eligible(CARRY_CONTRACT, book, NOW))
                self.assertEqual(self.cycle(book), "hold")
                self.assertFalse(self.api.orders)
        self.api.account.update(cash="51", buying_power="51")
        self.assertEqual(self.cycle(CARRY_BOOK), "hold")
        self.assertFalse(self.api.orders)

    def test_carry_holds_old_position_near_race_end_and_prunes_closed_label(self):
        self.no_floor()
        self.add_candidate()
        position = self.hold_position()
        position["opened_at"] = "2026-12-26T23:47:00Z"
        later = bot.RACE_END - 60
        self.runner.next_discovery = later + 10000
        with patch.object(bot.time, "time", return_value=later):
            self.assertEqual(self.cycle(replace(CARRY_BOOK, observed=later)), "hold")
        self.assertFalse(self.api.orders)
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "carry")
        self.api.position_items.clear()  # Binary cash settlement confirmed flat by venue.
        self.runner.carry_picks.clear()
        self.cycle(CARRY_BOOK)
        self.assertNotIn(SYMBOL, self.store.data["pos_engine"])

    def test_legacy_carry_below_entry_floor_is_held_after_restart_and_still_stops(self):
        self.no_floor()
        legacy = replace(CARRY_BOOK, bid=0.969, ask=0.970)
        self.add_candidate(book=legacy)
        self.hold_position(cost="0.970")
        self.store.save()
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner = bot.Bot(self.api, self.store, "1234abcd")
        with patch.object(bot, "find_contracts", return_value={SYMBOL: CARRY_CONTRACT}):
            self.assertEqual(self.cycle(legacy), "hold")
        self.assertFalse(self.runner.carry_picks)
        self.assertFalse(self.api.orders)
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "carry")
        self.assertEqual(self.cycle(replace(legacy, bid=0.935, ask=0.936)), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual(self.api.orders[0]["side"], "sell")
        self.assertEqual(self.store.data["stopped_carry_events"], {"event-a": NOW})

    def test_carry_adverse_bid_stop_and_paused_risk_still_exit(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        self.store.data["outside_fills"] = 1
        dropped = replace(CARRY_BOOK, bid=0.960, ask=0.961)
        self.assertEqual(self.cycle(dropped), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual(self.api.orders[0]["side"], "sell")
        self.assertLessEqual(float(self.api.orders[0]["qty"]), 100)

    def test_carry_stop_blocks_same_symbol_and_event_after_restart_and_closure(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        self.assertEqual(self.cycle(replace(CARRY_BOOK, bid=0.960, ask=0.961)), "order_attempt")
        self.assertEqual(self.store.data["stopped_carry_events"], {"event-a": NOW})
        self.assertEqual(json.loads(self.store.path.read_text())["stopped_carry_events"], {"event-a": NOW})
        self.api.orders[0].update(status="filled", filled_qty=self.api.orders[0]["qty"])
        self.api.position_items.clear()
        self.add_candidate()  # Calm recovered prices must not mask the persistent event block.
        no = "EXAMPLE_NO.POLYMARKET"
        other = "UNRELATED_YES.POLYMARKET"
        self.add_candidate(no, token="456")
        self.add_candidate(other, event="unrelated", token="789")
        self.store.data.update(carry_highs={}, last_order={})
        self.store.save()
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        previous = self.runner
        self.runner = bot.Bot(self.api, self.store, "1234abcd", contracts=previous.contracts,
                              instruments=previous.instruments, carry_picks=[SYMBOL, no],
                              next_discovery=NOW + 10000)
        books = {"123": CARRY_BOOK, "456": CARRY_BOOK, "789": CARRY_BOOK}
        for symbol in (SYMBOL, no):
            with self.subTest(symbol=symbol):
                self.assertEqual(self.runner.buy_budget(symbol, "carry", {}, {}, books, 1000, 1000, NOW), 0.0)
        self.assertGreater(self.runner.buy_budget(other, "carry", {}, {}, books, 1000, 1000, NOW), 0)
        self.assertEqual(self.run_books(books), "hold")
        self.assertNotIn(SYMBOL, self.store.data["pos_engine"])
        self.assertEqual(self.store.data["stopped_carry_events"], {"event-a": NOW})
        self.assertEqual(len(self.api.orders), 1)

    def test_carry_stop_timeout_is_durable_before_post_and_reconciles_once(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        self.api.timeout_after_accept = True
        original = self.api.call
        def call(path, method="GET", payload=None):
            if method == "POST":
                durable = json.loads(self.store.path.read_text())
                self.assertEqual(durable["pending"]["reason"], "carry_stop")
                self.assertEqual(durable["stopped_carry_events"], {"event-a": NOW})
            return original(path, method, payload)
        with patch.object(self.api, "call", side_effect=call):
            self.assertEqual(self.cycle(replace(CARRY_BOOK, bid=0.960, ask=0.961)), "pending_order")
        self.assertEqual(self.store.data["pending"]["reason"], "carry_stop")
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner = bot.Bot(self.api, self.store, "1234abcd")
        self.assertEqual(self.cycle(), "reconciled")
        self.assertNotIn("pending", self.store.data)
        self.assertEqual(json.loads(self.store.path.read_text())["stopped_carry_events"], {"event-a": NOW})
        self.assertEqual(sum(m == "POST" for _, m, _ in self.api.calls), 1)

    def test_carry_stop_refusal_keeps_event_block_but_does_not_block_sell_retry(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        self.api.refuse = True
        dropped = replace(CARRY_BOOK, bid=0.960, ask=0.961)
        self.assertEqual(self.cycle(dropped), "order_attempt")
        self.assertNotIn("pending", self.store.data)
        self.assertEqual(self.store.data["stopped_carry_events"], {"event-a": NOW})
        self.api.refuse = False
        self.store.data["last_order"].clear()
        self.assertEqual(self.cycle(dropped), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual(self.api.orders[0]["side"], "sell")
        self.assertEqual(self.store.data["stopped_carry_events"], {"event-a": NOW})

    def test_noncarry_exit_does_not_stop_carry_event(self):
        self.no_floor()
        self.hold_position(qty="10", cost="0.5", engine="mr")
        self.assertEqual(self.cycle(replace(BOOK, bid=0.399, ask=0.401)), "order_attempt")
        self.assertEqual(self.api.orders[0]["side"], "sell")
        self.assertFalse(self.store.data.get("stopped_carry_events"))

    def test_carry_stop_uses_named_multiplier_at_boundary(self):
        self.assertEqual(bot.CARRY_STOP_MULT, 0.80)
        position = self.hold_position()
        signal = bot.compute_signal(points(), BOOK, NOW)
        for cost in (0.94, 0.95, 0.96):
            position["avg_cost"] = str(cost)
            threshold = cost - max(0.03, 0.80 * (1.0 - cost))
            for bid, expected in ((threshold + 0.000001, False),
                                  (threshold, True), (threshold - 0.000001, True)):
                with self.subTest(cost=cost, bid=bid):
                    book = replace(CARRY_BOOK, bid=bid, ask=bid + 0.001)
                    self.assertEqual(self.runner.exit_due(
                        SYMBOL, position, CARRY_CONTRACT, book, signal, NOW), expected)
        position["avg_cost"] = "0.94"
        with patch.object(bot, "CARRY_STOP_MULT", 0.60):
            book = replace(CARRY_BOOK, bid=0.901, ask=0.902)
            self.assertTrue(self.runner.exit_due(SYMBOL, position, CARRY_CONTRACT, book, signal, NOW))

    def test_carry_stop_preserves_three_cent_minimum_floor(self):
        position = self.hold_position()
        signal = bot.compute_signal(points(), BOOK, NOW)
        for cost in (0.97, 0.985, 0.999):
            position["avg_cost"] = str(cost)
            threshold = cost - 0.03
            for bid, expected in ((threshold + 0.000001, False),
                                  (threshold, True), (threshold - 0.000001, True)):
                with self.subTest(cost=cost, bid=bid):
                    book = replace(CARRY_BOOK, bid=bid, ask=bid + 0.001)
                    self.assertEqual(self.runner.exit_due(
                        SYMBOL, position, CARRY_CONTRACT, book, signal, NOW), expected)

    def test_carry_hard_crash_guard_preserves_strict_boundaries(self):
        position = self.hold_position()
        signal = bot.compute_signal(points(), BOOK, NOW)
        # Widen only the test's ordinary stop to isolate the otherwise-shadowed crash guard.
        with patch.object(bot, "CARRY_STOP_MULT", 100.0):
            for cost, bid, expected in ((0.9849, 0.919, False), (0.985, 0.920, False),
                                        (0.985, 0.919, True), (0.999, 0.920, False),
                                        (0.999, 0.919, True)):
                with self.subTest(cost=cost, bid=bid):
                    position["avg_cost"] = str(cost)
                    book = replace(CARRY_BOOK, bid=bid, ask=bid + 0.001)
                    self.assertEqual(self.runner.exit_due(
                        SYMBOL, position, CARRY_CONTRACT, book, signal, NOW), expected)

    # Narrow only the test threshold to isolate crash gating at eligible entry asks.
    @patch.object(bot, "CARRY_CRASH_DROP", 0.010)
    def test_carry_six_hour_crash_filter_blocks_falling_knife(self):
        self.no_floor()
        self.api.account.update(equity="100000", cash="100000", buying_power="100000")
        entry = replace(CARRY_BOOK, bid=0.984, ask=0.985)
        self.add_candidate(book=entry)
        self.store.data["history"][SYMBOL] = [*points(entry.mid), [NOW - 3600, 0.998]]
        self.assertEqual(self.cycle(entry), "hold")
        self.assertFalse(self.api.orders)
        self.store.data["carry_highs"][SYMBOL] = []  # Separate window: only an older high was observed.
        self.store.data["history"][SYMBOL] = [*points(entry.mid), [NOW - 21601, 0.998]]
        self.assertEqual(self.cycle(entry), "carry_buy")  # An older fall is outside the six-hour gate.

    def test_stability_gates_carry_and_near_floor_budgets_and_replays(self):
        self.add_candidate()
        calm = points(CARRY_BOOK.mid)
        unstable = [*calm, [NOW - 8 * 3600, 0.960]]
        books = {"123": CARRY_BOOK}
        for engine, reason, budget in (("carry", "carry", 100), ("floor", "participation", 2.5)):
            with self.subTest(engine=engine), patch.object(bot, "fetch_books", return_value=books):
                order = bot.size_order(INSTRUMENT, CARRY_BOOK, "buy", budget)
                order["client_order_id"] = "mf1.1234abcd.100"
                pending = {"payload": order, "created": NOW, "reason": reason, "attempted": True}
                self.store.data["history"][SYMBOL] = calm
                self.assertGreater(self.runner.buy_budget(SYMBOL, engine, {}, {}, books, 1000, 1000, NOW), 0)
                self.assertTrue(self.runner.safe_to_replay(pending))
                self.store.data["history"][SYMBOL] = unstable
                self.assertEqual(self.runner.buy_budget(SYMBOL, engine, {}, {}, books, 1000, 1000, NOW), 0.0)
                self.assertFalse(self.runner.safe_to_replay(pending))

    def test_stopped_event_blocks_pending_carry_buy_replay_after_restart(self):
        self.add_candidate()
        order = bot.size_order(INSTRUMENT, CARRY_BOOK, "buy", 100)
        order["client_order_id"] = "mf1.1234abcd.100"
        self.store.data.update(pending={"payload": order, "created": NOW, "reason": "carry", "attempted": True},
                               contracts={SYMBOL: bot.asdict(CARRY_CONTRACT)},
                               stopped_carry_events={"event-a": NOW - 600})
        self.store.save()
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner = bot.Bot(self.api, self.store, "1234abcd")
        self.assertEqual(self.cycle(CARRY_BOOK), "reconciled")
        self.assertIn("pending", self.store.data)  # Ambiguous POST remains quarantined, never replayed.
        self.assertFalse(self.api.orders)
        self.assertEqual(self.store.data["stopped_carry_events"], {"event-a": NOW - 600})
        self.store.data["pending"]["attempted"] = False
        self.assertEqual(self.cycle(CARRY_BOOK), "reconciled")
        self.assertNotIn("pending", self.store.data)  # Provably unsent intent can be discarded.
        self.assertEqual(json.loads(self.store.path.read_text())["stopped_carry_events"], {"event-a": NOW - 600})
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_carry_explicit_no_symbol_and_outside_fills_pause(self):
        self.no_floor()
        symbol = "EXPLICIT_NO.POLYMARKET"
        self.add_candidate(symbol, event="other", token="456")
        self.runner.symbols = [symbol]
        self.runner.carry_picks.clear()
        self.store.data["outside_fills"] = 1
        self.assertEqual(self.run_books({"456": CARRY_BOOK}), "risk_paused")
        self.assertFalse(self.api.orders)
        self.store.data["outside_fills"] = 0
        self.assertEqual(self.run_books({"456": CARRY_BOOK}), "carry_buy")
        self.assertEqual(self.api.orders[0]["symbol"], symbol)

    def test_carry_timeout_preserves_engine_and_reconciles_without_duplicate(self):
        self.no_floor()
        self.add_candidate()
        self.api.timeout_after_accept = True
        self.cycle(CARRY_BOOK)
        self.assertIn("pending", self.store.data)
        self.assertEqual(json.loads(self.store.path.read_text())["pos_engine"][SYMBOL], "carry")
        self.assertEqual(self.cycle(CARRY_BOOK), "reconciled")
        self.assertNotIn("pending", self.store.data)
        self.assertEqual(sum(m == "POST" for _, m, _ in self.api.calls), 1)

    # Narrow only the test threshold so entry-floor rejection cannot mask the crash gate.
    @patch.object(bot, "CARRY_CRASH_DROP", 0.010)
    def test_carry_replay_rechecks_tail_event_and_crash(self):
        self.add_candidate()
        self.api.account.update(equity="100000", cash="100000", buying_power="100000")
        order = bot.size_order(INSTRUMENT, CARRY_BOOK, "buy", 100)
        order["client_order_id"] = "mf1.1234abcd.100"
        pending = {"payload": order, "created": NOW, "reason": "carry", "attempted": True}
        with patch.object(bot, "fetch_books", return_value={"123": CARRY_BOOK}):
            self.assertTrue(self.runner.safe_to_replay(pending))
            self.store.data["history"][SYMBOL].append([NOW - 1800, 0.9999])
            fallen = replace(CARRY_BOOK, bid=0.984, ask=0.985)
            with patch.object(bot, "fetch_books", return_value={"123": fallen}):
                self.assertFalse(self.runner.safe_to_replay(pending))
        other = "OTHER_NO.POLYMARKET"
        self.add_candidate(other, token="456")
        self.hold_position(other)
        with patch.object(bot, "fetch_books", return_value={"123": CARRY_BOOK, "456": CARRY_BOOK}):
            self.assertFalse(self.runner.safe_to_replay(pending))

    def test_discovery_both_engines_and_120_book_limit_plus_held_explicit(self):
        contracts = {}
        for i in range(122):
            s = f"MARKET_{i}_{'YES' if i % 2 else 'NO'}.POLYMARKET"
            contracts[s] = replace(CARRY_CONTRACT if i % 2 else CONTRACT,
                                   symbol=s, token=str(i), volume=10000 - i, event=str(i))
        self.api.instruments = {s: {**INSTRUMENT, "symbol": s} for s in contracts}
        held, explicit = list(contracts)[-2:]
        self.runner.symbols = [explicit]
        def fetch(tokens):
            self.assertEqual(set(tokens), {str(i) for i in range(122)})
            return {t: CARRY_BOOK if int(t) % 2 else BOOK for t in tokens}
        with patch.object(bot, "find_contracts", return_value=contracts) as find, \
                patch.object(bot, "fetch_books", side_effect=fetch):
            self.runner.discover([held])
        self.assertIn(explicit, find.call_args.args[0])
        self.assertEqual(len(self.runner.carry_picks), 28)
        self.assertEqual(len(self.runner.picks), 8)
        self.assertTrue(all(s.endswith("_NO.POLYMARKET") for s in self.runner.picks))

    @patch.object(bot, "ENABLE_MEAN_REVERSION", True)
    def test_two_mr_positions_allowed_alongside_carry_but_not_third(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        second = "MR_SECOND_NO.POLYMARKET"
        self.add_candidate(second, carry=False, event="mr-second", token="456")
        third = "MR_THIRD_YES.POLYMARKET"
        self.add_candidate(third, carry=False, event="mr-third", token="789")
        fourth = "MR_FOURTH_YES.POLYMARKET"
        self.add_candidate(fourth, carry=False, event="mr-fourth", token="012")
        self.store.data["history"].update({s: points(0.5) for s in (second, third, fourth)})
        dip = replace(BOOK, bid=0.454, ask=0.456)
        books = {"123": CARRY_BOOK, "456": dip, "789": dip, "012": dip}
        self.assertEqual(self.run_books(books), "order_attempt")
        self.assertEqual(self.api.orders[0]["symbol"], second)
        self.api.orders[0]["status"] = "filled"
        self.hold_position(second, qty=self.api.orders[0]["qty"], cost="0.457", engine="mr")
        self.assertEqual(self.run_books(books), "order_attempt")
        self.assertEqual(self.api.orders[1]["symbol"], third)
        self.api.orders[1]["status"] = "filled"
        self.hold_position(third, qty=self.api.orders[1]["qty"], cost="0.457", engine="mr")
        self.assertEqual(self.run_books(books), "hold")
        self.assertEqual(len(self.api.orders), 2)

    @patch.object(bot, "ENABLE_MEAN_REVERSION", True)
    def test_mr_exposure_cap_and_cross_engine_event_diversification(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        other = "OTHER_NO.POLYMARKET"
        self.add_candidate(other, carry=False, token="456")
        self.store.data["history"][other] = points(0.5)
        dip = replace(BOOK, bid=0.454, ask=0.456)
        books = {"123": CARRY_BOOK, "456": dip}
        self.assertEqual(self.run_books(books), "hold")  # Same event as the carry hold.
        self.assertFalse(self.api.orders)
        self.runner.contracts[SYMBOL] = replace(CONTRACT, event="unrelated")
        self.store.data["pos_engine"][SYMBOL] = "mr"
        self.api.position_items[0].update(qty="610", avg_cost="0.5")
        self.store.data["last_order"] = {SYMBOL: NOW}
        self.assertEqual(self.run_books({"123": BOOK, "456": dip}), "hold")
        self.assertFalse(self.api.orders)  # Existing MR value already exceeds 30%.

    def test_exit_pass_precedes_other_engine_entries(self):
        self.no_floor()
        self.add_candidate()
        self.hold_position()
        other = "OTHER_YES.POLYMARKET"
        self.add_candidate(other, event="other", token="456")
        self.runner.carry_picks = [other, SYMBOL]
        self.assertEqual(self.run_books({"123": replace(CARRY_BOOK, bid=0.960, ask=0.961),
                                         "456": CARRY_BOOK}), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual((self.api.orders[0]["symbol"], self.api.orders[0]["side"]), (SYMBOL, "sell"))

    def test_low_fee_floor_prefers_near_certainty_without_micro_carry(self):
        # Carry allocation is below $50, but floor probes retain their original $1 minimum.
        self.api.account.update(equity="499", cash="499", buying_power="499")
        self.add_candidate()
        self.assertEqual(self.cycle(CARRY_BOOK), "order_attempt")
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "floor")
        order = self.api.orders[0]
        self.assertEqual(Decimal(order["limit_price"]), Decimal("0.998"))
        self.assertLessEqual(float(order["qty"]) * float(order["limit_price"]), 499 * 0.0025)
        self.assertEqual(self.store.data["floor_attempts"], 1)

    def test_floor_chooses_lowest_fee_mr_contract(self):
        no = "CHEAPER_NO.POLYMARKET"
        cheap = replace(BOOK, bid=0.849, ask=0.851)
        self.add_candidate(no, carry=False, event="cheap", token="456", book=cheap)
        self.assertEqual(self.run_books({"123": BOOK, "456": cheap}), "order_attempt")
        self.assertEqual(self.api.orders[0]["symbol"], no)
        self.assertEqual(self.store.data["pos_engine"][no], "floor")

    @patch.object(bot, "ENABLE_MEAN_REVERSION", True)
    def test_existing_floor_position_blocks_second_floor_not_mr_signal(self):
        self.hold_position(qty="5", cost="0.5", engine="floor")
        self.store.data["floor_positions"] = {SYMBOL: NOW - 600}
        other = "OTHER_NO.POLYMARKET"
        self.add_candidate(other, carry=False, event="other", token="456")
        self.assertEqual(self.run_books({"123": BOOK, "456": BOOK}), "hold")
        self.assertFalse(self.api.orders)
        dip = replace(BOOK, bid=0.454, ask=0.456)
        self.store.data["history"][other] = points(0.5)
        self.assertEqual(self.run_books({"123": BOOK, "456": dip}), "order_attempt")
        self.assertEqual(self.store.data["pos_engine"][other], "mr")

    def test_carry_order_open_blocks_second_buy_until_confirmed_closed(self):
        self.no_floor()
        self.add_candidate()
        other = "OTHER_NO.POLYMARKET"
        self.add_candidate(other, event="other", token="456")
        books = {"123": CARRY_BOOK, "456": CARRY_BOOK}
        self.assertEqual(self.run_books(books), "carry_buy")
        self.assertEqual(self.run_books(books), "hold")
        self.assertEqual(len(self.api.orders), 1)
        self.assertTrue(self.api.orders[0]["cancel_requested"])
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "carry")

    def test_carry_replay_after_restart_uses_cached_contracts(self):
        self.no_floor()
        self.add_candidate()
        order = bot.size_order(INSTRUMENT, CARRY_BOOK, "buy", 100)
        order["client_order_id"] = "mf1.1234abcd.100"
        self.store.data.update(pending={"payload": order, "created": NOW, "reason": "carry", "attempted": True},
                               contracts={SYMBOL: bot.asdict(CARRY_CONTRACT)}, pos_engine={SYMBOL: "carry"})
        self.store.save()
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner = bot.Bot(self.api, self.store, "1234abcd")
        self.assertEqual(self.cycle(CARRY_BOOK), "reconciled")
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual(self.api.orders[0]["client_order_id"], order["client_order_id"])
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "carry")

    def test_carry_replay_quarantines_exhausted_tail_or_insufficient_depth(self):
        self.no_floor()
        self.add_candidate()
        order = bot.size_order(INSTRUMENT, CARRY_BOOK, "buy", 100)
        order["client_order_id"] = "mf1.1234abcd.100"
        self.store.data["pending"] = {"payload": order, "created": NOW, "reason": "carry", "attempted": True}
        self.assertEqual(self.cycle(replace(CARRY_BOOK, ask_qty=100)), "reconciled")
        self.assertIn("pending", self.store.data)
        self.assertFalse(self.api.orders)
        other = "OTHER_NO.POLYMARKET"
        low = replace(CARRY_BOOK, bid=0.939, ask=0.940)
        self.add_candidate(other, event="other", token="456", book=low)
        self.hold_position(other, qty="107", cost="0.94")
        self.assertEqual(self.run_books({"123": CARRY_BOOK, "456": low}), "reconciled")
        self.assertIn("pending", self.store.data)
        self.assertFalse(self.api.orders)

    # Narrow only the test threshold to exercise retained highs at eligible asks.
    @patch.object(bot, "CARRY_CRASH_DROP", 0.010)
    def test_carry_intrabucket_high_survives_history_update_and_restart(self):
        self.no_floor()
        self.api.account.update(equity="100000", cash="100000", buying_power="100000")
        fallen = replace(CARRY_BOOK, bid=0.984, ask=0.985)
        self.add_candidate(book=fallen)
        self.store.data["history"][SYMBOL].append([NOW - 30, 0.999])
        self.assertEqual(self.cycle(fallen), "hold")
        self.assertFalse(self.api.orders)
        self.assertNotIn([NOW - 30, 0.999], self.store.data["history"][SYMBOL])
        self.assertIn([NOW - 30, 0.999], self.store.data["carry_highs"][SYMBOL])
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner.store = self.store
        self.assertEqual(self.cycle(fallen), "hold")
        self.assertFalse(self.api.orders)

    def test_carry_intrabucket_dip_survives_twelve_hours_and_restart(self):
        self.no_floor()
        self.add_candidate()
        dip = [NOW - 30, 0.960]
        self.store.data["history"][SYMBOL].append(dip)
        self.assertEqual(self.cycle(CARRY_BOOK), "hold")
        self.assertNotIn(dip, self.store.data["history"][SYMBOL])
        self.assertIn(dip, self.store.data["carry_highs"][SYMBOL])
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner.store = self.store
        later = NOW + 12 * 3600 - 30
        self.runner.next_discovery = later + 10000
        with patch.object(bot.time, "time", return_value=later), patch.object(bot, "fetch_history", return_value=[]):
            self.assertEqual(self.cycle(replace(CARRY_BOOK, observed=later)), "hold")
        self.assertIn(dip, self.store.data["carry_highs"][SYMBOL])
        self.assertFalse(self.api.orders)
        with patch.object(bot.time, "time", return_value=later + 1), patch.object(bot, "fetch_history", return_value=[]):
            self.assertEqual(self.cycle(replace(CARRY_BOOK, observed=later + 1)), "carry_buy")
        self.assertNotIn(dip, self.store.data["carry_highs"][SYMBOL])

    def test_carry_executable_limit_also_clears_price_and_yield_floor(self):
        self.no_floor()
        book = replace(CARRY_BOOK, bid=0.997, ask=0.998)
        self.add_candidate(book=book)
        fine = {**INSTRUMENT, "price_increment": "0.0001"}
        self.runner.instruments[SYMBOL] = fine
        self.api.instruments[SYMBOL] = fine
        self.assertTrue(bot.carry_eligible(CARRY_CONTRACT, book, NOW))
        order = bot.size_order(fine, book, "buy", 100)
        self.assertEqual(Decimal(order["limit_price"]), Decimal("0.999"))
        self.assertLess(bot.carry_net_yield(float(order["limit_price"])), bot.CARRY_MIN_NET_YIELD)
        self.assertEqual(self.cycle(book), "hold")
        self.assertFalse(self.api.orders)
        order["client_order_id"] = "mf1.1234abcd.100"
        pending = {"payload": order, "created": NOW, "reason": "carry", "attempted": True}
        with patch.object(bot, "fetch_books", return_value={"123": book}):
            self.assertFalse(self.runner.safe_to_replay(pending))

    def test_absent_pending_buy_cannot_precede_carry_stop_exit(self):
        self.no_floor()
        self.add_candidate()
        other = "STOPPED_NO.POLYMARKET"
        self.add_candidate(other, event="stopped", token="456")
        self.hold_position(other)
        order = bot.size_order(INSTRUMENT, CARRY_BOOK, "buy", 100)
        order["client_order_id"] = "mf1.1234abcd.100"
        self.store.data["pending"] = {"payload": order, "created": NOW, "reason": "carry", "attempted": True}
        books = {"123": CARRY_BOOK, "456": replace(CARRY_BOOK, bid=0.960, ask=0.961)}
        self.assertEqual(self.run_books(books), "reconciled")
        self.assertIn("pending", self.store.data)  # Ambiguous intent is quarantined, not silently replaced.
        self.assertFalse(self.api.orders)

    def test_disabled_mr_buy_replay_quarantines_or_discards_after_restart(self):
        self.assertIs(bot.ENABLE_MEAN_REVERSION, False)
        self.no_floor()
        dip = replace(BOOK, bid=0.454, ask=0.456)
        self.assertTrue(bot.compute_signal(points(), dip, NOW).buy)
        order = bot.size_order(INSTRUMENT, dip, "buy", 40)
        order["client_order_id"] = "mf1.1234abcd.100"
        pending = {"payload": order, "created": NOW, "reason": "mean_reversion", "attempted": True}
        with patch.object(bot, "ENABLE_MEAN_REVERSION", True), \
                patch.object(bot, "fetch_books", return_value={"123": dip}):
            self.assertTrue(self.runner.safe_to_replay(pending))
        self.store.data.update(pending=pending, contracts={SYMBOL: bot.asdict(CONTRACT)})
        self.store.save()
        self.store.lock.close()
        self.store = bot.Store(self.store.path)
        self.runner = bot.Bot(self.api, self.store, "1234abcd")
        self.assertEqual(self.cycle(dip), "reconciled")
        self.assertEqual(self.store.data["pending"], pending)
        self.assertFalse(self.api.orders)
        self.store.data["pending"]["attempted"] = False
        self.assertEqual(self.cycle(dip), "reconciled")
        self.assertNotIn("pending", self.store.data)
        self.assertFalse(any(m == "POST" for _, m, _ in self.api.calls))

    def test_disabled_mr_reconciles_already_accepted_buy_without_resending(self):
        self.assertIs(bot.ENABLE_MEAN_REVERSION, False)
        self.no_floor()
        dip = replace(BOOK, bid=0.454, ask=0.456)
        self.api.timeout_after_accept = True
        with patch.object(bot, "ENABLE_MEAN_REVERSION", True):
            self.assertEqual(self.cycle(dip), "order_attempt")
        self.assertEqual(len(self.api.orders), 1)
        self.assertIn("pending", self.store.data)
        self.assertEqual(self.cycle(dip), "reconciled")
        self.assertNotIn("pending", self.store.data)
        self.assertEqual(self.store.data["pos_engine"][SYMBOL], "mr")
        self.assertEqual(sum(m == "POST" for _, m, _ in self.api.calls), 1)

    @patch.object(bot, "ENABLE_MEAN_REVERSION", True)
    def test_mr_replay_rechecks_fresh_signal_and_crash_bound(self):
        self.no_floor()
        dip = replace(BOOK, bid=0.454, ask=0.456)
        order = bot.size_order(INSTRUMENT, dip, "buy", 40)
        order["client_order_id"] = "mf1.1234abcd.100"
        pending = {"payload": order, "created": NOW, "reason": "mean_reversion", "attempted": True}
        with patch.object(bot, "fetch_books", return_value={"123": dip}):
            self.assertTrue(self.runner.safe_to_replay(pending))
        with patch.object(bot, "fetch_books", return_value={"123": replace(BOOK, bid=0.399, ask=0.401)}):
            self.assertFalse(self.runner.safe_to_replay(pending))

    def test_sell_replay_rechecks_fresh_depth_and_book(self):
        self.hold_position(qty="10", cost="0.5", engine="mr")
        self.pending("sell")
        pending = self.store.data["pending"]
        with patch.object(bot, "fetch_books", return_value={"123": BOOK}):
            self.assertTrue(self.runner.safe_to_replay(pending))
        for books in ({}, {"123": replace(BOOK, bid_qty=1)}, {"123": replace(BOOK, observed=NOW - 301)}):
            with self.subTest(books=books), patch.object(bot, "fetch_books", return_value=books):
                self.assertFalse(self.runner.safe_to_replay(pending))

    def test_delayed_floor_fill_keeps_actual_open_time_exit(self):
        self.no_floor()
        p = self.hold_position(qty="5", cost="0.5", engine="floor")
        p["opened_at"] = bot.datetime.fromtimestamp(NOW - 2000, bot.timezone.utc).isoformat()
        self.store.data["floor_positions"] = {SYMBOL: NOW - 2200}
        self.assertEqual(self.cycle(), "order_attempt")
        self.assertEqual(self.api.orders[0]["side"], "sell")
        self.assertEqual(self.store.data["floor_positions"][SYMBOL], NOW - 2000)

    def test_carry_entries_respect_exclusive_race_window(self):
        self.add_candidate()
        for now in (bot.RACE_START - 1, bot.RACE_END, bot.RACE_END + 1):
            with self.subTest(now=now), patch.object(bot.time, "time", return_value=now):
                self.assertEqual(self.cycle(replace(CARRY_BOOK, observed=now)), "outside_race_window")
        self.assertFalse(self.api.orders)


if __name__ == "__main__":
    unittest.main()
