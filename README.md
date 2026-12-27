[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/aehyok/makefun-predicted-predictions-week/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/aehyok/makefun-predicted-predictions-week/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

# Quiet Reversion — prediction paper markets

A standard-library Python bot for the predicted.gg paper race. It buys unusually
discounted binary prediction contracts and reduces holdings as prices revert,
with small, cash-funded positions rather than leverage or directional momentum.
This is an unproven strategy, not a profitability or qualification guarantee.

## Strategy and execution

- Discover open prediction instruments from predicted.gg; match the starter's
  exact symbol mapping to Polymarket Gamma token IDs. Automatic selection prefers
  up to eight YES contracts, one per Gamma event, from the 60 highest-volume
  late-ending candidates among the first 500 Gamma markets. Explicit symbols may
  be YES or NO, but must still pass every eligibility and liquidity check.
- Require an active, tradable, open binary instrument with unit multiplier and
  no close-only flag. Skip disputed/proposed, frozen, unavailable, or unmapped
  instruments. Require at least $1,000 of public 24-hour volume for entries,
  midpoint 0.10–0.90, spread at most 0.015 and at most 5% of midpoint, and an end
  more than one hour after January 2, 2027, 23:47 UTC.
- Compare the current book midpoint with up to 24 completed 15-minute samples.
  Require at least 16 samples and reject stale/gappy history. Seed from public
  price history, falling back from legacy CLOB history to the data API; otherwise
  accumulate real observations locally. Never synthesize missing prices.
- Buy dips exceeding a volatility- and spread-aware hurdle; reject drops over
  eight cents relative to the baseline. Exit on reversion, a loss threshold,
  a 24-hour holding age when the venue reports it, or an approaching end date.
- Submit marketable GTC limits one public tick through the touch, rounded to the
  predicted.gg price increment. This bounds the execution price; it does not
  eliminate spread costs or guarantee fills. Size to at most 10% of displayed
  touch depth. Cancel our stale prediction orders after max(120 seconds, two
  polls); treat cancellation as asynchronous. Never cancel the BTC bind order.

Default new-risk limits are 4% of equity per contract, 6% per event and 30% total,
subject to available cash and buying power. Each limit order's notional is capped
at 24.9% of equity. Unknown holdings reserve full payout and pause new entries;
missing books, insufficient depth, and wide spreads cause a skip, not a market
order fallback. A 2% decline from the persisted equity high-water mark pauses
new buys. These are entry controls, not guaranteed drawdown or post-move exposure
bounds. Exits can be delayed by missing liquidity or an ineligible instrument.

## Participation floor

Only confirmed, positive-quantity prediction fills inside the configured race
window count; accepted orders do not. The bot targets 12 fills to provide a
margin over the 10-fill gate. After a 15-minute warm-up it may make a small
exploratory purchase on a liquid, neutral-to-discounted contract at most once
every 30 minutes. Each probe is at most 0.25% of equity, with no more than 24
probe-buy attempts and cumulative reserved probe purchases limited to 4% of
current equity. Limits and counters persist across restarts, including refused
attempts. Probe holdings are eligible for reduction after 30 minutes, even when
the 12-fill target has since been reached. No further probes open at the target.
All normal risk and history checks still apply; qualification is not guaranteed.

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
| `MAX_POSITION_FRAC` | Default 0.04; clamped to 0.005–0.06 |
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
account/venue identity, fill IDs/cursor, history, cooldowns, and an exact pending
order body, but no credentials. Keep the state and use one process per account;
do not delete or share it. A directory-level lock prevents concurrent processes
using that state directory. Account/venue mismatches fail closed.

After an uncertain HTTP result the bot queries the exact client ID, and only
replays the identical body within 120 seconds if current holdings, cash, liquidity
and risk checks still permit it. Unsafe/old unresolved intents are quarantined:
new trades stop, but cancellation and fill monitoring continue. Investigate such
logs against the account before any manual state repair; do not simply reset it.
Per-cycle failures are caught, and UTC JSON lines record cycles and order checks
without raw HTTP bodies or credentials. Invalid startup configuration fails fast.

## Credential-free checks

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
