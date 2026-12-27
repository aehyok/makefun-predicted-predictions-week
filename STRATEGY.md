# Quiet Reversion

Paper-only, long-only binary prediction contracts; no leverage or crypto trading.
The BTC-USD bind order is never changed. The objective is low-variance growth for
MPPM with gamma 10, not maximum turnover. No positive MPPM has been demonstrated.

## Signal

Use fresh two-sided Polymarket books and up to 24 completed 15-minute history
buckets. Require at least 16 buckets spanning two hours, with no gap or final
sample age over 45 minutes. History comes from public CLOB/data endpoints or
persisted real local samples; the current bucket is excluded from its baseline.

Let m be the recent mean and s = max(population standard deviation, 0.005).
Buy only when the midpoint discount m - mid is at least
max(0.015, 1.5*s, 2*(spread + 2*public_tick)), but no more than 0.08.
Exit on a midpoint recovery to m - 0.25*s, a bid loss from cost exceeding
max(0.04, 12% of cost), or a reported holding age of 24 hours. Also seek an exit
when the scheduled end no longer clears the race deadline plus one hour.
These are sampled exit rules, not guaranteed stop-loss execution.

## Universe, sizing and risk

- Match only confirmed predicted.gg prediction/binary instruments to Gamma.
  Automatic picks: up to eight YES contracts, one per event; explicit YES/NO
  symbols retain the same checks. Recheck instrument eligibility before sends.
- New entries: midpoint 0.10–0.90, spread <= 0.015 and <= 5% of midpoint,
  public 24-hour volume >= $1,000, end after 2027-01-03T00:47:00Z.
  Skip disputed/proposed and close-only instruments, including attempted exits.
- Default per-contract allocation 4% of equity (configurable, maximum 6%);
  event cap 6%, aggregate cap 30%, and order limit notional <= 24.9% of equity.
  Cash/buying-power reserve is 5%; never sell more than confirmed holdings.
  Price drift can move existing weights above entry limits.
- Marketable GTC limits cross by a public tick, rounded to the venue increment.
  Quantity rounds down and uses <= 10% of touch depth; new buys below $1 skip.
  Missing/stale books and wide spreads skip; no unbounded market-order fallback.
- Reserve holdings at the greater of cost, mark and midpoint; absent books reserve
  full payout. Unknown event mappings, out-of-class/short holdings, anomalous
  fills, unavailable marks or a 2% high-water drawdown pause new buys.
- At most one new order per cycle, ten-minute symbol cooldown, no reliance on
  expected sale proceeds. Open prediction orders block new buys. Cancel our
  stale tagged prediction orders after max(120 seconds, two polls); cancellation
  does not free risk until the venue no longer reports the order open.

## Participation, attribution and recovery

Target 12 distinct confirmed positive prediction fills inside
2026-12-26T23:47:00Z through 2027-01-02T23:47:00Z, rather than counting accepts.
After a 15-minute warm-up, allow a neutral-to-discounted exploratory entry at
most every 30 minutes: <= 0.25% equity, <= 24 probe-buy attempts and cumulative
reserved probe purchase notional <= 4% of current equity. Reduce those holdings
after 30 minutes if a tradable tight book permits. Stop opening probes at 12
fills; all entry gates still apply. A small account or illiquid feed can miss
the 10-fill gate; there is no risk-limit override to guarantee qualification.

Persist all IDs, counters, histories and pending intent outside the repo, with
an exclusive lock, atomic replace and fsync. Every order carries
`mf1.<RACE_COMMIT8>.<n>`; persist n before submission and advance it even through
clock rollback. Bind state to the paper account, API base and race. Reconcile an
uncertain POST by exact client ID; replay only the identical body within 120
seconds after fresh risk checks. Quarantine ambiguous unsafe intents while still
monitoring fills and cancelling stale orders. A provably unsent unsafe intent
can be discarded safely. Never expose raw server errors or credentials in logs.

No new submissions outside the window. Continue cancellation/reconciliation
housekeeping after it, without forcing liquidation. Market end dates do not
rule out early resolution. Unit checks are mocked; public-data smoke checks do
not validate authenticated execution, fees, profitability or a week of uptime.
