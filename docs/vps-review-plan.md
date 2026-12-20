# December 20 VPS review and implementation plan

**Implementation in progress.** This is the follow-up to the
[December 11 audit](trading-audit.md). Keep live entries off. Preserve all
seven paper histories, their activation times, outstanding exits, funding
and loss limits. Leave the account that reached its drawdown limit in
exit-only mode. Keep existing liquidation rules. Do not reset accounts,
force positions closed, exclude a wallet or change production scoring
based on this review.

The first release should answer one question for every increase in risk.
Could the engine already see that the source had closed that position?
Then prevent those increases, measure the remaining delay and verify that
exits still work. Evaluate strategy changes on fresh accounts only after
the execution and accounting checks pass.

## Phase one implementation status

The deployment readiness check passed for `1938828`, engine `2026-12-20.9`.
After the trading worker restarted at 02:17 UTC, all seven paper cash
balances reconciled. The first check found 207 previous pending funding
exposures, no new pending exposures and no enabled live account.
Production latency and funding coverage still require a new paper week.

| Step | Implemented | Still to verify or implement |
|---|---|---|
| 1-2 | [Read-only weekly report](audit-measurements.md#review-a-paper-week), paper claim and attempt clocks, synthetic split closes under two transactions and an isolated restore. | Measure trace coverage on new data. Earlier decisions lack explicit final-read evidence. |
| 3 | Shared source continuity check at entry, repeat check at live dispatch, separate reasons for closed and unknown. Tests include a close after preparation, a retained source, a partial reduction, corrected history and a pending minimum-size order. | Measure residual races after the last read on new paper data. |
| 4 | Group writes, reuse locked inputs and retry residual paper exits. Limit concurrent source claims, give ready exits bounded priority, renew ownership and reclaim interrupted work. Test mixed traffic, slow snapshot catch-up and tenfold overload. | Measure queue delay on representative production traffic, including reconnects. Investigate sustained overload separately. |
| 5 | Recheck held markets after contention, share concurrent DEX refreshes including failures and retry missing marks once on entry-only pages. Verify independent exits during HTTP 429 responses. | Measure stale rates per signal under real contention. |
| 6 | Instrument the funding observer, retry incomplete exchanges before the hour and compare ten local archives. | Verify new hourly coverage and worker health through a full paper week. Historical corrections require separate independent evidence. |

### Isolated restore and reconciliation

The pre-deployment backup from December 20 at 01:18:40 UTC restored in
65 seconds into a temporary PostgreSQL 18 container with no network or
application services. Revision `4f0e2c167ba9` contained seven accounts,
32 positions, 100,450 paper decisions and 5,533,148 source fills.
No cash epoch differed from its events. All seven active balances matched
their projections within the existing tolerance. The original decision
window reproduced all 851 increases, 96 late parts and 95 early receipts.
No historical receipt establishes that a close was committed in time.

The 207 unsettled exposures all had rates and lacked oracles. Of these,
108 preceded the common window and 99 were inside it. Five hourly
boundaries had no usable market observation. At two others only one
exchange group lacked data. This supports a targeted retry but does not
identify the cause of the missing observations. Historical exceptions
remain pending. No corrections were booked.

On December 20 a server-local check read only the `paper_funding_hours`
table from the ten retained dumps from December 13 at 22:04:51 through
December 20 at 01:18:40 UTC. All 70 missing market and hour combinations
appeared in at least one archive captured after the boundary. None had
a positive finite oracle observed within 30 seconds up to the boundary.
These are snapshots of the same deployment. They provide no independent
feed history for the missing observations.

### First hour on the deployed release

The `2026-12-20.7` trading worker started at 01:48:09 UTC on December 20.
Both worker roles reported heartbeats. All ten requested streams were
connected. Polling and streams together covered every source with open
inventory. The inbox had no pending work, recovery had no stalled sources
and live trading remained off.

At 02:00 UTC, 12 exchange-group samples produced no logged request
failures, retries or timeouts. All 32 exposures across nine markets had
valid oracles. The first eligible risk pass started at 02:01:13.
All 32 were briefly overdue under the one-minute rule. Payment rows
were timestamped at 02:02:02. By 02:02:15 each exposure had a matching
payment and every retained payment had a matching cash event. The 207
older exceptions remained open. The deployed timestamps cannot separate
the history requests from other pricing and database waits. The next
release logs those durations and commit completion separately.

All seven active cash projections reconciled to their events. Each
funding counter differed from its exact SQL event sum by at most
1e-18, within the existing cash tolerance. There were no paper decisions
on this release through 02:05:24. Receipt latency, source checks and
valuation coverage therefore remain unmeasured on that interval.
Review the first day and a full active week per engine version.

### Local seven-account measurements

The [synthetic entry benchmark](development.md#copy-operation-regression-checks)
on December 20 used local PostgreSQL, fixture prices and one source.
The times below cover all paper decisions including skips, measured
from the shared fixture receipt. This benchmark excludes network and
inbox waits. It does not measure exit latency or prove an improvement
over the VPS baseline.

| Entry signals | Decisions | Previous p95 (s) | New p50 (s) | New p95 (s) | New p99 (s) | Previous SQL | New SQL |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 10 | 70 | 0.941 | 0.121 | 0.162 | 0.163 | 416 | 83 |
| 44 | 308 | n/a | 0.344 | 0.603 | 0.630 | n/a | 366 |
| 100 | 700 | 7.990 | 0.717 | 1.399 | 1.430 | 4,151 | 767 |
| 500 | 3,500 | 30.622 | 3.246 | 5.481 | 5.690 | 19,323 | 3,173 |

The table compares the original local run and a full matrix run on
`2026-12-20.7`. In an additional instrumented run before optimization the
100-signal p95 was 6.653 seconds. The 10- and 100-signal decision digests
matched across the instrumented runs. Host load affects wall time.

A separate 44-signal close burst included ingestion, durable claim and
seven held positions. The 308 exits took 215 SQL calls, down from 2,173.
Receipt-to-decision p95 moved from 1.873 to 0.606 seconds. No residual
positions or skipped exits remained. The 500-signal entry burst still
exceeds the two-second target. Keep the final source read, book depth,
age checks and exposure limits in further load tests.

### Mixed execution and recovery

The original consumer blocked a second source while an earlier snapshot
was held for two seconds in a controlled test. Two execution slots with
at most one snapshot let another source complete before catch-up resumes.
The tests also stop a worker after the first page commits, reclaim the
unacknowledged message and verify fees, sizes, cash and one decision per
account and signal. Throttling an entry mark request leaves independent
exits actionable. The affected entry fails closed if both requests fail.

The local `2026-12-20.9` matrix includes ingestion, claims and commits on
seven accounts. One paid ETH opening competes with BTC reductions from a
second source. The receipt-to-decision percentiles below are seconds.
The smaller run used 305 SQL statements and the larger used 2,239.

| Reductions | Group | Parts | p50 | p95 | p99 |
|---:|---|---:|---:|---:|---:|
| 44 | All | 315 | 0.347 | 0.550 | 0.658 |
| 44 | Increase | 7 | 0.658 | 0.694 | 0.694 |
| 44 | Exit | 308 | 0.337 | 0.540 | 0.559 |
| 440 | All | 3,087 | 2.845 | 5.091 | 5.287 |
| 440 | Increase | 7 | 0.909 | 0.943 | 0.943 |
| 440 | Exit | 3,080 | 2.846 | 5.091 | 5.287 |

Both drained without duplicate effects, missing decisions or residual
BTC. Ingestion through drain took 0.713 and 5.621 seconds respectively.
The overload run exceeds the latency target. Seven decisions on one
opening cannot establish entry performance across independent signals.

## Phase two implementation status

The first part of [step 7](#7-make-exposure-and-execution-quality-visible)
adds [marked results and retained risk](development.md#research-data-quality)
to the private quality view. It records allocation evidence and position
IDs going forward. It leaves scoring, order handling, risk limits and
research switches unchanged.

In the seven-day check at 02:23 UTC on December 20, all seven return
series started before their attribution records. Matching the first and
last available inventory and equity samples gave seven reconciliations
within one cent. The earliest match was December 13 at 21:53 UTC.
The [original review period](#what-the-review-established) also reconciled
for all seven accounts within one cent using its full equity endpoints.
Older fills lack position identifiers, so the historical split can be
incomplete even when the total reconciles.

At 02:10 UTC, 26 of 32 held positions had inactive account allocations,
while only one had a retention timer. Position counts alone cannot
establish the share of gross notional. None of the 12,110 sampled records
in that check had source activity recorded. Do not extrapolate current
membership into earlier intervals. Check coverage again after new samples
accumulate.

After deploying `1d3fd77` on December 20, all seven cash balances
reconciled. At 03:01:48 UTC the first four routine samples per account
all included selection exposure, with no missing valuations or unknown
memberships. These 28 samples cannot establish weekly coverage. There
were no new copy decisions since the 02:42 UTC worker restart.

All 32 exposures across nine markets at 03:00 UTC had timely oracles,
payments and matching cash events. The 207 older gaps remained. The
one-minute warning precedes normal settlement here. The first rate
request is eligible at 60 seconds. The settling pass began at 67.04 s
and committed at 74.47 s. The rate batch took 6.29 s, market inputs
0.75 s and the write transaction 0.37 s. Do not attribute this transient
overdue count to missing observations.

The [quality view](development.md#research-data-quality) now groups
execution and funding by engine and path for the selected period. It
flags truncated decision samples. System health reports recent execution
separately. External notification delivery is deferred.

### Existing research page and database

The [controlled trials page](controlled-trials.md) checks data collection
in the connected database, including when registration is disabled.
At the check the VPS had seven paper accounts, no score generations,
selection frames or registered trials and no order books among the last
1,000 execution events. Both research flags and live trading were off.
Continue existing comparisons under Data quality. A registered paper
pair requires new observations and two fresh accounts.

The VPS had 133 enabled sources, two vCPUs, about 3.8 GiB of RAM,
swap in use and about 27 GB available on disk. At 02:53 UTC the worker
heartbeats reported combined API weight of 1,120 in the last minute
and a rolling average of about 709 per minute against a configured
shared budget of 1,100. At 03:01:48 UTC the last minute was 430 and
the 15-minute average was 1,043.5. No throttling was reported. Two
samples cannot establish sustained headroom or a quota violation.

In the [local rehearsal](controlled-trials.md#local-collection-rehearsal)
all nine accounts copied the opening, settled funding and produced a
valuation. All nine decisions had clocks, with books on all nine when
history was enabled and none when disabled.

| Synthetic measurement | History off | History on |
|---|---:|---:|
| Median score and selection pass (ms) | 200.0 | 233.1 |
| History tables per pass, including indexes (bytes) | 0 | 330,957 |
| Last decision on one opening (ms) | 133.4 | 131.7 |
| Disposable test database dump (ms) | 370.1 | 383.1 |

At one pass per ten minutes for 21 days, 3,024 such passes would add
about 0.93 GiB for these three tables alone. Allow another copy for
restore, the existing database of about 6.2 GiB and its growth, order
books, event and trial tables, backups, temporary files and WAL. The
fixture has sparse source history and fixed ranks. One local run cannot
estimate VPS backup duration, additional public API use or production
latency. Keep registration disabled during the current measurements.

The separate seven-account burst test with history off gave p95 of
1.29 seconds for 100 signals and 6.04 seconds for 500. The overload
case still exceeds the two-second target.

### Paired diagnostics and capacity

In the seven-day check, four standard accounts provided 120 matches
where the standard account skipped a reserved market. Counting each
matched experimental part once left 44 parts. The shared-market account
increased exposure on 24, encountered 13 opposite-side and three isolated
margin conflicts and had four other outcomes. This cannot establish a
return difference. Combined margin and gross exposure require new fills.

The [offline replay](controlled-trials.md#offline-capacity-replay) used
synthetic depth. The USD 250 and 1,000 tiers closed on the first attempt.
The USD 2,000 tier needed a new book and closed after one second. At
USD 10,000 only 40 of 100 units entered and 18 remained open. With a
USD 1,000 size cap all four closed on the first attempt. These results
only describe the fixture. They cannot justify a production size cap.

C24 is the first proposed comparison, followed by C72 and B. Registration,
representative load checks, a complete P0 observation week and all three
seven-day windows remain outstanding. No research or trading switches
were changed on the VPS.

The deployment readiness check passed for `91aea0c`. After the trading
worker restarted at 03:17:23 UTC, all seven cash balances reconciled,
all ten requested streams were connected, no exits were pending and all
held sources had coverage. The first seven account samples had complete
valuations and selection exposure. There were no new decisions by 03:19 UTC.
The 207 older funding exceptions remained open.

## Phase three implementation status

The first part of [step 10](#10-test-source-selection-and-concentration-before-changing-scores)
adds [Copy timing](development.md#research-copy-timing) under Forskning.
Select 24 hours, seven days or 30 days. Choose a holding time from 500 ms
to five minutes to compare the share of closures and positive source
results through that duration. The control affects only the display.
The adjacent panel uses actual matched opening clocks, including skips.

Two read-only, rolling seven-day checks on December 20 illustrate the
different populations. At 03:08 UTC, 106 of 133 currently enabled sources
had 1,080 reconstructed closures. Of these, 204 lasted at most ten seconds
and accounted for 0.74% of total positive source results after fees.
At 03:12 UTC, 153 of 1,079 closures matched realtime opening decisions
across 11 sources. No matched position closed before receipt. By the
first decision, 81 had closed. Of those, four had an entry on at least
one account and 77 only had skips. Median opening-to-decision time was
2.73 seconds and p95 was 6.39 seconds.

The two checks use different cutoffs and span engine versions. They
cannot measure the new release in isolation or estimate missed returns.
Current membership can differ from historical membership. Keep these
diagnostics out of ranking.

### Selection, capital and prospective evidence

[Controlled trials](controlled-trials.md#evidence-before-selection)
now compares the selected and unselected groups using durations frozen
with the score generation. The [quality view](development.md#research-data-quality)
shows starting paper capital, reconciled trading returns, visible depth
and missing valuation counts. Funding and price differences retain their
separate denominators. A missing book cannot establish zero liquidity.

After all 18 weeks, the [comparison tables](controlled-trials.md#reading-the-final-comparisons)
show coverage outside the top ten, idle slots, membership changes and
weekly net returns, modeled costs and signed funding. A includes the
seeded random reference, D adds a cash-matched reference and E retains
the current score at every capital tier. The primary rules are unchanged.

On December 20, the disposable rehearsal with 133 synthetic sources and
nine paper accounts verified both collection modes. With history on,
one selected and 132 other sources had timing evidence and both comparison
accounts reported the fixture's USD 100,000 visible ask depth. The last
run measured 327,680 bytes per scoring and selection pass for the three
history tables. One sparse fixture cannot predict production storage or
latency. The separate offline rehearsal ran all three 18-week schedules
with 21 synthetic sources and 2,016 intervals per week. All three reviews
returned `simplify` on deliberately repetitive inputs. These are regression
checks only. No observation week, registration or loss budget was consumed.

Decision history, registration and live execution remain off. Complete the
P0 observation week, capacity checks and the three short comparisons
before enrolling A, D or E. No new filter, score, copy or simulation rule
was introduced. The forward evidence and review remain outstanding.

### Copy timing rollout observations

GitHub CI and the VPS readiness check passed for `1f64ff5`. The paper
worker restarted on December 20 at 03:32:33 UTC. All nine cash balances
reconciled, all ten requested streams connected and there were no pending
exits. The 207 existing funding exceptions remained open.

At 03:43 UTC the preceding hour contained 63 recorded account samples
before the restart, all valued, and 27 after it. The first nine were
complete. At both 03:37 and 03:42 UTC all seven accounts with BTC
positions recorded a stale BTC mark. The two other accounts had complete
valuations. Coverage and account counts changed, so these checks do not
isolate a release effect. At 03:45:16 UTC all nine current valuations had
recovered. No copy decisions had arrived since restart.

The risk loop had no restart. Worker counters showed a combined 1,110
weight in the last complete minute against a shared 1,100 per minute
budget and no rate-limit responses. Aggregate waits cannot establish the
cause of either missed sample. Investigate request budget wait, DEX
response timing and lock waits under [step 5](#5-keep-risk-marks-fresh)
before expanding collection. Keep the existing stale mark guard.

### Risk mark follow-up

The next retained sample at 03:47 UTC had nine complete valuations. In
the six hours ending at 03:54:54 UTC, 45 of 507 retained account samples
reported stale BTC as the first blocking market. Of those, 31 occurred
before 03:00 UTC. No paper copy decisions were recorded in the window.
These are account samples, potentially multiple accounts per pass, and
cannot establish missed trades. The historical records cannot separate
budget wait, network time, other market reads and lock contention.

The approved research release `a2d5cf4` passed CI and VPS readiness
with the previous engine. All 32 funding exposures on nine markets from
04:00 UTC settled by 04:02:08. After the worker restart at 04:04:24,
all nine initial samples had equity and selection coverage, all nine
cash projections matched, all ten streams connected and no exits were
pending. The 207 earlier funding exceptions remained open.

Local regression tests for engine `2026-12-20.10` reproduced a fresh mark
expiring during a five-second pre-dispatch wait and following a failed
attempt. The new clock excludes both waits while rejecting a three-second
transport or a three-second-old exchange timestamp against a two-second
limit. With two DEXs, a delayed second response led to one new BTC request
and reuse of the fresh second market. Tests also cover changes to actual
inventory during pricing, unlocked refresh, missing or repeatedly expired
marks, timeout, and cash accounts without a usable BTC benchmark.

All 19 local burst cases passed. Seven accounts with 100 and 500 entry
signals measured p95 of 1.37 and 5.69 seconds respectively. The overload
case still misses the two-second target. These fixtures do not measure
VPS API contention. After deploying the fix, compare per-pass and account
gap rates with the same held markets and check [worker timings](deployment.md#copy-operations),
exit latency and funding before expanding research.

### Shared API queue follow-up

From 04:04:24 UTC until the 10:25:16 worker restart, two of 74 retained
passes lost all seven BTC valuations (14 of 518). After deploying
`6b5aa78`, all 21 held BTC samples from the first three retained passes
matched the benchmark. Recalculated equity and unrealized P&L agreed to
within one cent. There were no paper decisions in either window.

Ten-second polling exposed a 174-second interval between BTC receipts
that did not appear in the retained samples. Both DEX reads waited about
158 seconds for budget, then took 274 and 281 ms in transport. Exit watch
requested recovery about one second before the responses. This timing is
consistent with an exit page waiting for 120 units while small maintenance
reads could spend everything above 60. The old logs cannot identify the
exact request at the head of the queue.

An isolated Redis test used two concurrent exit pages, two DEX reads,
280 ms simulated responses with 100 units refunded per exit and a
20-unit maintenance request every 75 ms for 14 seconds. At 60 units
initially available, both DEX requests dispatched by 18.52 seconds on
the old version and 4.72 seconds on `2026-12-20.11`. Starting with the
new 120-unit reserve available reduced this to 1.44 seconds. These are
individual synthetic runs. Depleted budgets can still take several seconds
to refill. After rollout compare BTC receipt intervals, slow priority
grants, retained gaps, exit watch progress, maintenance throughput and
rate limits during restart and sustained import traffic.

## What the review established

The VPS ran `d0c75d2` with engine `2026-12-14.2`. The common paper window
ran from 2026-12-14 00:59:13.795831 through 2026-12-20 00:08:08.030597 UTC.
Counts below describe this review. Operational checks and outstanding
funding totals were taken shortly afterwards. Keep private exports, account
amounts and source identities outside the repository.

| Observation | Interpretation and next step |
|---|---|
| 96 of 851 executed opening and add decisions came after the source had closed. The 96 parts came from five reconstructed positions. In 95 cases the recorded receipt of the final closing fills preceded the decision. | A single signal can affect several accounts. Receipt time alone cannot establish database visibility. Reproduce the race in steps 1-3. |
| The IMX source closed after about 1.2 seconds. Paper opened later and one account needed two further exit attempts. | Test entry validity and partial fills independently. A better entry rule must not hide a slow exit. |
| 18,777 realtime decisions had median 2.99 s and p95 16.94 s. Executed increases had p95 7.55 s and executed reductions and closes 39.86 s. | The original count of 18,978 included 201 timed retries with p95 94.75 s. Another 15 retries lacked timing. A GMX burst dominated the exit tail. |
| 580 distinct source signals had an expired recovery entry. 868 account decisions lacked a valuation, including 794 with a stale BTC mark. | Separate late discovery, safety rejections and avoidable delays in steps 4-5. A skip need not be a missed trade. |
| All seven cash balances reconciled. 207 funding exposures across seven UTC boundaries lacked oracles, including 99 in the common window. | Cash equality only covers booked payments. Preserve the old exceptions and prevent new ones in step 6. |
| Exposure groups present at the start explained about 88% and 96% of the two largest percentage losses. More than 97% of both accounts' gross exposure was subsequently outside the active selection. | Attribution by source and market may combine reopened positions. Measure individual lifecycles and test timeouts in steps 7-9. |
| All accounts lost money. One source accounted for more than the net loss on new exposure groups in every account. Top ten beat ranks 11-20 in four of nine overlapping windows. | Concentration and copying costs merit tests. Removing a loser after observing returns gives no tradable rule. See steps 9-10. |
| Daily scores existed. No score runs, selection frames or registered trials were present. Backups existed and swap was in use. | Check research configuration separately from worker health. Measure resource pressure and rehearse recovery in steps 8 and 11. |

## Delivery order

Treat each numbered step as a reviewable change or operational exercise.
Split observation, enforcement and rollout into separate commits. Record
the version, check results, exceptions and decision to proceed for each.

| Priority | Step and deliverable | Depends on |
|---|---|---|
| P0 | [1. Reproducible baseline and regression fixtures](#1-preserve-the-baseline-and-reproduce-the-failures) | Start here |
| P0 | [2. Timing and source-state evidence](#2-measure-the-decision-path-and-observe-closed-positions) | 1 |
| P0 | [3. Shared guard against entries after a known close](#3-prevent-increases-after-a-confirmed-source-close) | 2 |
| P0 | [4. Faster decisions, exit retries and recovery](#4-reduce-latency-without-losing-exits) | 2, test together with 3 |
| P0 | [5. Fresh marks during contention](#5-keep-risk-marks-fresh) | 2, test together with 4 |
| P0 | [6. Reliable hourly funding and an exception register](#6-prevent-new-funding-gaps-and-account-for-old-ones) | 1, test alongside 5 |
| P1 | [7. Attribution, dashboard and operational alerts](#7-make-exposure-and-execution-quality-visible) | 2-6 for complete metrics |
| P1 | [8. Isolated research deployment and data checks](#8-qualify-an-isolated-research-environment) | Prepare after 1, qualify after 3-7 |
| P1 | [9. Paired paper studies and order book replay](#9-test-retained-exposure-minimum-orders-and-market-capacity) | 8 |
| P2 | [10. Prospective ranking and concentration tests](#10-test-source-selection-and-concentration-before-changing-scores) | 8 and the diagnostic results from 9 |
| Operations | [11. Capacity, backup and staged release checks](#11-operate-release-and-recover) | Start with 1, repeat for each release |

## 1. Preserve the baseline and reproduce the failures

1. Record the deployed Git revision, Alembic head, engine, policy fingerprints,
   effective non-secret timing settings, account epochs, available history,
   UTC clock offsets and worker restart times. Compare deployed and intended
   revisions. Check the fill receipt index and research scheduler fix separately
   from execution changes. Deploy neither as an assumed latency fix.
2. Verify a backup and restore to an isolated database without signers or
   network access. Use one read-only repeatable-read snapshot for comparisons.
   Save the query revision, timestamps, row counts, exclusions and export
   digest privately. Flag pruned or revised inputs. Never invent missing data
   to make a rerun match the review.
3. Extend the [audit measurements](audit-measurements.md) with a versioned
   report. Use paper creation time for the original decision cohort, source
   time for lifecycle ordering, trace times for latency and observation time
   for equity. Match execution events to the decision cohort and explain
   any boundary differences. Count account parts, unique source fills and
   source positions separately. Exclude synthetic retries from new signals.
4. Build synthetic fixtures preserving relative times, split sizes, order
   and book depth. Include an IMX-like round trip, a GMX-like close burst,
   simultaneous BTC mark expiry, a missed funding hour, a retained short
   and a liquidation. Run the existing engine first. Record actual behavior
   and which inputs must be synthesized because history is incomplete.

**Acceptance.** The same snapshot produces identical counts and attribution
or an explicit coverage failure. Fixtures expose the late-entry sequence and
partial-exit delay separately. Record the original stopped account's zero
increases, 14 reductions or closes and 24 exit-only skips as a regression case.

## 2. Measure the decision path and observe closed positions

Extend `realtime_execution_inbox_service.py`, `monitor_worker.py`,
`execution_trace.py`, `paper_diagnostics.py` and `copy_health.py`.
The paper inbox claim time currently stays in the inbox row. Pass it
through the current attempt before the completed row is deleted. Keep
the separate live work claim clock and the original first receipt.

- Record source time, first receipt, admission, claim, batch start, pricing,
  lock waits, decision, simulation or dispatch, and commit completion.
  Admission precedes commit. Measure commit completion outside the transaction
  using structured telemetry. Never delay a decision to write diagnostics.
- Use UTC timestamps across processes and monotonic durations within an
  attempt. Relate attempts by signal, part, account epoch and batch. Count
  overlapping fetches once. Retain the reason, quote age and first blocking
  market. Report invalid clocks, missing timestamps and sampling coverage.
- For each attempted increase record what the final database read actually
  saw, including the candidate part, last relevant source event, evidence
  of a complete close, observation time, revision and uncertainty. Store
  compact references in existing diagnostics and live decision records.
  Treat absent fields on older rows as unknown.
- Compare four categories offline. Separate a close visible at the final read, a
  receipt before decision with unproven visibility, a later receipt, and
  ambiguous history. Report actual decisions and what the proposed rule
  would have done. Do not feed reconstructed `source_trades` into execution.

**Acceptance.** Hold an ingestion transaction open across a decision, then
repeat with the close committed before the final read. The reports distinguish
the two. Replays, skips and retries keep their original identities. Compare
outcomes, SQL counts and latency with diagnostics on and off.

## 3. Prevent increases after a confirmed source close

Implement one pure decision in `copy_decision.py` and a shared database
reader. Use `source_fill_ordering.py` and `plan_source_fill` from
`copy_signal_service.py`. Validate source, exact market including DEX,
side, activation and the position lifecycle containing the candidate.

1. Starting with the candidate, examine committed fills in canonical order,
   including part sequence. Prove continuity using signed start position and
   executed size with decimal arithmetic. A later full close, liquidation,
   auto-deleveraging to zero or flip away ends the old lifecycle. A same-side
   reopening starts a new one. A partial reduction alone cannot prove closure.
2. Use the existing wallet, coin and timestamp index. Bound the evidence
   read by the eligible time range and a measured row budget. Include ties
   and detect truncation. Never use a cached current position, a later
   research label or an empty API response as sole proof. Treat a gap,
   correction conflict, malformed sequence or overflow as unknown. Do not
   increase risk while unknown. Keep retries within existing entry deadlines.
3. Run a cheap early check where useful and repeat at the final decision.
   Use a fresh committed view after waits. Revalidate changed inputs and
   rerun the source-time deadline immediately before increasing risk.
   A close that commits after this read remains a race. Measure it and
   prioritize the real exit. Never hold ingestion locks during network I/O.
4. In `paper_trading_service.py`, check before consuming depth or changing
   cash or positions. Clear pending minimum-size work for the ended lifecycle.
   Record one terminal skip, proposed reason `source_position_already_closed`,
   and classify it in `copy_outcomes.py` and `research_quality.py`. Keep
   missing evidence separate from confirmed closure.
5. In `live_copy_service.py` and `live_order_submission.py`, apply the same
   rule before planning a new order and again for every unsent attempt,
   including retries after `prepare_live_order_dispatch` commits. Make the
   last check part of the transition to dispatching. Reacquire required
   locks in documented order. Mark proven unsent work terminal exactly once.
   For possible submissions, reconcile by client order ID before any retry.
6. Preserve reductions, closes, existing reservations and the first part of
   a flip. Allow the new side only after its own checks and confirmed old
   exit. A blocked add must never suppress an exit of an existing copy.

**Acceptance.** Use the [paper and live recorder](development.md#comparing-paper-and-live-decisions)
without a signer. Cover open, add, flip, same-side reopen, split and equal-time
fills, late corrections, stale cache, unknown evidence, account stop, reset,
reselection, crash between prepare and send, duplicate delivery, recovery and
minimum-size waiting. Require zero increases with a proven prior close, zero
false closures on complete valid controls, unchanged exit quantities, no
duplicate dispatch and no consumed depth or fees on blocked entries.

## 4. Reduce latency without losing exits

Start with the [existing burst matrix](development.md#copy-operation-regression-checks).
Extend `backend/tests/integration/paper_burst.py` and
`test_copy_operations.py` through ingestion, durable claim and commit.
Add seven accounts, competing sources, mixed opens and exits, a snapshot,
slow network responses, account refresh, funding and a reconnect. Keep a
case with an already owned IMX-like position even after step 3 passes.

| Measured delay | Implementation if confirmed | Invariant |
|---|---|---|
| Before claim or during snapshot catch-up | Separate slow snapshot processing from ready independent work. Prefer due exits across independent sources and bound concurrent work. | Preserve source order, ownership checks, snapshot catch-up, lease renewal or safe reclaim, retry backoff and fair progress. |
| Before pricing or under locks | Profile allocation loads, SQL calls, event loop lag, connection waits, API budget and batch preparation. Reuse valid requests and shorten transactions. | Keep network reads outside write locks, stable lock order and per-account rotation. Recheck mutable state after every wait. |
| After pricing | Measure fees, positions, quote refresh, book reads, risk checks and per-part work separately. Tune entry group size on measured mixed traffic. | No relaxed risk limits, longer freshness windows, reduced artificial latency or fabricated liquidity. |
| Partial or unfilled exit | Wake the existing recovery loop after committing a pending exit. Use a bounded due queue, fresh depth and backoff with periodic recovery as the durable fallback. | Reserve only remaining size against the original position ID. Never reuse consumed levels, close a replacement, overclose or turn an exit into an opening. |
| Expired recovery entries | Classify first observation, subscription gaps, snapshot overlap, import delay, cursor backlog, lock contention and previous failures. Correct the largest verified cause first. | Retain original age checks and activation. Old exits remain actionable. A correct expiry is a successful safety decision. |

Use `paper_recovery.py`, `paper_liquidity.py` and the existing
`CopyRecoveryRequests` path. The checked-in periodic interval is 15 s,
longer than the 10 s warning for pending exits. Measure wake-to-attempt
time separately from time to full closure. A missing book can prevent
completion even when scheduling works. Live uses its own durable work,
exchange precision, unresolved-order checks and reconciliation.

**Acceptance.** Report nearest-rank p50, p95 and p99 with counts for all
realtime decisions, executed entries and executed exits separately. Break
out retries, recovery, timing coverage, oldest unresolved exit, rejection
reasons, within-signal account spread, SQL per signal and API weight.
Compare identical inputs before and after each optimization.

- Target p95 under two seconds from first receipt to decision for connected
  sources at representative load in each realtime group. Include burst
  days. Verify through a full paper week with activity in each group.
  Silence and insufficient exit samples leave the target unverified.
- In a healthy fixture with fresh replenished depth, retry before the 10 s
  warning. Exercise the alert and continued retries when depth stays absent.
- At ten times the recorded burst, require bounded queues or durable overflow,
  eventual drain, zero lost work, duplicate effects, starvation or deadlocks.
  Report overload latency separately. Reject apparent speedups from dropped
  samples, skipped checks or a rise in unexplained technical skips.

## 5. Keep risk marks fresh

Trace BTC and affected DEX markets through `risk_quotes.py`,
`market_price_cache.py`, `paper_risk_service.py` and paper entry checks.
Measure request start, source time, receipt, cache age, wait for account
locks, time in risk calculation and missing markets after inventory changes.

1. Reproduce expiry before risk, during risk and after lock contention.
   The current path already permits one unlocked refresh. Identify whether
   requests start too early, wait for unrelated markets or exhaust API budget.
2. Coalesce concurrent refreshes by DEX and quote type. Refresh held markets
   ahead of expected expiry when measured load allows. Prioritize exits and
   reconciliation. Keep a bounded refresh outside locks, reload inventory
   and recheck all required quotes before and after risk.
3. Keep mark, mid, oracle and execution book distinct. A stale dependency
   blocks the affected increase and records its reason. Report a gap for
   unpriced equity. Never drop an existing position from the risk calculation
   or publish its last known value as fresh.

**Acceptance.** Verify expiry at the boundary, incomplete tiers, collateral
mismatch, changed inventory, slow DEX, missing BTC, concurrent refresh and
HTTP throttling. Require zero admissions with stale required marks, no
avoidable stale skips with available fresh inputs in the controlled burst,
and timely exits during a quote outage. Compare real gap rates per required
valuation and per unique source signal with the baseline.

## 6. Prevent new funding gaps and account for old ones

**Historical review.** Run the [funding audit](development.md#paper-funding-audit)
on a read-only snapshot and compare separate same-network restored archives.
Track UTC boundary, market, position, account epoch, missing input, payment
count and evidence quality. Distinguish the seven affected hours from the
207 payments. A matching archived observation needs independent provenance
review. Never use a later price, candle or mark to settle an old exposure.
Leave unverifiable rows unresolved and flag affected returns. Any repair
requires a separate reviewed, idempotent reconciliation with before and
after ledgers. Do not book a correction in the diagnostic tool.

**New observations.** The observer in `paper_funding_observer.py` already
samples every eight seconds in the last 30 seconds before the hour.
Instrument scheduled and actual starts, clock skew, worker health, held
market discovery, request and receipt, parse rejection, database commit,
rate arrival and settlement by DEX. Check resource contention and restarts
at affected hours before changing scheduling.

- Reserve bounded sampling capacity, refresh the held set on each attempt
  and isolate a slow DEX. Keep the latest valid pre-boundary oracle.
  Preserve provenance for new rows with additive nullable fields if needed.
  Detect late openings, races with rate recording and interrupted writes.
- In `paper_funding.py` and `paper_risk_service.py`, retry missing rates
  separately. Settle once per position and hour in the correct epoch,
  including partial reductions and positions closed before settlement.
  Keep the one-minute overdue warning and report old and new gaps separately.

**Acceptance.** Test boundary timestamps, missing oracle or rate, outages,
restarts, repeat settlement, reset, liquidation and an exposure held across
the hour then closed. Reconcile cash events, projection, account counters
and booked payments. Require no new missing oracles in a seven-day observation
with held positions and no unresolved payments in a scored trial window.
Report missing coverage explicitly when no market was held.

## 7. Make exposure and execution quality visible

Extend `paper_attribution.py`, `research_quality.py`, the existing
`/paper-trading/quality` and operations responses, `Quality.tsx` and the
System health panel. Keep new response fields optional for old records.

- Reconcile the change in marked equity to realized PnL, change in unrealized
  PnL, fees, signed funding and external movements within one balance epoch.
  Separate opening inventory from new positions by lifecycle ID. Split a
  close and reopening of the same market. Show unassignable legacy amounts
  explicitly and avoid counting a realized liquidation loss twice.
- Show gross marked notional and its share from currently inactive sources,
  duration outside the selection, retained notional-hours, largest source
  and instrument contributions, loss-limit status and pending exits. Use
  observed allocation history. A null experiment timer cannot establish
  that a standard position is active. Label missing historical membership
  unknown and a flat account's percentage unavailable.
- Show confirmed closed-source skips, uncertain evidence, remaining late
  entries, receipt-to-decision percentiles, time to flat, price shortfall,
  partial fills and funding gaps by engine, path and period. Preserve
  denominators and truncation warnings. Keep raw wallet data private.
- Keep the existing 15-minute health view distinct from full-window
  reporting. Route actionable warnings to a configured operator channel
  with deduplication and recovery notices. Test delivery in an isolated
  environment. A dashboard warning alone cannot confirm delivery.

**Acceptance.** Test old and new records, partial data, empty accounts,
multiple policies, account switching, stale responses, permissions and
mobile layout. Tie displayed totals to the baseline. Verify exit-only
persists after restart and permits reductions while blocking increases.

## 8. Qualify an isolated research environment

Follow the [upgrade precautions](deployment.md#controlled-trials-upgrade).
Use a private installation with its own PostgreSQL, Redis, worker identities,
storage and public API budget. Keep live execution disabled and credentials
absent. Keep both research flags off on the existing trading deployment
during its experiments.

1. Apply migrations and the verified scheduler concurrency fix. Enable
   `DECISION_HISTORY_ENABLED=true` on research API and workers. Enable
   `RESEARCH_TRIALS_ENABLED=true` on that API only. Synchronize paper accounts.
2. Verify a fresh complete `score_runs` generation, its `score_run_members`
   and a subsequent `selection_frames` record with correct links. Trace one
   selection through activation, source receipt, action, funding and equity.
   Never retroactively populate these tables from daily snapshots.
3. Measure history growth, backup time, scoring duration, API usage and
   latency with collection on and off. Forecast storage through the full
   trial plus restore space. No automated pruning exists for this history.
4. Rehearse registration, concurrent scheduler checks, cancellation, API
   interruption and restart. Verify a single observation per due step and
   that completed or canceled accounts stop increasing exposure. Monitor
   remaining exits. A stopped API cannot enforce the end time.

**Acceptance.** Require the P0 checks, aligned valuations and source inputs,
complete decision history for the planned cohort, a recorded budget and a
successful dry run. Archive the protocol hash, seed, versions, cost model,
eligibility, exclusions and review thresholds before enrollment.

## 9. Test retained exposure, minimum orders and market capacity

The original experiments shared 4,175 matching source parts with the newer
control. Starting state, relative processing time and fills still differed.
Use [controlled trials](controlled-trials.md) with fresh, equally funded,
flat pairs and one changed rule. Run only one dashboard trial per database.
Prioritize retained risk before the long ranking tests because the largest
observed losses came from existing inventory.

| Order | Test | Outcome to inspect |
|---|---|---|
| C24 | Standard source exits vs a 24-hour continuous absence from selection | Primary difference in worst rolling 24-hour return. Check forced completions, retained notional-hours, fees, shortfall and deadline delay. |
| C72 | Repeat with 72 hours and a fresh control | Use its own paired difference. Reselection cancels the timer. Verify partial exits, missing prices and re-entry after reselection. |
| B | Standard minimum opening vs `wait_for_minimum` | Seven-day net return, excess size, delayed and missed openings, turnover, fees and drawdown. Verify a closed position cannot renew waiting work. |
| Shared market | Inspect `share_cross_market` decisions matched to reserved-market skips in the control | Count actual additional executions, conflicting sides, margin and combined exposure. If there are enough opportunities, register a separate paired protocol before testing. This is outside the current dashboard studies. |

Allow at least three seven-day windows for C24, C72 and B. Repeat separately
if evidence is sparse. Require an actual timeout execution to assess realized
exit costs. An overdue sample alone can document delay. Without relevant
events, mark the rule untested. Even one valid pair is diagnostic only.

**Capacity replay.** Separately replay identical recorded order books and
arrival times at USD 250, 1,000, 2,000 and 10,000. Use independent simulated
depth per account, realistic precision, order limits, IOC partials and
replenishment. Compare requested and filled size, weighted execution price,
residual size, time to flat, margin, liquidation and net marked outcome.
If depth was never recorded, collect it prospectively or label a synthetic
stress test. A five-minute ranking stream cannot reconstruct a one-second
trade. Evaluate smaller size caps offline when depth is insufficient.

## 10. Test source selection and concentration before changing scores

Keep the existing score, minimum-size and cost coverage caps as the baseline.
Build a read-only feature report alongside `wallet_score_service.py` and
`selection_study.py`. Use information received before each selection.

- Measure holding-time distributions, share of profit from trades lasting seconds,
  fraction already closed at observed copier delays, available depth,
  late entries, implementation shortfall, funding and copied net returns
  by capital tier. Avoid charging execution costs twice. Report missing
  outcomes and uncertainty for thin histories.
- Compare all candidates on the same eligible universe and observation
  cadence. Track inactive slots, churn and coverage of unselected wallets.
  Never give an unobserved wallet a zero return by default. Keep features
  requiring realtime depth out of selection until comparable data exists
  for controls. Use the high-frequency replay for those features.
- Run A against ranks 11-20 with seeded random portfolios as an offline
  diagnostic. Run D for correlated group caps vs equal weights and E for
  shrunk returns vs low cost with the current score as a reference. Register
  a separate candidate for any new speed or liquidity filter. Do not tune
  on the five observed late lifecycles or exclude the worst wallet by name.

**Decision rule.** Use the [registered forward protocol](controlled-trials.md#forward-comparisons)
for each of A, D and E. Each needs 18 weekly blocks including calibration,
12 validation weeks, a gap and four reserved weeks. Sequential execution on
one database requires at least 54 weeks for all three if all proceed.
Review after each study and drop unsupported complexity. No engineering
fix depends on waiting for this evidence.

Require at least 100 candidate source closures in validation, two market
regimes, the protocol's coverage and confidence bounds, positive net and
incremental results on validation and holdout, and losses within the
predeclared budget. Stress doubled slippage, observed p95 delay, missing
liquidity and removal of the best source or week. Keep rejected trials.
Insufficient evidence means continue paper or simplify. Promote any
successful rule only through a separate shared-engine change and fresh
validation.

## 11. Operate, release and recover

### Capacity and recovery

- Sample at idle, during bursts, scoring and backups over a full week.
  Correlate CPU, run queue, memory pressure, swap in/out, disk latency,
  free space, database waits, connection pool saturation, API throttling
  and queue age. Compare [PostgreSQL statistics](deployment.md#query-statistics)
  as deltas per 1,000 source events. Swap occupancy alone cannot justify
  resizing. Reproduce the bottleneck and compare the same load on a larger
  isolated host before recommending a VPS change.
- Monitor discovery successes, newest receipts, score freshness, required
  subscriptions, exit polling, source coverage, stalled pages, worker
  heartbeats and backup age. Test missing heartbeat and notification recovery.
- Verify [backups](deployment.md#backups) by restoring a recent dump and an
  encrypted off-host copy in isolation. Record recoverable data age, restore
  duration and available disk against agreed limits. Verify schema, counts,
  balances, pending work and authenticated dashboard reads. No exchange
  connections during restore. Escalate a failed restore before migration.

### Regression suites to extend

Use the existing [integration tests](../backend/tests/integration) and add
the cases described in each step. The first failing test should reproduce
the confirmed-close sequence with the close committed before the final read.

| Steps | Starting files |
|---|---|
| 1-3 | `test_realtime_execution_inbox.py`, `test_copy_control.py`, `test_live_copy_lifecycle.py`, `test_live_safety_characterization.py`, `test_wait_for_minimum.py` |
| 4 | `test_copy_operations.py`, `test_live_copy_work_queue.py`, `test_paper_liquidity.py`, `test_fill_catch_up.py` |
| 5-6 | `test_marked_risk.py`, `test_shared_info_budget.py`, `test_funding_observer.py`, `test_paper_ledger.py` |
| 7-8 | `test_research_quality.py`, `test_paper_performance.py`, `test_research_trials.py`, frontend `Quality.test.tsx` and `Trials.test.tsx` |
| 9-10 | `test_retained_study.py`, `test_rounding_study.py`, `test_paper_experiments.py`, `test_ranking_study.py`, `test_strategy_scoring.py` |

### Checklist for each release

- [ ] Keep changes additive. Test upgrades from the deployed revision and
  from an empty database. Rehearse the receipt index build with writers
  stopped. Measure disk and lock duration. Update readers before requiring
  new fields and preserve unknown values on legacy rows.
- [ ] Follow [Changing Copy Behavior](development.md#changing-copy-behavior).
  Bump `COPY_ENGINE_VERSION` for changes to copy, scoring or simulation.
  Record effective settings in the policy fingerprint. Review both engines,
  update `PARITY_REVIEWED_ENGINE_VERSION` and maintain `PARITY_GAPS` for
  every unshared standard rule. Keep experiment settings separate.
  Update architecture, risk model, feature docs, runbook and changelog.
- [ ] Run [project checks](development.md#test-suites) for affected components,
  including lint, format, types, compile, tests, coverage and build. Run
  `infra/run-integration-tests.ps1` with disposable Postgres and Redis,
  repeat with `-PaperBurst` for execution work, and run
  `bash infra/test-operations.sh` for deployment changes. Exercise the live
  recorder, queue recovery, ledger, risk, funding and research suites.
- [ ] Replay anonymized inputs, compare the proposed rule without applying
  it, explain every new rejection and verify positive controls. Run a private
  paper canary with new flat accounts before updating existing workers.
  Keep the original account histories and mark every policy boundary.
- [ ] Outside active study windows, take a verified backup and follow the
  [deployment checks](deployment.md#copy-operations). Verify both worker
  roles, current marks, recovery completion, ledger equality, slot coverage,
  pending exits and the first funding boundary. Review again after 24 hours
  and seven days. Compare like-for-like counts, policy and actual sample
  coverage before declaring an improvement.
- [ ] Stop rollout for a known-closed increase, duplicate order, missed
  exit, unexplained ledger residual, invalid mark admission, uncovered
  position or new unresolved funding gap. Block affected new risk while
  preserving exit and reconciliation paths. Investigate latency regressions
  before expansion. Preserve evidence and all post-deploy movements.
- [ ] Roll back only to a compatible application with safe entry controls.
  If the prior version can repeat the incident, keep entries stopped and
  fix forward. Never downgrade away history, blindly restore over newer
  movements, replay an uncertain order or clear a loss stop to resume.

**Completion evidence.** Record the release SHA, schema, policy, interval,
denominators, before and after results, failed cases, recovery drill and
remaining exceptions. Keep engineering acceptance separate from research
outcomes. Live readiness still requires fresh reconciliation, resolved
parity findings, rejection, disconnect, uncertain-order and close-all drills,
tested alerts, a documented loss budget and explicit human authorization.
