"""Paper-only race bot. Stdlib; the root main.py is the unrelated offline copier.

CT_API_KEY is read only by main(), never persisted or logged. Public data helpers
and pure signal/sizing functions can be imported safely without credentials.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

USER_AGENT = "makefun-predictions-mean-reversion/1"
RACE_START = datetime(2026, 12, 26, 23, 47, tzinfo=timezone.utc).timestamp()
RACE_END = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()
SYMBOL_RE = re.compile(r"^[A-Z0-9_]+_(YES|NO)\.POLYMARKET$")
TAG_RE = re.compile(r"^mf1\.[0-9a-fA-F]{8}\.[0-9]+$")
BUCKET = 900
TARGET_FILLS = 12
MAX_FLOOR_ATTEMPTS = 24
MAX_SPREAD = 0.015
MAX_REL_SPREAD = 0.05
PREDICTION_FEE_RATE = 0.05
ENABLE_MEAN_REVERSION = False
CARRY_MIN_ASK = 0.985
CARRY_MAX_ASK = 0.999
CARRY_MIN_BID = 0.920
CARRY_MIN_NET_YIELD = 0.0015
CARRY_MIN_VOLUME = 5000.0
CARRY_MAX_REL_SPREAD = 0.02
CARRY_TIER1_CAP = 0.10
CARRY_TIER2_CAP = 0.07
CARRY_TIER3_CAP = 0.025
CARRY_TOTAL_CAP = 0.99
CARRY_TAIL_BUDGET = 0.006
CARRY_STOP_MULT = 0.80
CARRY_MIN_ORDER_USD = 50.0
CARRY_CRASH_DROP = 0.025
CARRY_STABILITY_SEC = 12 * 3600
CARRY_MAX_12H_RANGE = 0.030
CARRY_MAX_PICKS = 28
CARRY_RES_BUFFER_BEFORE_END = 6 * 3600
CARRY_MIN_TIME_TO_END = 1800
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"


def log(event: str, **fields: Any) -> None:
    # Only call with selected, non-secret fields; never raw HTTP responses/errors.
    print(json.dumps({"utc": datetime.now(timezone.utc).isoformat(), "event": event,
                      **fields}, separators=(",", ":"), allow_nan=False), flush=True)


def number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def timestamp(value: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo else 0.0
    except (ValueError, TypeError):
        return 0.0


class APIError(Exception):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward Authorization to a redirected host.


def request_json(url: str, *, key: str = "", method: str = "GET",
                 payload: dict | None = None) -> Any:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, allow_nan=False).encode()
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with build_opener(NoRedirect()).open(req, timeout=15) as response:
            return json.load(response)
    except HTTPError as exc:
        # Bodies may contain sensitive server diagnostics. Deliberately discard.
        exc.close()
        raise APIError(exc.code) from None


def fetch_json(url: str) -> Any:
    return request_json(url)


@dataclass
class API:
    base: str
    key: str = field(repr=False)

    def call(self, path: str, method: str = "GET", payload: dict | None = None) -> Any:
        return request_json(self.base.rstrip("/") + path, key=self.key,
                            method=method, payload=payload)

    def pages(self, path: str, *, instruments: bool = False) -> list[dict]:
        items: list[dict] = []
        seen: set[str] = set()
        for _ in range(200):
            doc = self.call(path)
            items.extend(doc["items"])
            if not doc["has_more"]:
                return items
            cursor = str(doc.get("next_cursor", ""))
            if not cursor or cursor in seen:
                raise RuntimeError("Non-advancing pagination")
            seen.add(cursor)
            base = path.split("&cursor=")[0] if instruments else path.split("&after=")[0]
            path = base + ("&cursor=" if instruments else "&after=") + quote(cursor, safe="")
        raise RuntimeError("Pagination safety limit")


@dataclass(frozen=True)
class Contract:
    symbol: str
    token: str
    volume: float
    ends_at: float
    event: str


@dataclass(frozen=True)
class Book:
    bid: float
    ask: float
    bid_qty: float
    ask_qty: float
    tick: float
    observed: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> float:
        return self.ask - self.bid


def contract_symbol(slug: str, side: str, token: str) -> str:
    # Preserve the starter's exact predicted.gg symbol mapping, including truncation.
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def array(value: Any) -> list:
    result = json.loads(value) if isinstance(value, str) else value
    return result if isinstance(result, list) else []


def market_contracts(markets: list[dict]) -> dict[str, Contract]:
    found: dict[str, Contract] = {}
    for m in markets:
        try:
            if (not m.get("active") or m.get("closed") or not m.get("acceptingOrders")
                    or not m.get("enableOrderBook")
                    or str(m.get("umaResolutionStatus") or "").lower() in {"proposed", "disputed", "resolved"}):
                continue
            outcomes = [str(x).lower() for x in array(m.get("outcomes"))]
            tokens = array(m.get("positionIds") if m.get("version") == "v2" else m.get("clobTokenIds"))
            # Team-v-team markets are not automatically YES/NO: do not mislabel tokens.
            if len(tokens) != 2 or outcomes != ["yes", "no"] or not m.get("slug"):
                continue
            events = m.get("events") or []
            event = str(events[0]["id"]) if events else str(m.get("conditionId") or m["slug"])
            for side, raw_token in zip(("YES", "NO"), tokens):
                token = str(raw_token)
                symbol = contract_symbol(m["slug"], side, token)
                found[symbol] = Contract(symbol, token, number(m.get("volume24hr")),
                                         timestamp(m.get("endDate")), event)
        except (ValueError, TypeError, KeyError, IndexError):
            continue
    return found


def find_contracts(symbols: list[str] | None = None) -> dict[str, Contract]:
    wanted = set(symbols) if symbols is not None else None
    found: dict[str, Contract] = {}
    for offset in range(0, 500, 100):
        markets = fetch_json(GAMMA + "/markets?active=true&closed=false&order=volume24hr"
                             f"&ascending=false&limit=100&offset={offset}")
        for symbol, contract in market_contracts(markets).items():
            if wanted is None or symbol in wanted:
                found[symbol] = contract
        if len(markets) < 100 or (wanted is not None and wanted <= found.keys()):
            break
    return found


def parse_book(doc: dict, now: float) -> Book | None:
    bids = [(number(x.get("price")), number(x.get("size"))) for x in doc.get("bids", [])]
    asks = [(number(x.get("price")), number(x.get("size"))) for x in doc.get("asks", [])]
    bids = [(p, q) for p, q in bids if 0 < p < 1 and q > 0]
    asks = [(p, q) for p, q in asks if 0 < p < 1 and q > 0]
    if not bids or not asks:
        return None
    bid, ask = max(p for p, _ in bids), min(p for p, _ in asks)
    tick = number(doc.get("tick_size"))
    observed = number(doc.get("timestamp")) / 1000
    if not (bid < ask and 0 < tick < 1 and -30 <= now - observed <= 300):
        return None
    return Book(bid, ask, sum(q for p, q in bids if p == bid),
                sum(q for p, q in asks if p == ask), tick, observed)


def fetch_books(tokens: list[str]) -> dict[str, Book]:
    # Individual public GETs isolate missing/retired tokens; no trading endpoint.
    def one(token: str) -> tuple[str, Book | None]:
        try:
            doc = fetch_json(CLOB + "/book?" + urlencode({"token_id": token}))
            return token, parse_book(doc, time.time()) if str(doc.get("asset_id")) == token else None
        except Exception:
            return token, None
    with ThreadPoolExecutor(max_workers=6) as pool:
        return {t: b for t, b in pool.map(one, dict.fromkeys(tokens)) if b is not None}


def liquid(book: Book, *, entry: bool = True) -> bool:
    return (book.spread <= MAX_SPREAD + 1e-9
            and book.spread / book.mid <= MAX_REL_SPREAD
            and (not entry or 0.10 <= book.mid <= 0.90))


def prediction_fee_per_share(price: float) -> float:
    return PREDICTION_FEE_RATE * price * (1.0 - price) if 0.0 < price < 1.0 else 0.0


def carry_net_yield(ask: float) -> float:
    fee = prediction_fee_per_share(ask)
    cost = ask + fee
    return (1.0 - cost) / cost if 0.0 < cost < 1.0 else -1.0


def carry_tier_cap(ask: float) -> float:
    if not CARRY_MIN_ASK <= ask <= CARRY_MAX_ASK:
        return 0.0
    return CARRY_TIER1_CAP if ask >= 0.996 else CARRY_TIER2_CAP


def carry_eligible(contract: Contract, book: Book, now: float) -> bool:
    return (now + CARRY_MIN_TIME_TO_END < contract.ends_at <= RACE_END - CARRY_RES_BUFFER_BEFORE_END
            and contract.volume >= CARRY_MIN_VOLUME
            and CARRY_MIN_ASK <= book.ask <= CARRY_MAX_ASK and book.bid >= CARRY_MIN_BID
            and book.spread <= MAX_SPREAD + 1e-9
            and book.spread / book.mid <= CARRY_MAX_REL_SPREAD
            and book.ask_qty * book.ask >= CARRY_MIN_ORDER_USD
            and carry_net_yield(book.ask) >= CARRY_MIN_NET_YIELD)


def carry_falling(points: list[list[float]], book: Book, now: float) -> bool:
    recent6 = [p for t, p in points if now - 21600 <= t <= now]
    if recent6 and book.mid < max(recent6) - CARRY_CRASH_DROP:
        return True
    recent12 = [p for t, p in points if now - CARRY_STABILITY_SEC <= t <= now]
    if recent12 and ((max(recent12) - min(recent12)) > CARRY_MAX_12H_RANGE
                     or min(recent12) < book.mid - CARRY_MAX_12H_RANGE):
        return True
    return False


def history_points(doc: dict, now: float) -> list[list[float]]:
    points: dict[int, list[float]] = {}
    for row in doc.get("history", doc.get("data", [])):
        t = number(row.get("t", row.get("timestamp")))
        p = number(row.get("p", row.get("price")))
        if now - 86400 <= t <= now and 0 < p < 1:
            points[int(t // BUCKET)] = [t, p]
    return [points[k] for k in sorted(points)]


def fetch_history(token: str) -> list[list[float]]:
    # Legacy CLOB history may be retired (410); the public data API replaces it.
    try:
        doc = fetch_json(CLOB + "/prices-history?" + urlencode(
            {"market": token, "interval": "1d", "fidelity": 15}))
    except APIError as exc:
        if exc.status not in {404, 410}:
            raise
        doc = {}
    points = history_points(doc, time.time())
    if not points:
        # Some tokens return HTTP 200 with an empty legacy history after migration.
        doc = fetch_json(DATA + "/v2/prices-history?" + urlencode(
            {"token_id": token, "interval": "1d", "bucket_seconds": 900}))
        points = history_points(doc, time.time())
    return points


@dataclass(frozen=True)
class Signal:
    ready: bool = False
    buy: bool = False
    exit: bool = False
    z: float = 0.0
    mean: float = 0.0


def compute_signal(points: list[list[float]], book: Book, now: float) -> Signal:
    # Only completed 15-minute buckets; today's live tick never enters its own baseline.
    clean = history_points({"history": [{"t": t, "p": p} for t, p in points]}, now)
    prior = [(t, p) for t, p in clean if int(t // BUCKET) < int(now // BUCKET)][-24:]
    if (len(prior) < 16 or now - prior[-1][0] > 2700
            or prior[-1][0] - prior[0][0] < 2 * 3600
            or any(b[0] - a[0] > 2700 for a, b in zip(prior, prior[1:]))):
        return Signal()
    prices = [p for _, p in prior]
    mean = statistics.fmean(prices)
    sigma = max(0.005, statistics.pstdev(prices))
    delta = book.mid - mean
    z = delta / sigma
    rt_fee = 2.0 * prediction_fee_per_share(book.mid)
    hurdle = max(0.015, 2 * (book.spread + 2 * book.tick) + 1.25 * rt_fee, 1.8 * sigma)
    return Signal(True, -0.09 <= delta <= -hurdle,
                  book.mid - prediction_fee_per_share(book.mid) >= mean - 0.15 * sigma, z, mean)


def instrument_ok(item: dict) -> bool:
    return (bool(SYMBOL_RE.fullmatch(str(item.get("symbol", ""))))
            and item.get("asset_class") == "prediction"
            and item.get("instrument_type") == "binary"
            and item.get("resolution_status") == "open"
            and item.get("status") == "active" and item.get("tradable") is True
            and not item.get("close_only") and number(item.get("multiplier")) == 1
            and item.get("quote_currency", "USD") == "USD"
            and number(item.get("leverage_factor"), 1) == 1
            and all(number(item.get(k)) > 0 for k in ("price_increment", "qty_increment", "min_qty")))


def select_contracts(contracts: dict[str, Contract], instruments: dict[str, dict],
                     books: dict[str, Book]) -> list[str]:
    candidates = [c for s, c in contracts.items()
                  if s in instruments and instrument_ok(instruments[s])
                  and c.ends_at > RACE_END + 3600 and c.volume >= 1000
                  and c.token in books and liquid(books[c.token])]
    candidates.sort(key=lambda c: ((books[c.token].spread +
                                   2 * prediction_fee_per_share(books[c.token].mid)) / books[c.token].mid,
                                  -c.volume))
    chosen: list[str] = []
    events: set[str] = set()
    for c in candidates:
        if c.event not in events:
            chosen.append(c.symbol)
            events.add(c.event)
        if len(chosen) == 8:
            break
    return chosen


def select_carry_contracts(contracts: dict[str, Contract], instruments: dict[str, dict],
                           books: dict[str, Book], now: float) -> list[str]:
    candidates = [c for s, c in contracts.items()
                  if s in instruments and instrument_ok(instruments[s])
                  and c.token in books and carry_eligible(c, books[c.token], now)]
    candidates.sort(key=lambda c: (-carry_net_yield(books[c.token].ask) /
                                   (0.002 + (1.0 - books[c.token].ask)), -c.volume))
    chosen: list[str] = []
    events: set[str] = set()
    for c in candidates:
        if c.event not in events:
            chosen.append(c.symbol)
            events.add(c.event)
        if len(chosen) == CARRY_MAX_PICKS:
            break
    return chosen


def decimal_text(value: Decimal) -> str:
    return format(value, "f")


def size_order(instrument: dict, book: Book, side: str, budget: float,
               held: str = "0") -> dict | None:
    """Cash budget includes the crossed limit. Depth-limited, never short, no leverage."""
    if side not in {"buy", "sell"} or not math.isfinite(budget) or budget <= 0:
        return None
    tick = Decimal(str(instrument["price_increment"]))
    touch = Decimal(str(book.ask if side == "buy" else book.bid))
    rounding = ROUND_CEILING if side == "buy" else ROUND_FLOOR
    # Venue increments and public-book ticks need not divide each other.
    crossed = touch + Decimal(str(book.tick)) * (1 if side == "buy" else -1)
    if not tick.is_finite() or tick <= 0:
        return None
    crossed = min(crossed, Decimal("1") - tick) if side == "buy" else max(crossed, tick)
    price = (crossed / tick).to_integral_value(rounding=rounding) * tick
    if not 0 < price < 1:
        return None
    increment = Decimal(str(instrument["qty_increment"]))
    if not increment.is_finite() or increment <= 0:
        return None
    depth = Decimal(str(book.ask_qty if side == "buy" else book.bid_qty)) * Decimal("0.10")
    maximum = min(Decimal(str(budget)) / price, depth)
    if side == "sell":
        maximum = min(maximum, Decimal(held))
    qty = (maximum / increment).to_integral_value(rounding=ROUND_FLOOR) * increment
    if side == "sell" and Decimal(held) <= maximum:
        qty = Decimal(held)  # Exact full close, even if a prior fill left an odd lot.
    if qty <= 0 or (qty < Decimal(str(instrument["min_qty"]))
                    and (side == "buy" or qty != Decimal(held))):
        return None
    if qty * price < Decimal("1") and side == "buy":
        return None
    return {"symbol": instrument["symbol"], "asset_class": "prediction", "side": side,
            "type": "limit", "qty": decimal_text(qty), "limit_price": decimal_text(price),
            "time_in_force": "gtc"}


class Store:
    """Atomic secret-free state, fsynced before network writes. Hold lock for process life."""
    def __init__(self, path: Path):
        self.path = path.expanduser().resolve()
        repo = Path(__file__).resolve().parents[1]
        if self.path.is_relative_to(repo):
            raise ValueError("BOT_STATE_PATH must be outside the repository")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = open(self.path.parent / "predictions-race.lock", "a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}
        if not isinstance(self.data, dict):
            raise ValueError("Invalid state; do not silently reset counters")

    def save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".new")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(self.data, out, allow_nan=False, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, self.path)
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def next_id(self, commit8: str) -> str:
        self.data["seq"] = max(int(self.data.get("seq", 0)) + 1, time.time_ns())
        self.save()
        return f"mf1.{commit8}.{self.data['seq']}"


@dataclass
class Bot:
    api: API
    store: Store
    commit8: str
    symbols: list[str] = field(default_factory=list)
    poll_sec: float = 60
    max_pos_frac: float = 0.04
    contracts: dict[str, Contract] = field(default_factory=dict)
    instruments: dict[str, dict] = field(default_factory=dict)
    picks: list[str] = field(default_factory=list)
    carry_picks: list[str] = field(default_factory=list)
    next_discovery: float = 0
    history_retry: dict[str, float] = field(default_factory=dict)

    @property
    def data(self) -> dict:
        return self.store.data

    def check_identity(self, account: dict) -> None:
        agent = account.get("agent_id")
        if not isinstance(agent, str) or not agent:
            raise RuntimeError("Missing account identity")
        identity = {"version": 1, "agent_id": agent, "base": self.api.base.rstrip("/"),
                    "race": "predicted-predictions-week-01"}
        previous = self.data.get("identity")
        if previous is not None and previous != identity:
            raise RuntimeError("State belongs to another paper account or venue")
        self.data["identity"] = identity
        self.store.save()

    def sync_fills(self) -> None:
        cursor = int(self.data.get("fill_cursor", 0))
        rows = self.api.pages(f"/v1/fills?limit=500&after={cursor}")
        seen = set(self.data.get("fill_ids", []))
        outside = int(self.data.get("outside_fills", 0))
        for row in rows:
            cursor = max(cursor, int(row["seq"]))
            if RACE_START <= timestamp(row.get("filled_at")) <= RACE_END and number(row.get("qty")) > 0:
                if row.get("asset_class") == "prediction" and SYMBOL_RE.fullmatch(str(row.get("symbol", ""))):
                    seen.add(str(row["id"]))
                else:
                    outside += 1
        self.data.update(fill_cursor=cursor, fill_ids=sorted(seen), outside_fills=outside)
        self.store.save()

    def discover(self, held: list[str]) -> None:
        rows = self.api.pages("/v1/instruments?asset_class=prediction&resolution_status=open&limit=500",
                              instruments=True)
        instruments = {i["symbol"]: i for i in rows if instrument_ok(i)}
        contracts = find_contracts(list(dict.fromkeys([*instruments, *held, *self.symbols])))
        cached = self.data.setdefault("contracts", {})
        for symbol in held:
            if symbol not in contracts and symbol in cached:
                contracts[symbol] = Contract(**cached[symbol])
        cached.update({s: asdict(c) for s, c in contracts.items()})
        # Both binary sides and expiry engines share the top-volume public fan-out.
        candidates = sorted((c for c in contracts.values()
                             if c.symbol in instruments), key=lambda c: -c.volume)[:120]
        tokens = [c.token for c in candidates]
        tokens += [contracts[s].token for s in [*held, *self.symbols] if s in contracts]
        books = fetch_books(tokens)
        self.picks = select_contracts(contracts, instruments, books)
        self.carry_picks = select_carry_contracts(contracts, instruments, books, time.time())
        self.contracts, self.instruments = contracts, instruments
        self.next_discovery = time.time() + (900 if self.picks or self.carry_picks or self.symbols else 60)
        log("discovery", matched=len(contracts), selected=len(self.picks), carry_selected=len(self.carry_picks))

    def update_history(self, symbol: str, book: Book, now: float) -> list[list[float]]:
        histories = self.data.setdefault("history", {})
        points = histories.get(symbol, [])
        if (len(points) < 16 or now - points[-1][0] > 2700) and now >= self.history_retry.get(symbol, 0):
            self.history_retry[symbol] = now + 1800
            try:
                points = history_points({"history": [
                    {"t": t, "p": p} for t, p in [*fetch_history(self.contracts[symbol].token), *points]]}, now)
            except Exception as exc:
                log("history_unavailable", symbol=symbol, error=type(exc).__name__)
        # MR keeps bucket closes; retain carry highs and dips for the full 12-hour gate.
        # Keep the existing state key so observations survive upgrades and restarts.
        highs = self.data.setdefault("carry_highs", {})
        observations: dict[float, float] = {}
        for t, p in [*highs.get(symbol, []), *points, [now, book.mid]]:
            if now - CARRY_STABILITY_SEC <= t <= now and 0 < p < 1:
                observations[t] = max(observations[t], p) if t in observations else p
        highs[symbol] = [[t, p] for t, p in sorted(observations.items())]
        points = history_points({"history": [{"t": t, "p": p} for t, p in [*points, [now, book.mid]]]}, now)
        histories[symbol] = points[-96:]
        return points

    def carry_points(self, symbol: str) -> list[list[float]]:
        return [*self.data.get("history", {}).get(symbol, []),
                *self.data.get("carry_highs", {}).get(symbol, [])]

    def exit_due(self, symbol: str, pos: dict, c: Contract, book: Book, sig: Signal, now: float) -> bool:
        if number(pos.get("qty")) <= 0:
            return False
        cost = number(pos.get("avg_cost"))
        engine = self.data.get("pos_engine", {}).get(symbol)
        if engine == "carry":
            return cost > 0 and (book.bid <= cost - max(0.03, CARRY_STOP_MULT * (1.0 - cost))
                                 or (cost >= 0.985 and book.bid < 0.92))
        actual_opened = timestamp(pos.get("opened_at"))
        floor_open = self.data.get("floor_positions", {}).get(symbol)
        if engine == "floor":
            # A delayed fill is still this floor trade, not an unrelated later MR holding.
            floor_open = actual_opened or (floor_open if floor_open is not None else now)
            self.data.setdefault("floor_positions", {})[symbol] = floor_open
        elif floor_open is not None and actual_opened > floor_open + 120:
            self.data["floor_positions"].pop(symbol)
            floor_open = None
        return (sig.exit or now - (actual_opened or now) >= 86400
                or (cost > 0 and book.bid < cost - max(0.04, cost * 0.12))
                or c.ends_at <= RACE_END + 3600
                or (floor_open is not None and now - floor_open >= 1800))

    def buy_budget(self, symbol: str, engine: str, positions: dict[str, dict],
                   values: dict[str, float], books: dict[str, Book],
                   equity: float, cash: float, now: float) -> float:
        """Shared initial-send/replay limits; carry does not consume the MR allocation."""
        c = self.contracts[symbol]
        book = books[c.token]
        labels = self.data.get("pos_engine", {})
        # One binary outcome per event, including across engines. Same-symbol top-ups are allowed.
        if any(s != symbol and self.contracts[s].event == c.event for s in positions):
            return 0.0
        current_val = values.get(symbol, 0.0)
        if engine == "carry":
            if (c.event in self.data.get("stopped_carry_events", {})
                    or not carry_eligible(c, book, now)
                    or carry_falling(self.carry_points(symbol), book, now)
                    or (symbol in positions and labels.get(symbol) != "carry")):
                return 0.0
            carry_values = {s: v for s, v in values.items() if labels.get(s) == "carry"}
            tail_used = 0.0
            for s, value in carry_values.items():
                b = books.get(self.contracts[s].token)
                cost = number(positions[s].get("avg_cost"), b.ask if b else 0.0)
                tail_used += (value / equity) * max(0.001, 1.0 - cost)
            tail_rem = CARRY_TAIL_BUDGET - tail_used
            if tail_rem <= 1e-6:
                return 0.0
            target_w = min(carry_tier_cap(book.ask), tail_rem / max(0.001, 1.0 - book.ask))
            budget = min(equity * target_w - current_val,
                         equity * CARRY_TOTAL_CAP - sum(carry_values.values()),
                         cash * 0.95, equity * 0.249)
            return budget if budget >= CARRY_MIN_ORDER_USD else 0.0
        if symbol in positions and labels.get(symbol) == "carry":
            return 0.0  # Never relabel a resolution hold as a short-horizon trade.
        mr_values = {s: v for s, v in values.items() if labels.get(s) != "carry"}
        if symbol not in mr_values and len(mr_values) >= 2:
            return 0.0
        near_floor = engine == "floor" and book.ask >= 0.99 and carry_eligible(c, book, now)
        if near_floor:
            if carry_falling(self.carry_points(symbol), book, now):
                return 0.0
        elif not (liquid(book) and c.ends_at > RACE_END + 3600 and c.volume >= 1000):
            return 0.0
        event_value = sum(v for s, v in values.items() if self.contracts[s].event == c.event)
        budget = min(equity * self.max_pos_frac - current_val,
                     equity * 0.30 - sum(mr_values.values()),
                     equity * 0.06 - event_value, cash * 0.95, equity * 0.249)
        if engine == "floor":
            if (symbol in positions or any(s != symbol for s in self.data.get("floor_positions", {}))
                    or any(labels.get(s) == "floor" for s in positions)
                    or len(self.data.get("fill_ids", [])) >= TARGET_FILLS):
                return 0.0
            budget = min(budget, equity * 0.0025,
                         equity * 0.04 - number(self.data.get("floor_spent")))
        return max(0.0, budget)

    def reconcile_pending(self) -> bool:
        pending = self.data.get("pending")
        if not pending:
            return False
        payload = pending["payload"]
        cid = payload["client_order_id"]
        doc = self.api.call("/v1/orders?limit=1&client_order_id=" + quote(cid, safe=""))
        if not doc["items"]:
            # A timed-out POST may have succeeded. Retry only the identical durable body.
            if not self.safe_to_replay(pending):
                if pending.get("attempted") is False:
                    # This process has proof that no POST was attempted for this intent.
                    self.data.pop("pending", None)
                    if pending["reason"] == "participation":
                        self.data.get("floor_positions", {}).pop(payload["symbol"], None)
                    self.store.save()
                    log("order_skipped", client_order_id=cid)
                    return True
                log("pending_quarantined", client_order_id=cid)
                return True
            pending["attempted"] = True
            self.store.save()  # A crash from this point onward has an ambiguous outcome.
            log("order_send", client_order_id=cid, symbol=payload["symbol"], side=payload["side"],
                qty=number(payload["qty"]), limit_price=number(payload["limit_price"]))
            try:
                self.api.call("/v1/orders", "POST", payload)
            except APIError as exc:
                if exc.status in {400, 401, 403, 404, 422}:
                    self.data.pop("pending", None)
                    if pending["reason"] == "participation":
                        self.data.get("floor_positions", {}).pop(payload["symbol"], None)
                    self.store.save()
                    log("order_refused", client_order_id=cid, status=exc.status)
                    return True
                raise
            doc = self.api.call("/v1/orders?limit=1&client_order_id=" + quote(cid, safe=""))
        if doc["items"]:
            order = doc["items"][0]
            if (order.get("client_order_id") != cid or order.get("symbol") != payload["symbol"]
                    or order.get("side") != payload["side"] or order.get("asset_class") != "prediction"):
                raise RuntimeError("Order reconciliation mismatch")
            self.data.pop("pending", None)
            self.store.save()
            log("order", client_order_id=cid, symbol=payload["symbol"], side=payload["side"],
                status=order.get("status", "unknown"), filled_qty=number(order.get("filled_qty")))
        return True

    def safe_to_replay(self, pending: dict) -> bool:
        """Recheck even idempotent retries: an old sell must never open a short."""
        now = time.time()
        if not RACE_START <= now < RACE_END or not 0 <= now - pending.get("created", 0) <= 120:
            return False
        payload = pending["payload"]
        symbol = payload["symbol"]
        if (payload.get("asset_class") != "prediction"
                or not TAG_RE.fullmatch(payload["client_order_id"])
                or not payload["client_order_id"].startswith(f"mf1.{self.commit8}.")
                or not SYMBOL_RE.fullmatch(symbol)):
            return False
        account = self.api.call("/v1/account")
        self.check_identity(account)
        positions = self.api.call("/v1/positions")["items"]
        instrument = self.api.call("/v1/instruments/" + quote(symbol, safe=""))
        if not instrument_ok(instrument):
            return False
        price, qty = Decimal(payload["limit_price"]), Decimal(payload["qty"])
        if (price % Decimal(str(instrument["price_increment"])) != 0
                or not 0 < price < 1 or qty <= 0):
            return False
        equity = number(account.get("equity"))
        notional = float(price * qty)
        if equity <= 0 or notional > equity * 0.249:
            return False
        orders = self.api.pages("/v1/orders?status=open&limit=500&after=0")
        if any(o.get("symbol") == symbol for o in orders):
            return False
        held = next((p for p in positions if p["symbol"] == symbol), {})
        if payload["side"] == "sell":
            if held.get("asset_class") != "prediction" or Decimal(str(held.get("qty", "0"))) < qty:
                return False
            c = self.contracts.get(symbol)
            if not c and symbol in self.data.get("contracts", {}):
                c = Contract(**self.data["contracts"][symbol])
            b = fetch_books([c.token]).get(c.token) if c else None
            return (b is not None and -30 <= now - b.observed <= 300 and liquid(b, entry=False)
                    and float(price) <= b.bid and float(qty) <= b.bid_qty * 0.10)
        if (payload["side"] != "buy" or account.get("at_cost") or self.data.get("outside_fills", 0)
                or equity < 0.98 * number(self.data.get("peak_equity"), equity)
                or any(o.get("asset_class") == "prediction" for o in orders)):
            return False
        if any(p.get("asset_class") != "prediction" or not SYMBOL_RE.fullmatch(p["symbol"])
               or number(p.get("qty")) < 0 for p in positions):
            return False
        contracts = {s: Contract(**c) for s, c in self.data.get("contracts", {}).items()}
        contracts.update(self.contracts)
        if symbol not in contracts or any(p["symbol"] not in contracts for p in positions):
            return False
        candidate = contracts[symbol]
        books = fetch_books([contracts[s].token for s in [symbol, *(p["symbol"] for p in positions)]])
        book = books.get(candidate.token)
        if (not book or not -30 <= now - book.observed <= 300
                or float(price) < book.ask or float(qty) > book.ask_qty * 0.10):
            return False
        values: dict[str, float] = {}
        for p in positions:
            c = contracts[p["symbol"]]
            b = books.get(c.token)
            value = number(p["qty"]) * max(number(p.get("avg_cost")), number(p.get("mark_price")), b.mid if b else 1.0)
            values[p["symbol"]] = value
        cash = min(number(account.get("cash")), number(account.get("buying_power")))
        # Cached contracts cover restart recovery before discovery has run.
        self.contracts.update(contracts)
        engine = {"carry": "carry", "participation": "floor"}.get(pending["reason"], "mr")
        if engine == "carry" and (not CARRY_MIN_ASK <= float(price) <= CARRY_MAX_ASK
                                  or carry_net_yield(float(price)) < CARRY_MIN_NET_YIELD):
            return False
        sig = compute_signal(self.data.get("history", {}).get(symbol, []), book, now)
        if engine == "mr" and (not ENABLE_MEAN_REVERSION or not sig.buy):
            return False
        if engine == "floor" and not (book.ask >= 0.99 and carry_eligible(candidate, book, now)):
            if not (sig.ready and sig.z <= 0.5 and book.mid >= sig.mean - 0.08):
                return False
        # Absent pending buys cannot jump ahead of a held position's freshly actionable exit.
        for p in positions:
            c = contracts[p["symbol"]]
            b = books.get(c.token)
            if b and -30 <= now - b.observed <= 300 and liquid(b, entry=False):
                held_sig = compute_signal(self.data.get("history", {}).get(p["symbol"], []), b, now)
                if self.exit_due(p["symbol"], p, c, b, held_sig, now):
                    return False
        # Participation spend is reserved before transmission; do not charge this same intent twice.
        reserved = number(self.data.get("floor_spent"))
        if engine == "floor":
            self.data["floor_spent"] = max(0.0, reserved - notional)
        try:
            limit = self.buy_budget(symbol, engine, {p["symbol"]: p for p in positions},
                                    values, books, equity, cash, now)
        finally:
            if engine == "floor":
                self.data["floor_spent"] = reserved
        if engine == "carry" and notional < CARRY_MIN_ORDER_USD:
            return False
        return notional <= limit + 1e-9

    def clean_orders(self, now: float) -> list[dict]:
        orders = self.api.pages("/v1/orders?status=open&limit=500&after=0")
        for order in orders:
            if (order.get("asset_class") == "prediction"
                    and TAG_RE.fullmatch(str(order.get("client_order_id", "")))
                    and (now >= RACE_END or now - timestamp(order.get("accepted_at")) >= max(120, 2 * self.poll_sec))
                    and not order.get("cancel_requested")):
                order_id = quote(str(order["id"]), safe="")
                try:
                    self.api.call("/v1/orders/" + order_id, "DELETE")
                except APIError as exc:
                    if exc.status not in {404, 409}:
                        raise
                actual = self.api.call("/v1/orders/" + order_id)
                log("cancel_check", symbol=order["symbol"], status=actual.get("status", "unknown"),
                    requested=actual.get("cancel_requested", False))
        # A cancel is asynchronous: keep every original open order blocking this cycle.
        return orders

    def submit(self, payload: dict, reason: str, now: float) -> None:
        if not RACE_START <= time.time() < RACE_END:
            return
        symbol = payload["symbol"]
        fresh = self.api.call("/v1/instruments/" + quote(symbol, safe=""))
        if (not instrument_ok(fresh)
                or Decimal(payload["limit_price"]) % Decimal(str(fresh["price_increment"])) != 0):
            log("instrument_unavailable", symbol=symbol)
            return
        payload["client_order_id"] = self.store.next_id(self.commit8)
        self.data["pending"] = {"payload": payload, "reason": reason, "created": now,
                                "attempted": False}
        self.data.setdefault("last_order", {})[symbol] = now
        if payload["side"] == "buy":
            self.data.setdefault("pos_engine", {})[symbol] = {
                "carry": "carry", "participation": "floor"}.get(reason, "mr")
        if payload["side"] == "sell" and reason == "carry_stop" and symbol in self.contracts:
            # Persist with the intent before any POST; retries/refusals never clear this block.
            self.data.setdefault("stopped_carry_events", {})[self.contracts[symbol].event] = now
        if reason == "participation":
            self.data["floor_attempts"] = int(self.data.get("floor_attempts", 0)) + 1
            self.data["last_floor"] = now
            if payload["side"] == "buy":
                self.data["floor_spent"] = number(self.data.get("floor_spent")) + float(payload["qty"]) * float(payload["limit_price"])
                self.data.setdefault("floor_positions", {})[symbol] = now
        self.store.save()
        # All sends, including initial sends, pass through one crash-safe reconciler.
        self.reconcile_pending()

    def run_step(self) -> str:
        now = time.time()
        account = self.api.call("/v1/account")
        self.check_identity(account)
        # Uncertain intents must not prevent cancellation housekeeping, even after deadline.
        orders = self.clean_orders(now)
        self.sync_fills()
        if self.reconcile_pending():
            return "reconciled"
        if not RACE_START <= now < RACE_END:
            return "outside_race_window"
        equity = number(account.get("equity"))
        if equity <= 0:
            raise RuntimeError("Missing positive equity")
        cash = max(0, min(number(account.get("cash")), number(account.get("buying_power"))))
        positions = {p["symbol"]: p for p in self.api.call("/v1/positions")["items"] if number(p.get("qty")) != 0}
        # Never add risk to an account carrying shorts, foreign assets or anomalous fills.
        unsafe = any(p.get("asset_class") != "prediction" or not SYMBOL_RE.fullmatch(s)
                     or number(p.get("qty")) < 0 for s, p in positions.items())
        self.data["peak_equity"] = max(equity, number(self.data.get("peak_equity")))
        paused = (unsafe or self.data.get("outside_fills", 0) > 0
                  or equity < 0.98 * self.data["peak_equity"] or bool(account.get("at_cost")))
        held = [s for s, p in positions.items() if number(p.get("qty")) > 0 and SYMBOL_RE.fullmatch(s)]
        if now >= self.next_discovery:
            self.discover(held)
        mr_symbols = self.symbols or self.picks
        carry_symbols = list(dict.fromkeys([*self.carry_picks, *self.symbols]))
        symbols = list(dict.fromkeys([*held, *carry_symbols, *mr_symbols]))
        books = fetch_books([self.contracts[s].token for s in symbols if s in self.contracts])
        # Reserve at the greater of cost/mark/mid. Missing books reserve full payout.
        values: dict[str, float] = {}
        for s, p in positions.items():
            c = self.contracts.get(s)
            b = books.get(c.token) if c else None
            value = abs(number(p["qty"])) * max(number(p.get("avg_cost")), number(p.get("mark_price")), b.mid if b else 1.0)
            values[s] = value
            if not c:
                paused = True  # Unknown event attribution must not evade the event cap.
        open_symbols = {o["symbol"] for o in orders}
        engines = self.data.setdefault("pos_engine", {})
        for symbol in list(engines):
            if symbol not in positions and symbol not in open_symbols:
                engines.pop(symbol)
        for symbol in list(self.data.get("floor_positions", {})):
            if symbol not in positions and symbol not in open_symbols:
                self.data["floor_positions"].pop(symbol)
        any_prediction_open = any(o.get("asset_class") == "prediction" for o in orders)
        fills = len(self.data.get("fill_ids", []))
        floor_due = (fills < TARGET_FILLS and now - self.data.setdefault("started", now) >= 900
                     and now - number(self.data.get("last_floor")) >= 1800
                     and int(self.data.get("floor_attempts", 0)) < MAX_FLOOR_ATTEMPTS)
        contexts: dict[str, tuple[Contract, dict, Book, Signal]] = {}
        # Complete the exit pass before considering ANY new risk, regardless of symbol order.
        for symbol in symbols:
            try:
                c, instrument = self.contracts.get(symbol), self.instruments.get(symbol)
                if not c or not instrument or not instrument_ok(instrument) or symbol in open_symbols:
                    continue
                book = books.get(c.token)
                if not book or not -30 <= now - book.observed <= 300 or not liquid(book, entry=False):
                    continue
                points = self.update_history(symbol, book, now)
                sig = compute_signal(points, book, now)
                contexts[symbol] = (c, instrument, book, sig)
                pos = positions.get(symbol, {})
                exit_position = self.exit_due(symbol, pos, c, book, sig, now)
                if now - number(self.data.get("last_order", {}).get(symbol)) < 600:
                    continue
                if exit_position:
                    payload = size_order(instrument, book, "sell", equity * 0.249, str(pos["qty"]))
                    if payload:
                        reason = "carry_stop" if engines.get(symbol) == "carry" else "mean_reversion"
                        self.submit(payload, reason, now)
                        return "order_attempt"
            except Exception as exc:
                log("symbol_error", symbol=symbol, error=type(exc).__name__)
                if self.data.get("pending"):
                    return "pending_order"  # Unknown network outcome must block every new order.

        def enter(symbol: str, engine: str) -> bool:
            if engine == "mr" and not ENABLE_MEAN_REVERSION:
                return False
            if symbol not in contexts or now - number(self.data.get("last_order", {}).get(symbol)) < 600:
                return False
            _, instrument, book, _ = contexts[symbol]
            budget = self.buy_budget(symbol, engine, positions, values, books, equity, cash, now)
            payload = size_order(instrument, book, "buy", budget)
            if not payload:
                return False
            price = float(payload["limit_price"])
            if engine == "carry" and (float(payload["qty"]) * price < CARRY_MIN_ORDER_USD
                                      or not CARRY_MIN_ASK <= price <= CARRY_MAX_ASK
                                      or carry_net_yield(price) < CARRY_MIN_NET_YIELD):
                return False
            reason = {"carry": "carry", "floor": "participation"}.get(engine, "mean_reversion")
            try:
                self.submit(payload, reason, now)
            except Exception as exc:
                log("symbol_error", symbol=symbol, error=type(exc).__name__)
                # A durable intent (including a timeout) always ends this snapshot's entry pass.
                return bool(self.data.get("pending"))
            return True

        if not paused and not any_prediction_open:
            # A: hold diversified near-certainty outcomes to fee-free cash resolution.
            for symbol in carry_symbols:
                if enter(symbol, "carry"):
                    return "carry_buy"
            # New MR entries are disabled; existing MR exits and floor probes remain active.
            if ENABLE_MEAN_REVERSION:
                for symbol in mr_symbols:
                    if symbol in contexts and contexts[symbol][3].buy and enter(symbol, "mr"):
                        return "order_attempt"
            # Floor is a fallback, never a reason to churn the higher-fee book first.
            if floor_due and not self.data.get("floor_positions") and not any(
                    engines.get(s) == "floor" for s in positions):
                cheap = [s for s in carry_symbols if s in contexts and s not in positions
                         and contexts[s][2].ask >= 0.99
                         and carry_eligible(contexts[s][0], contexts[s][2], now)]
                fallback = [s for s in mr_symbols if s in contexts and s not in positions
                            and contexts[s][3].ready and contexts[s][3].z <= 0.5
                            and contexts[s][2].mid >= contexts[s][3].mean - 0.08]
                fee_cost = lambda s: prediction_fee_per_share(contexts[s][2].ask) / contexts[s][2].ask
                for symbol in [*sorted(cheap, key=fee_cost), *sorted(fallback, key=fee_cost)]:
                    if enter(symbol, "floor"):
                        return "order_attempt"
        self.store.save()
        return "risk_paused" if paused else "hold"


def run_loop(bot: Bot, *, once: bool = False) -> int:
    while True:
        began = time.monotonic()
        result = "error"
        try:
            result = bot.run_step()
        except Exception as exc:
            # No exception text, response body, environment or credential can reach logs.
            log("cycle_error", error=type(exc).__name__)
        finally:
            log("cycle", result=result, prediction_fills=len(bot.data.get("fill_ids", [])),
                floor_attempts=bot.data.get("floor_attempts", 0))
        if once:
            return 0
        time.sleep(max(1, bot.poll_sec - (time.monotonic() - began)))


def main() -> int:
    commit8 = os.environ.get("RACE_COMMIT8", "")
    if not re.fullmatch(r"[0-9a-fA-F]{8}", commit8):
        raise ValueError("RACE_COMMIT8 must be exactly eight hex characters")
    key = os.environ.get("CT_API_KEY", "").strip()
    if not key:
        raise ValueError("CT_API_KEY is required in the live process environment")
    base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").rstrip("/")
    if urlsplit(base).scheme != "https" or urlsplit(base).username or urlsplit(base).query:
        raise ValueError("Paper API URL must use HTTPS without embedded credentials/query")
    symbols = list(dict.fromkeys(s.strip() for s in os.environ.get("TRADE_SYMBOLS", "").split(",") if s.strip()))
    if any(not SYMBOL_RE.fullmatch(s) for s in symbols):
        raise ValueError("TRADE_SYMBOLS accepts only Polymarket YES/NO prediction contracts")
    poll = number(os.environ.get("POLL_INTERVAL_SEC", "60"), 60)
    if not 10 <= poll <= 3600:
        raise ValueError("POLL_INTERVAL_SEC must be between 10 and 3600")
    fraction = number(os.environ.get("MAX_POSITION_FRAC", "0.04"), 0.04)
    fraction = min(0.06, max(0.005, fraction))
    path = Path(os.environ.get("BOT_STATE_PATH", str(Path.home() / ".local/state/predictions-race/state.json")))
    store = Store(path)
    bot = Bot(API(base, key), store, commit8, symbols, poll, fraction)
    log("start", paper_only=True, commit8=commit8)
    return run_loop(bot, once=os.environ.get("ONCE") == "1")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("stopped")
    except Exception as exc:
        log("startup_error", error=type(exc).__name__)
        raise SystemExit(1) from None
