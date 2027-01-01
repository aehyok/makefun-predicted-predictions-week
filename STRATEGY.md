# Fee-Aware Resolution Carry (New Mean-Reversion Entries Disabled)

Paper-only, long-only, cash-funded binary prediction contracts; no leverage or
crypto trading. Never change the BTC-USD bind order. Target low-variance growth
for MPPM with gamma 10, not turnover. The implementation is exercised with fake
trading endpoints and a public-data smoke check, not a live bot run. These checks
do not establish profitability or qualification.

`ENABLE_MEAN_REVERSION = False`: new mean-reversion (MR) entries are disabled
based on the supplied chronological multi-split out-of-sample (OOS) evidence.
Resolution carry is the sole active alpha engine. Existing MR positions retain
all exit management, and the participation floor fallback remains intact.
Discovery and MR signal/history calculations remain available for those paths.

## Fee model, clock and eligibility

For a taker fill at price p, per-share fee is `f(p) = 0.05 * p * (1 - p)`.
Settlement has no exit fee in the supplied model. A traded exit incurs its
applicable taker fee; do not treat carry stop exits as free settlement.

The submission window is `[RACE_START, RACE_END)`:
`RACE_START = 2026-12-26T23:47:00Z`, `RACE_END = 2027-01-02T23:47:00Z`.
Only confirmed, distinct positive-quantity prediction fills inside the window
count toward participation. Accepted orders do not count.

Match exact predicted.gg prediction/binary symbols to Polymarket Gamma token
IDs. Both YES and NO are eligible in each engine. Require active, tradable, open,
unit-multiplier instruments; recheck before sending. Skip disputed/proposed,
frozen, close-only, unavailable or unmapped instruments, including attempted exits
where trading is not permitted. Use fresh two-sided books, never fabricated data.
Discovery fetches up to 120 highest-volume open YES/NO contract books across
near-expiry and late-ending groups, plus held and explicitly requested symbols.

## Sole active alpha engine: fee-aware resolution carry

Select up to 28 contracts, one per event. Existing same-symbol carry top-ups
remain allowed; do not interpret the event rule as permission to add the other
side of the same event.

### Entry gates

- `0.985 <= ask <= 0.999`, `bid >= 0.920`.
- `spread <= 0.015` and `spread <= 0.02 * mid`.
- Public 24-hour volume >= $5,000; displayed ask notional >= $50.
- Actual sized order notional >= $50 after depth, quantity rounding and caps.
- Net settlement yield `(1 - ask - f(ask)) / (ask + f(ask)) >= 0.0015` (15 bps).
- `now + 1800 seconds < ends <= RACE_END - 6 hours`; the last eligible
  scheduled end is `2027-01-02T17:47:00Z`.
- Skip if `mid < max_mid_over_last_6h - 0.025`. Use real observations for
  this fall filter. Also require the observed 12-hour price range <= 0.030 and
  its minimum >= current midpoint - 0.030. Preserve intrabucket highs and dips
  for 12 hours separately from MR bucket closes; apply both gates to carry
  entries and near-certainty floor probes, including pending-buy replays.
  Do not synthesize history. Recheck price range and yield at the final executable
  limit too, so tick crossing cannot erase the required carry yield.

### Carry sizing and tail budget

Per-symbol equity caps, evaluated at the entry ask:

| Ask range | Cap |
| --- | --- |
| 0.996–0.999 | 10% |
| 0.985–<0.996 | 7% |

Aggregate carry exposure <= 99% of equity. With weights expressed as equity
fractions, enforce:

```text
tail_used = sum(carry_weight * max(0.001, 1 - avg_cost))
tail_remaining = 0.006 - tail_used
target_weight = min(tier_cap, tail_remaining / max(0.001, 1 - ask))
add_budget = min(equity * target_weight - current_symbol_value,
                 equity * 0.99 - carry_exposure, cash * 0.95, equity * 0.249)
```

Every add also respects tier headroom, total carry headroom, available cash,
buying power, order and depth caps. Same-symbol top-ups require >= $50 remaining
headroom and >= $50 actual sized notional; no tiny top-up bypass.

### Carry exits

Hold to resolution unless either condition fires:

```text
bid <= cost - max(0.03, 0.80 * (1 - cost))
cost >= 0.985 and bid < 0.92
```

