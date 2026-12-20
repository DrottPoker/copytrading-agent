# Audit measurements

Companion to the [implementation plan](trading-audit.md). These queries
were checked against the reviewed schema. They are diagnostics, not trading
signals. Use an isolated copy for research. Set the session to UTC, use a
read-only transaction, short lock and statement timeouts and roll it back.
Use a consistent snapshot when comparing changing tables. The original
review used several short reads. Re-import, pruning, new account state or
a new policy can change results. Save an immutable manifest for future runs.

## Reproduce the December 20 entry check

Run on an isolated PostgreSQL 18 restore from the backend directory. Bind
an inclusive start and exclusive stop in UTC. The final microsecond below
includes the reviewed observation. Save the output privately with the
backup identifier, Git SHA, schema and effective timing settings.

```sh
python -m app.cli.copy_audit --start 2026-12-14T00:59:13.795831Z --stop 2026-12-20T00:08:08.030598Z
```

Version 3 uses one read-only repeatable-read transaction. The digest covers
the canonical report before adding the digest field. The cohort uses paper
record creation time. Each executed opening, add or flip opening counts
once per account part. Match the source wallet, exact market, side and
exchange time to a unique reconstructed lifecycle. Missing or multiple
matches and missing decision times are unclassified. The last receipt at
the closing millisecond is a proxy. It cannot prove a committed close at
decision time. Report visible violations only from explicit engine evidence.
Do not treat absent historical diagnostics as proof the check ran.

Timing includes skips and separates retries and recovery by path.
Use the `kind=all` row for each path total. Other rows break down the
same decisions. Do not add them to the total or pool retries with first
decisions. A retry is never a new source signal. Distinct signal counts
are local to each group and cannot be summed across groups. The
three decision percentiles are nearest-rank p50, p95 and p99 in seconds.
Queue delay runs from admission before commit to the current claim. Only
ordered timestamps contribute. Reversed intervals and missing fields can
reduce coverage. The earlier review also used execution observation time
for latency, so reconcile boundary rows before comparing distributions.

`valuation` lists blocking markets, stages, reasons and unique signals.
Missing historical diagnostics remain null. `pendingFunding` separates
boundaries before the start from those inside the window, using the
pending state at the snapshot time. An absent group has no pending rows.
Later settlements can change this result on a newer restore. Keep the
backup identifier with the digest. A missing oracle cannot be reconstructed
from an available rate or a later mark.

### Review a paper week

Select one deployed engine and exactly seven elapsed days from a known
deployment boundary. The following example assumes the same release ran
for the entire window. Use a completed interval ending at or before the
database snapshot. For an interim review use an earlier stop.

```sh
python -m app.cli.copy_audit --engine 2026-12-20.7 --start 2026-12-20T01:48:10Z --stop 2026-12-27T01:48:10Z
```

`weeklyLatency` selects only the requested engine's realtime rows. Read
all decisions, executed increases and executed exits separately. An observed
p95 below two seconds gets the label `observed_below_target` only for
seven 24-hour periods with activity in each and ordered first receipt,
admission, claim and decision clocks on every part. Zero samples, partial
windows, inactive days and incomplete clocks are explicit. A measured
p95 at or above two seconds is flagged even on short windows. Inspect
signal counts, active days, connection history and load before interpreting
the result. This check cannot establish a representative sample, continuous
uptime or permission to enable live execution.

The other sections cover the whole cohort across all engines. In particular,

- `timing` counts `complete_clocks` and `stale_signals`. Divide the latter
  by `source_signals` in the same realtime group when nonzero. The
  `signal_spread_p95_seconds` value on the total covers signals with multiple
  parts and a decision time on each. It counts each such signal once,
  including both parts of flips. `skips` breaks down rejection reasons.
- `executionEvents` matches immutable observations to the original cohort
  by fill ID. Inspect missing events, late inserts and changes in action,
  reason or trace before relying on timing from operational rows.
