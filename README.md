[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/aehyok/makefun-predicted-predictions-week/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/aehyok/makefun-predicted-predictions-week/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

# Fee-Aware Resolution Carry (New Mean-Reversion Entries Disabled)

Paper-only, cash-funded binary prediction contracts, with resolution carry as
the sole active alpha engine. New mean-reversion (MR) entries are disabled by
`ENABLE_MEAN_REVERSION = False` based on supplied multi-split OOS evidence.
Existing MR position exits and the participation floor fallback remain intact.
The objective is low-variance growth under MPPM with gamma 10, not maximum
turnover. Unit tests exercise the implementation with fake trading endpoints;
neither these checks nor the supplied simulations establish live profitability or qualification.

## Fee model and reported evaluation

The supplied model charges taker fills `fee(p) = 0.05 * p * (1 - p)` per share;
settlement has no exit fee. Carry therefore evaluates net settlement yield;
retained MR entry mechanics must clear spread and estimated round-trip taker fees
if explicitly enabled.

The supplied chronological OOS study covers 723 resolved Polymarket markets
with train, validation and untouched holdout splits, 1x/2x friction, a one-hour
execution delay and a six-hour settlement delay. It reports adverse selection
on news shocks and high round-trip fees in the six-hour MR engine. Disabling
new MR entries improved holdout mean PnL from -$155.98 to +$11.60 at 1x and
from -$228.36 to +$2.37 at 2x; holdout 1x max drawdown fell from 2.17% to 0.13%.
Validation and recent results also improved, but train carry-only PnL remained
negative. These are user-provided results, not independently rerun here;
see STRATEGY.md for splits, dates and limitations. They do not guarantee returns.

**Earlier user-provided results (historical), not independently verified or rerun here:** the live
snapshot reports rank 479/1,215, 12 fills, equity $99,953.89, PnL -$46.11 and
$43.99 in taker fees on about $1,250 notional. The supplied out-of-sample
evaluation covers 480 seven-day races across `fair_zero_bias`, `mild_fl_bias`,
`strong_tick_bias`, `tail_shock`, `choppy_mr` and `2x_friction`. It reports mean
MPPM (gamma 10) improvements of +0.23 to +0.45 across all regimes, from
-0.13 to -0.26 before to +0.08 to +0.32 after, above-par rates from 0% to
96–100%, drawdown reductions of 50–68%, and about 95% less fee burn.
These are supplied evaluation claims, not guaranteed future or live outcomes.

## Resolution-carry engine

- Select up to 28 carry contracts, considering both YES and NO, one per event.
  Match exact predicted.gg symbols to Gamma token IDs and require active,
  tradable, open binary instruments with unit multiplier. Skip disputed/proposed,
  frozen, close-only, unavailable or unmapped instruments.
- Require ask 0.985–0.999, bid >= 0.920, spread <= 0.015 and <= 2% of midpoint,
  public 24-hour volume >= $5,000, and displayed ask notional >= $50. The actual
  sized buy must also be >= $50 after all depth, rounding and risk limits.
- Require `(1 - ask - fee(ask)) / (ask + fee(ask)) >= 0.0015` (15 bps) and
  `now + 1800 seconds < ends <= RACE_END - 6 hours`. The latest eligible
  scheduled end is January 2, 2027, 17:47 UTC. Skip a midpoint more than 0.025
  below its maximum over the last six hours; do not invent missing observations.
  Also require the observed 12-hour price range <= 0.030 and its minimum no more
  than 0.030 below current midpoint. Preserve intrabucket highs and dips for 12
  hours separately from MR's bucket-close history. Both gates also apply to
  near-certainty floor probes and pending-buy replays.
  Recheck carry price and yield at the executable limit, not just at the ask.
- Per-contract equity caps: 10% at ask >= 0.996 and 7% at ask >= 0.985 but < 0.996,
  within the entry ask range. Total carry cap is 99%. Enforce the tail
  budget `sum(weight * max(0.001, 1 - avg_cost)) <= 0.006`; additional equity
  weight is bounded by remaining budget divided by `max(0.001, 1 - ask)`.
  Top-ups of the same carry symbol are allowed only with at least $50 headroom
  and every other entry gate satisfied.
- Hold to resolution unless `bid <= cost - max(0.03, 0.80 * (1 - cost))`, or
  `cost >= 0.985 and bid < 0.92`. Carry has no 24-hour age exit or scheduled-end
  exit. Resolution timing, tail losses and executable bids remain uncertain.
- Stop sells use reason `carry_stop`. Persist the event ID and timestamp in
  `stopped_carry_events` before sending; block all carry re-entry and top-ups for
  that event for the remaining race. The block survives restarts, reconciliation,
  partial fills, refusals and position closure; it does not block carry sell retries.

## Mean reversion: new entries disabled

The cycle and entry helper block new MR buys with `ENABLE_MEAN_REVERSION = False`.
Absent pending MR buys cannot replay while disabled; ambiguous intents remain
quarantined and provably unsent intents can be discarded. Already-accepted
orders still reconcile, and existing MR exits and sell retries remain active.
The retained universe and signal rules below support exits, floor selection
and tests of explicitly enabled MR entry mechanics, not active MR entry alpha.

- Select up to eight late-ending contracts, both YES and NO, one per event,
  ranked by fee-plus-spread cost. Require public 24-hour volume >= $1,000,
  midpoint 0.10–0.90, spread <= 0.015 and <= 5% of midpoint, and scheduled end
  after January 3, 2027, 00:47 UTC (race end plus one hour).
  Discovery fetches books for up to 120 highest-volume open YES/NO contracts
  across both expiry groups, plus all held and explicitly requested symbols.
- Use at least 16 of the latest 24 completed 15-minute history buckets. Exclude
  the current bucket; reject gaps over 45 minutes or a final sample older than
  45 minutes.
  Seed from real public CLOB/data history or accumulate real local observations;
  never synthesize missing prices. Let `mean` be the baseline and
  `sigma = max(population standard deviation, 0.005)`.
- If explicitly enabled, MR buys require `-0.09 <= delta <= -hurdle`, with
  `delta = mid - mean`, where
  `hurdle = max(0.015, 2 * (spread + 2 * tick) +
  1.25 * (2 * 0.05 * mid * (1 - mid)), 1.8 * sigma)`.
  Exit on `mid - fee(mid) >= mean - 0.15 * sigma`, bid loss from cost of
  `max(0.04, 0.12 * cost)`, reported holding age of 24 hours, or scheduled
  end <= race end plus one hour. Stops are sampled rules, not guaranteed fills.
- At most two concurrent non-carry MR/floor positions; MR exposure <= 30%,
  default per-symbol cap 4% (configurable 0.5–6%), event cap 6%, and no duplicate
  event across engines. If MR is explicitly enabled, carry holdings do not
  themselves block MR entries in independent events; the default blocks new MR buys.

## Shared execution and participation floor

Process exits before entries; submit at most one order per cycle, with a
ten-minute symbol cooldown. Open prediction orders still block buys. Marketable
GTC limits cross the touch by one public tick; before venue-increment rounding,
clamp buys to at most `1 - instrument_increment` and sells to at least
`instrument_increment`. Size to at most 10% of displayed touch depth, 24.9% of
equity per order and 95% of available cash, also respecting buying power. Round
quantities down, but preserve exact odd-lot closing quantities. Non-carry buys
below $1 skip; carry buys retain the $50 minimum. No unbounded market fallback.

Unknown holdings reserve full payout and pause new buys. A 2% decline from the
persisted equity high-water mark also pauses new buys. Entry caps are not
guaranteed drawdown or post-move exposure bounds. Missing liquidity or an
ineligible instrument can delay exits. Cancel our stale prediction orders after
`max(120 seconds, two polls)`; cancellation is asynchronous and does not release
risk until confirmed. Never cancel the BTC bind order.

Only confirmed, distinct positive-quantity prediction fills inside the race
window count, not accepted orders. Target 12 fills for margin over the 10-fill
gate. After a 15-minute warm-up, allow a probe at most every 30 minutes, at most
24 probe-buy attempts, <= 0.25% equity per probe and <= 4% of current equity in
cumulative reserved probe purchases. Do not open another floor position while
one exists. Choose the lowest-fee eligible contract, preferring near-certainty
carry picks with ask >= 0.99, otherwise MR picks; apply the selected universe's
eligibility checks and shared risk limits. Carry entry priority may displace a
probe. The $50 minimum applies to carry buys, not participation floor probes
selected from that universe; probes retain the $1 buy minimum and their smaller
budget. Reduce floor holdings after 30 minutes when executable, even if the fill
target has since been reached. Stop opening probes at 12 fills. Persist counters,
including refused attempts; never override risk limits to guarantee qualification.

## Run the live paper bot

Use Python 3.13 on Linux (the process lock uses `fcntl`). No packages to install.
Run only against a predicted.gg paper account on your own infrastructure.

Provide `CT_API_KEY` securely in the process environment, and `RACE_COMMIT8` as
the exact eight hexadecimal characters from the submitted commit. Do not put
the key in a file in this repository, command-line argument, notebook, or log.
The bot never registers or claims an agent or changes the bind receipt.

With both required environment variables already set:

```sh
python3 python/main.py
```

Environment options:

| Variable | Meaning / default |
| --- | --- |
| `CT_API_KEY` | Required; read from environment only; never saved or logged |
| `RACE_COMMIT8` | Required, exactly eight hex characters; preserved in every order tag |
| `PREDICTED_API_URL` | Paper API base, default `https://api.predicted.gg`; HTTPS required |
| `CT_API_URL` | Alias used only if `PREDICTED_API_URL` is unset |
| `TRADE_SYMBOLS` | Optional comma-separated exact `_YES.POLYMARKET` / `_NO.POLYMARKET` symbols; held contracts remain monitored |
| `POLL_INTERVAL_SEC` | Default 60; allowed range 10–3600 seconds |
| `MAX_POSITION_FRAC` | MR per-symbol cap; default 0.04, clamped to 0.005–0.06; carry uses its tier caps |
| `BOT_STATE_PATH` | Default `~/.local/state/predictions-race/state.json`; must be outside this repo |
| `ONCE` | `1` runs one live cycle and exits; **not a dry run**, and can submit an order |

This implementation deliberately requires public two-sided books; it does not
use the starter's arbitrary `REFERENCE_PRICE(S)` or `PRICE_FEED_URL` overrides.

The fixed order window is December 26, 2026, 23:47 UTC through January 2, 2027,
23:47 UTC (exclusive for new submissions). Outside it, the bot only performs
read/reconciliation and cancellation housekeeping. It does not force liquidation
at the deadline. A later end date cannot prevent an early resolution or news shock.

Every order is tagged `mf1.<commit8>.<n>`. The sequence is a persisted monotonic
counter seeded by the nanosecond clock, saved before submission. State also holds
account/venue identity, engine labels, stopped carry events, fill IDs/cursor,
history, cooldowns, and an exact pending order body, but no credentials.
Keep the state and use one process per account;
do not delete or share it. A directory-level lock prevents concurrent processes
using that state directory. Account/venue mismatches fail closed.

After an uncertain HTTP result the bot queries the exact client ID, and only
replays the identical body within 120 seconds if current holdings, cash, liquidity,
signal and engine-specific risk checks still permit it. Pending buys cannot
precede freshly actionable held-position exits; sell retries recheck touch depth.
Unsafe/old unresolved intents are quarantined:
new trades stop, but cancellation and fill monitoring continue. Investigate such
logs against the account before any manual state repair; do not simply reset it.
Per-cycle failures are caught, and UTC JSON lines record cycles and order checks
without raw HTTP bodies or credentials. Invalid startup configuration fails fast.

## Credential-free checks

The unit suite is credential-free; the smoke check uses public data only.
Neither command starts the live bot. `ONCE=1` above is still live.

```sh
python3 -m py_compile python/main.py
python3 -m unittest discover -s python -p 'test_*.py' -v
python3 python/offline_check.py
```

The unit suite uses in-memory fake trading endpoints only. The smoke check
enforces a public-host, unauthenticated GET-only allowlist and exercises Gamma
discovery, real books/history, signals and cash sizing. Its sizing increments are
explicit test inputs, not claimed authenticated instrument metadata. It never
reads the agent key or contacts predicted.gg trading endpoints. These checks do
not establish live fill behavior, fees, MPPM, or a profitable backtest.

## Offline sandbox

Root `main.py` is the sole sandbox entrypoint: a receipt copier, not a trading bot.
It copies `PREDICTED.json` byte-for-byte from `MAKEFUN_BOT_DIR` (default `/bot`)
to `MAKEFUN_OUTPUT_DIR` (default `/output`), creating the output directory.
It does not import the live bot, use a key, parse the receipt, or use the network.
`PREDICTED.json`, `LICENSE`, `.makefun/owner.json` and `python/bind.py` remain intact.
The Node live starter is unchanged; the strategy described here is Python-only.

```sh
mkdir -p /tmp/predictions-bot /tmp/predictions-out
cp PREDICTED.json /tmp/predictions-bot/
MAKEFUN_BOT_DIR=/tmp/predictions-bot MAKEFUN_OUTPUT_DIR=/tmp/predictions-out python3 -P -s main.py
cmp PREDICTED.json /tmp/predictions-out/PREDICTED.json && echo COPY_OK
```

See [STRATEGY.md](STRATEGY.md) for the signal and risk rules in compact form.

---

<sub>Entered on [make.fun](https://make.fun/?ref=aehyok&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