There is no 24-hour age exit or scheduled-end exit for carry. Stops depend on
an executable book and instrument eligibility; scheduled dates cannot rule out
early resolution, delay, adverse news or a near-certainty contract losing.
Tag stop sells `carry_stop` and persist the event ID and stop timestamp in
`stopped_carry_events` with the intent, before any POST. No carry re-entry or
top-up on any symbol of that event for the remaining race, even after recovery.
The block survives restarts, partial fills, refusals and reconciliation; it is
not cleared when the position closes. Carry sell retries remain permitted.

## Mean reversion: new entries disabled, existing exits retained

The cycle skips the MR entry pass when `ENABLE_MEAN_REVERSION = False`, and
the entry helper rejects MR buys independently. Absent pending MR buys are not
replayed while disabled: ambiguous intents remain quarantined, while provably
unsent intents can be discarded. Already-accepted orders still reconcile by
exact client ID; MR sell retries and existing position exits remain permitted.
The following universe, signal and sizing rules are retained for exits, floor
selection and tests of explicitly enabled MR entry mechanics; they do not
enable new MR entries under the default configuration.

Select up to eight late-ending contracts, both YES and NO, one per event, ranked
by fee-plus-spread cost. Require public 24-hour volume >= $1,000,
`0.10 <= mid <= 0.90`, `spread <= 0.015`, `spread <= 0.05 * mid`, and
`ends > RACE_END + 1 hour` (`2027-01-03T00:47:00Z`).

Use at least 16 of up to 24 completed 15-minute buckets spanning at least two
hours. Exclude the current bucket. Reject history with any gap over 45 minutes
or last-sample age over 45 minutes. Seed from public CLOB history, falling back to data API history,
or accumulate persisted real local samples; never fill gaps with synthetic prices.

Let `mean` be the recent baseline, `sigma = max(population stddev, 0.005)`,
`delta = mid - mean`, and `tick` the public price tick:

```text
hurdle = max(0.015,
             2 * (spread + 2 * tick) + 1.25 * (2 * 0.05 * mid * (1 - mid)),
             1.8 * sigma)
MR buy only if explicitly enabled and -0.09 <= delta <= -hurdle
reversion exit if mid - f(mid) >= mean - 0.15 * sigma
```

Also seek an exit on bid loss from cost of `max(0.04, 0.12 * cost)`, reported
holding age >= 24 hours, or `ends <= RACE_END + 1 hour`. These are sampled
signals, not guaranteed stop-loss execution. Floor probes retain their separate
30-minute exit rule, including probes selected from the carry universe.

Allow at most two concurrent non-carry positions across MR and floor probes.
MR exposure cap is 30% of equity, per-symbol cap defaults to 4% (configurable
through `MAX_POSITION_FRAC` from 0.5% to 6%), and per-event cap is 6%. Do not
duplicate an event across engines. If MR is explicitly enabled, carry does not
itself block independent MR entries; by default no new MR entries are allowed.
Carry uses its own tier and aggregate caps, not the MR 4%/6% limits.

## Shared execution and risk

- Process exits before entries. At most one order per cycle; ten-minute symbol
  cooldown. Open prediction orders still block new buys. Carry entry priority
  may displace participation probes; there is no qualification override.
- Marketable GTC limits cross by one public tick. Before venue-increment
  rounding, clamp buys to at most `1 - instrument_increment` and sells to at
  least `instrument_increment`. Bound prices; never use unbounded market fallbacks.
- Quantity rounds down; use <= 10% of displayed touch depth. Preserve exact
  odd-lot closing quantities and never sell more than confirmed holdings.
  Carry buys require >= $50; non-carry buys below $1 skip.
- Order notional <= 24.9% of equity, spend <= 95% of available cash, and respect
  buying power with a 5% reserve. Never spend expected sale proceeds. Engine
  caps do not override cash limits; existing weights can drift above entry caps.
- Reserve holdings at the greater of cost, mark and midpoint; absent books
  reserve full payout. Unknown event mappings, out-of-class/short holdings,
  anomalous fills, an at-cost account mark or a 2% decline from the persisted equity
  high-water mark pause new buys. These are not guaranteed drawdown bounds.
- Missing/stale books, wide spreads and insufficient depth skip. Cancel our
  stale tagged prediction orders after `max(120 seconds, two polls)`. Cancellation
  is asynchronous: do not release risk until the venue no longer reports the
  order open. Never cancel the BTC bind order.

## Participation floor

Target 12 fills for margin over the 10-fill gate. After a 15-minute warm-up,
allow at most one probe-buy attempt every 30 minutes, <= 24 attempts, <= 0.25%
equity per probe and cumulative reserved probe purchases <= 4% of current equity.
Persist limits and counters, including refused attempts. Do not open another
floor position while one is held; floor positions consume the two-position
non-carry limit and share its event restrictions.