- `fundingCoverage` counts hourly boundaries with and without recorded
  inventory. No exposures can mean idle markets or missing capture.
  Inspect missing rates and invalid or missing oracles, pending or captured
  exposures including those at least a minute old at the stop, and
  excluded statuses. Payment checks compare the position and hour,
  account, market, side, source, size, oracle and rate. Unmatched payments
  appear separately. Settlement status reflects the snapshot.
- `currentLedger` compares active epochs' cash events to the projection
  and account balance, and funding events to account counters. The
  `funding_differences` count includes any difference between exact SQL
  sums and decimal counters. `funding_mismatches` applies the existing
  account cash tolerance of 0.01. `payment_event_mismatches` compares
  retained payments to their cash events across epochs without tolerance.
  `currentPendingExits` includes manual closes and residual retries with
  the oldest request time. Both describe the snapshot, including work
  outside the selected window.

## 1. Marked returns

At review time all three accounts had no reset and a common policy start
on December 5 at 13:27:16 UTC. The final observation before the cutoff was
20:56:10 UTC on December 11. Use the first observed equity of the segment,
including inherited positions. Full drawdown uses all retained samples.
For later runs bind the original policy interval explicitly and require
continuous history. Do not mix in cash balances as if they were equity.

```sql
WITH accounts AS (
  SELECT key, starting_balance_usd, policy_started_at
  FROM paper_trading_accounts
), points AS (
  SELECT account_key, recorded_at, equity_usd, starting_balance_usd,
         recorded_at >= policy_started_at AS recent
  FROM paper_account_equity_snapshots
  JOIN accounts ON key = account_key
  WHERE recorded_at < TIMESTAMPTZ '2026-12-11 21:00+00'
), peaks AS (
  SELECT *,
         max(equity_usd) OVER (PARTITION BY account_key ORDER BY recorded_at) AS peak,
         max(equity_usd) OVER (PARTITION BY account_key, recent ORDER BY recorded_at) AS segment_peak
  FROM points
)
SELECT account_key, min(recorded_at) FILTER (WHERE recent) AS first_recent,
       max(recorded_at) AS last_seen, count(*) FILTER (WHERE recent) AS samples,
       round((array_agg(equity_usd ORDER BY recorded_at DESC))[1], 2) AS last_equity,
       round(100 * ((array_agg(equity_usd ORDER BY recorded_at DESC))[1] /
             nullif(starting_balance_usd, 0) - 1), 3) AS since_start_pct,
       round(100 * ((array_agg(equity_usd ORDER BY recorded_at DESC))[1] /
             nullif((array_agg(equity_usd ORDER BY recorded_at) FILTER (WHERE recent))[1], 0) - 1), 3) AS recent_pct,
       round(100 * max(1 - equity_usd / nullif(peak, 0)), 2) AS full_dd_pct,
       round(100 * max(1 - equity_usd / nullif(segment_peak, 0)) FILTER (WHERE recent), 2) AS recent_dd_pct
FROM peaks GROUP BY account_key, starting_balance_usd ORDER BY 1;
```

## 2. Ledger residual

Applies only to an account without a reset or external movements. This
checks current counter consistency, separately from the fixed return window.
Test for orphan funding by anti-joining its account key to the paper table.

```sql
WITH fills AS (
  SELECT account_key, sum(realized_pnl_usd - fee_usd) AS net
  FROM paper_copy_fills WHERE action <> 'skip' GROUP BY account_key
), funding AS (
  SELECT account_key, sum(amount_usd) AS total
  FROM paper_funding_payments GROUP BY account_key
)
SELECT key, round(cash_balance_usd - starting_balance_usd -
       coalesce(net, 0) - coalesce(total, 0), 6) AS residual_usd
FROM paper_trading_accounts
LEFT JOIN fills ON fills.account_key = key
LEFT JOIN funding ON funding.account_key = key
WHERE balance_reset_at IS NULL ORDER BY 1;
```

## 3. Replay capacity

The five-minute overlap and 1,000-row limit match the default paper worker.
A positive result means the earliest-page scan cannot reach all later
events while the anchor stays fixed. Check activation and all delivery paths
before classifying a missing decision.

