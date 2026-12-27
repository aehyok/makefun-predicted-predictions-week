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


def points(price=0.5):
    return [[NOW - i * 900, price + (0.001 if i % 2 else -0.001)] for i in range(24, 0, -1)]


class FakeAPI:
    def __init__(self):
        self.base = "https://offline.invalid"
        self.orders = []
        self.calls = []
        self.fills = []
        self.position_items = []
        self.refuse = False
        self.timeout_after_accept = False
        self.account = {"agent_id": "offline-agent", "equity": "1000", "cash": "1000", "buying_power": "1000"}

    def pages(self, path, **kwargs):
        if path.startswith("/v1/fills"):
            after = int(path.rsplit("after=", 1)[1])
            return [f for f in self.fills if f["seq"] > after]
        if path.startswith("/v1/orders"):
            return [o for o in self.orders if o["status"] in {"accepted", "partially_filled"}]
        return [dict(INSTRUMENT)]

    def call(self, path, method="GET", payload=None):
        self.calls.append((path, method, payload))
        if path == "/v1/account":
            return dict(self.account)
        if path == "/v1/positions":
            return {"items": self.position_items}
        if path.startswith("/v1/instruments/"):
            return dict(INSTRUMENT)
        if path.startswith("/v1/orders?"):
            cid = path.split("client_order_id=")[-1]
            return {"items": [o for o in self.orders if o["client_order_id"] == cid], "has_more": False}
        if path == "/v1/orders" and method == "POST":
            assert payload is not None
            if self.refuse:
                raise bot.APIError(422)
            if not any(o["client_order_id"] == payload["client_order_id"] for o in self.orders):
                self.orders.append({**payload, "id": "ord_local", "status": "accepted",
                                    "filled_qty": "0", "accepted_at": "2026-12-26T23:47:00Z"})
            if self.timeout_after_accept:
                self.timeout_after_accept = False
                raise TimeoutError()
            return {"order": self.orders[-1]}
        if path.startswith("/v1/orders/"):
            order = self.orders[0]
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
        dip = replace(BOOK, bid=0.469, ask=0.471)
        self.assertTrue(bot.compute_signal(points(), dip, NOW).buy)
        self.assertTrue(bot.compute_signal(points(), BOOK, NOW).exit)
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

    def tearDown(self):
        self.clock.stop()
        self.quiet.__exit__(None, None, None)
        self.store.lock.close()
        self.temp.cleanup()

    def cycle(self, book=BOOK):
        with patch.object(bot, "fetch_books", return_value={"123": book}):
            return self.runner.run_step()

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


if __name__ == "__main__":
    unittest.main()