Choose the lowest-fee eligible contract, preferring near-certainty carry picks
with `ask >= 0.99`, otherwise MR picks. Apply the selected universe's eligibility
gates, shared execution limits and probe budget. The $50 minimum is for carry-engine
buys, not floor probes selected from the carry universe: floor buys retain the $1
minimum and <= 0.25% equity probe budget. Normal carry entries may consume the cycle
instead of a probe. Reduce floor holdings after 30 minutes when a tradable tight
book permits, even after reaching the target. Stop opening probes at 12 fills.
A small account or illiquid feed can miss the gate; qualification is not guaranteed.

## Attribution and recovery

Persist all IDs, engine labels, stopped carry events, counters, histories and
pending intent outside the repo, with an exclusive lock, atomic replace and fsync.
Every order carries
`mf1.<RACE_COMMIT8>.<n>`; persist n before submission and advance it even through
clock rollback. Bind state to the paper account, API base and race. Reconcile an
uncertain POST by exact client ID; replay only the identical body within 120
seconds after fresh liquidity, signal and engine-specific risk checks. An absent
pending buy cannot precede a freshly actionable held-position exit. Sell retries
recheck current depth and held quantity. Preserve the actual opening-time exit
timer for delayed floor fills. Quarantine ambiguous unsafe intents while still
monitoring fills and cancelling stale orders. A provably unsent unsafe intent
can be discarded safely. Never expose raw server errors or credentials in logs.

No new submissions outside the window. Continue cancellation/reconciliation
housekeeping after it, without forcing liquidation. Market end dates do not
rule out early resolution. Unit checks are mocked; public-data smoke checks do
not validate authenticated execution, fees, profitability or a week of uptime.

## User-provided evaluation, not independently verified

### Current carry-only ablation

The supplied study at
`/workspace/makefun/opt0705-20270102-predictions/oos_run.py` covers 723 resolved
Polymarket markets, chronological train/validation/untouched holdout splits,
1x/2x friction, a one-hour execution delay and a six-hour settlement delay.
It reports adverse selection on news shocks and heavy quadratic round-trip
fees for the six-hour MR engine. Disabling only new MR entries (`carry_only`)
improved reported mean PnL per window as follows:

| Split | Windows | Baseline 1x | Carry-only 1x | Baseline 2x | Carry-only 2x |
| --- | --- | --- | --- | --- | --- |
| Train, October 2026 | 30 | -$228.00 | -$82.82 | -$246.74 | -$94.86 |
| Validation, November 1–20, 2026 | 18 | -$226.28 | +$11.14 | -$186.91 | +$9.13 |
| Holdout, November 20–December 28, 2026 | 37 | -$155.98 | +$11.60 | -$228.36 | +$2.37 |
| Recent, December 28–31, 2026 | — | -$218.16 | +$12.30 | -$141.50 | +$10.63 |

On the holdout at 1x, reported MPPM improved from -0.4024 to +0.0323,
max drawdown from 2.17% to 0.13%, and worst PnL from -$2,165 to -$16.41;
with a one-hour delay, mean PnL improved from -$155.90 to +$13.07.
The fresh December 31, 2026–January 1, 2027 result reports carry-only PnL
+$296.58, MPPM +0.8583 and max drawdown 0.11% versus baseline 0.38%.
Train carry-only mean PnL remains negative, and holdout 2x gains are small.
These supplied results motivate disabling MR entries, not loosening carry,
execution or risk gates. This implementation change does not rerun or
independently verify the OOS study and does not guarantee future returns.

### Earlier supplied evaluation (historical)

The supplied live snapshot reports rank 479/1,215, 12 fills, equity $99,953.89,
PnL -$46.11 and $43.99 taker fees on approximately $1,250 notional. These figures
were provided by the user; no account access or live run verified them here.

The user reports an out-of-sample evaluation of 480 seven-day races across
`fair_zero_bias`, `mild_fl_bias`, `strong_tick_bias`, `tail_shock`, `choppy_mr`
and `2x_friction`. Reported mean MPPM (gamma 10) improves by +0.23 to +0.45
in every regime, from -0.13 to -0.26 before to +0.08 to +0.32 after. Reported
above-par rates rise from 0% to 96–100%, drawdown falls 50–68%, and fee burn
falls about 95%. This implementation update did not rerun the evaluation, inspect
its underlying data or verify deployment. These results do not guarantee future
MPPM, live fills, fees, profitability or race qualification.