```sql
WITH anchors AS (
  SELECT source_wallet, min(opened_at) AS oldest FROM paper_positions GROUP BY 1
), pages AS (
  SELECT source_wallet, timestamp_ms,
         row_number() OVER (PARTITION BY source_wallet ORDER BY timestamp_ms, external_fill_id) AS n
  FROM anchors JOIN wallet_fills ON wallet_address = source_wallet
  WHERE timestamp_ms >= extract(epoch FROM oldest) * 1000 - 300000
)
SELECT count(*) AS rows_in_scope, count(*) - 1000 AS beyond_page,
       to_timestamp(max(timestamp_ms) FILTER (WHERE n <= 1000) / 1000.0) AS first_page_end,
       to_timestamp(max(timestamp_ms) / 1000.0) AS newest
FROM pages GROUP BY source_wallet HAVING count(*) > 1000;
```

## 4. Ranking diagnostic

The score floor of 50 is a common screen across historical runs. Sort by
score then address. The control includes all screened wallets, including the
top ten. The adjacent group is ranks 11 through 20. Use UTC midnight after
each score date and seven subsequent complete days. The last window ends
December 11 at 00:00 UTC. Count earlier closes on the score date before
its stored update time to quantify possible leakage under same-day use.
The counter measures potential overlap, not what the model actually read.

This diagnostic assigns zero to no observed closes, uses the snapshot
account value proxy, and takes the arithmetic mean across wallets and
then dates. It omits unclosed losses, fees of the copier, market depth,
activation history, retention, score versions and execution. Missing
observations are a source of bias. Daily windows overlap. The weekly subset
takes every seventh start anchored on October 11. Even those windows may
share wallets and market regimes. Use frozen cohorts with measured coverage
for decisions. The historical import cannot reconstruct complete as-of data.

```sql
WITH pool AS (
  SELECT snapshot_date AS d, wallet_address, updated_at,
         (score_payload->>'accountValueUsd')::numeric AS capital,
         extract(epoch FROM (snapshot_date + 1)::timestamp) * 1000 AS cutoff_ms,
         row_number() OVER (PARTITION BY snapshot_date ORDER BY score DESC, wallet_address) AS r
  FROM wallet_score_snapshots
  WHERE snapshot_date BETWEEN DATE '2026-10-11' AND DATE '2026-12-03' AND score >= 50
), observations AS (
  SELECT d, r, coalesce(pnl, 0) / capital AS result,
         coalesce(fresh_pnl, 0) / capital AS fresh, leaked, carried
  FROM pool p
  CROSS JOIN LATERAL (
    SELECT sum(net_pnl_usd) FILTER (WHERE closed_at_ms >= cutoff_ms) AS pnl,
           sum(net_pnl_usd) FILTER (WHERE opened_at_ms >= cutoff_ms) AS fresh_pnl,
           count(*) FILTER (WHERE closed_at_ms < extract(epoch FROM p.updated_at) * 1000) AS leaked,
           count(*) FILTER (WHERE opened_at_ms < cutoff_ms AND closed_at_ms >= cutoff_ms) AS carried
    FROM source_trades s
    WHERE s.wallet_address = p.wallet_address AND status = 'closed'
      AND closed_at_ms >= cutoff_ms - 86400000
      AND closed_at_ms < cutoff_ms + 604800000
  ) t
  WHERE capital > 0
), days AS (
  SELECT d, avg(result) FILTER (WHERE r <= 10) AS top_all_closes,
         avg(fresh) FILTER (WHERE r <= 10) AS top_new,
         avg(fresh) AS pool_new, avg(fresh) FILTER (WHERE r BETWEEN 11 AND 20) AS next_new,
         sum(leaked) FILTER (WHERE r <= 10) AS same_day,
         sum(carried) FILTER (WHERE r <= 10) AS carry
  FROM observations GROUP BY d
)
SELECT count(*) AS windows, sum(same_day) AS earlier_closes, sum(carry) AS carry_closes,
       round(100 * avg(top_all_closes), 2) AS top_pct,
       round(100 * avg(top_new), 2) AS top_new_pct, round(100 * avg(pool_new), 2) AS pool_new_pct,
       round(100 * avg(top_new - next_new), 2) AS next_gap_pp,
       count(*) FILTER (WHERE top_new > next_new) AS wins_vs_next,
       count(*) FILTER (WHERE (d - DATE '2026-10-11') % 7 = 0 AND top_new > pool_new) AS weekly_wins
FROM days;
```

## 5. Approximate attribution by source and instrument

This second window uses the first full funding hour after the rule change and
the last complete funding hour available at review. It differs from section
1. Treat starting inventory as a purchase of longs or sale of shorts and
reverse closing inventory at the stored hourly prices. Add signed funding
once and subtract fees once. A source, coin and side present at the start
may close and reopen in the same bucket. It is an exposure group, not a
lifecycle label. The funding records use delayed prices. Missing boundary
records, activity near settlement and timing errors can invalidate the
estimate. Reject unbalanced quantities and independently check inventory.
A zero residual alone cannot detect an omitted position at both ends.
Group the final query by coin or source for attribution, without publishing
wallet addresses.

```sql
WITH bounds AS (
  SELECT TIMESTAMPTZ '2026-12-05 14:00+00' AS lo, TIMESTAMPTZ '2026-12-11 21:00+00' AS hi
), movements AS (
  SELECT account_key, source_wallet, coin, side,
         CASE WHEN action IN ('open','flip_open','add') THEN size ELSE -size END AS qty,
         price, fee_usd AS fee, 0 AS funding, false AS carry
  FROM paper_copy_fills, bounds WHERE created_at >= lo AND created_at < hi AND action <> 'skip'
  UNION ALL
  SELECT account_key, source_wallet, coin, side,
         CASE WHEN funding_time = lo THEN size WHEN funding_time = hi THEN -size ELSE 0 END,
         price, 0, CASE WHEN funding_time > lo THEN amount_usd ELSE 0 END, funding_time = lo
  FROM paper_funding_payments, bounds WHERE funding_time BETWEEN lo AND hi
), inventory AS (
  SELECT account_key, source_wallet, coin, side, sum(qty) AS residual,
         sum(qty * price * CASE WHEN side = 'long' THEN -1 ELSE 1 END - fee + funding) AS pnl,
         bool_or(carry) AS held_at_start
  FROM movements GROUP BY 1, 2, 3, 4
)
SELECT account_key, round(sum(pnl), 2) AS net, round(sum(pnl) FILTER (WHERE held_at_start), 2) AS held,
       round(sum(pnl) FILTER (WHERE NOT held_at_start), 2) AS other,
       count(*) FILTER (WHERE abs(residual) > 0.000001) AS broken
FROM inventory GROUP BY 1 ORDER BY 1;
```

## 6. Other indicators

- For the policy window, filter paper decisions on `created_at` from the
  policy start to the exclusive cutoff. Compare with `policy_fingerprint`.
  Count `open` and `flip_open` separately from adds. The original target
  for rounded orders is at `paper.minOrderAdjustment.originalNotionalUsd`
  inside `raw_payload`. Summed opening amounts are turnover, not peak risk.
- Measure signed execution shortfall on actual size as
  `(price - source_price) * size * sign`, with +1 for buys and -1 for sells.
  Buying covers opening a long and reducing a short. Exclude synthetic
  closes for exchange comparisons. Report partial and missing books separately.
- Join wallet fills by wallet and external ID. Compare source time,
  `received_at` and paper `created_at` by action and by burst. Transaction
  time is a proxy. Measure real execution latency separately.
- For skipped opportunities match source, instrument, side and millisecond
  of opening. Deduplicate source trades, count unmatched and open rows and
  report the share from the largest trader. A source return is not an
  executable opportunity.
- Report contemporaneous selection separately from the inventory. Join
  hourly position records to current wallet eligibility only for a near-time
  diagnostic. Never use today's eligibility to reconstruct an old selection.
- Compare synchronized consecutive snapshot returns with Pearson correlation.
  Account starts, old inventory and pause state differ. Shared events cannot
  serve as independent replication.
