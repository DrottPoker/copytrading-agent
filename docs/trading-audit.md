# Trading audit and implementation plan

Reviewed on 2026-12-11 against `16ed04e` and schema `d4e6f8a0b2c3`.
Findings describe the audited revision. Progress notes track later fixes. Production
account amounts and source identifiers are kept outside the repository.
[Measurement queries](audit-measurements.md) describe the evidence and its limits.
The [December 20 follow-up](vps-review-plan.md) sets the next implementation
order and acceptance tests using observations from the newer engine.

## Decision

Keep live entries off. Preserve the running paper histories. Start a new,
flat control only after the accounting and execution gates below pass. Rank
changes can wait. A source may be profitable, lose its advantage in copying,
or remain a large exposure long after it drops out of the selected ten.
Measure those effects separately before changing weights.

The audit covered discovery, imported trades, ranking, selection, WebSocket
and polling, recovery, both execution paths, performance, the dashboard,
tests, deployment and backups. Read-only production evidence covers paper.
There were no live orders, fills or reconciliation runs to validate against.
No order was sent, backup restored, external account accessed or deployment
performed. Findings describe this revision and the records available then.

Keep the shared decision code, exit-first handling, notional caps, source
activation times, durable order identities, live dispatch fence, uncertain
order lookup, scoped reconciliation, resumable close-all, migrations and
experiment isolation. Improve these incrementally. A rewrite would discard
valuable regression coverage.

## Sequence and release gates

Each numbered item is a reviewable change with its own acceptance test.
P0 blocks reliance on new results or live use. P1 establishes measurement.
P2 tests hypotheses. Operations work can run alongside P0. Keep existing
history readable. For every behavioral change follow
[Changing Copy Behavior](development.md#changing-copy-behavior), including
engine version, parity review, gap registry, tests and docs. Never silently
relabel a historical run. Apply additive migrations first, compare projections
in shadow mode and retain the prior reader until reconciliation passes.

| Order | Primary responsibility | Deliverable and release gate |
|---|---|---|
| 1-3 | Persistence and worker | Cash reconciles, replay progresses, partial exits remain actionable |
| 4-6 | Risk and execution | Fresh valuations, deterministic sizing and conservative fills |
| 7-8 | Data and analytics | Point-in-time records, identical replay and attributable returns |
| 9-10 | Research and trading | Paired experiments, frozen evaluation and a written stop decision |
| 11-12 | Operations and UI | Measured latency, recovery drill, independently verifiable status |

### 1. P0 - Prevent lost account updates and reconcile balances

**Reproduced at 16ed04e.** In [paper_trading_service.py](../backend/app/services/paper_trading_service.py)
`process_paper_copy_fills` loaded ORM accounts, awaited market data, then
selected them again with `FOR UPDATE`. The session reused the loaded objects.
Locking serializes database writers but leaves the earlier attributes in
memory. The advisory lock is per source. Two different sources share a cash
balance. A local Postgres test using the real account loader, source locks and
`apply_account_fee` produced 998 instead of 994. The production ledger also
differs from stored cash on three accounts. The cause of those historical
differences cannot be assigned from the available evidence.

**Progress in engine 2026-12-11.** The concurrency fix and regression tests
cover the stale account and position reads in items 1 and 2. Two independent
writers now leave 994 in cash and 6 in fees in the reproduction. Tests also
cover a pause, a reset and restart, a source leaving the pool, a duplicate
fill, concurrent funding, liquidation and replacement during reconciliation.
The [transaction boundaries](architecture.md#paper-copy-simulation) changed.
Mark quality and completeness still need the work in section 4.

**Implemented in engine 2026-12-11.2.** Items 3 and 4 now have a shadow cash
ledger, account-local entry blocking, immutable identities, new epochs on
reset, archival and orphan quarantine. The service keeps the original cash
reader while comparing it with the projected balance. An isolated upgrade
from the audited schema preserved a deliberate USD 1 mismatch and separated
41,248 synthetic orphan funding payments. The migration cannot reconstruct
unrecorded historical events or prove which writer caused an earlier loss.
No historical balances have been adjusted. The
[deployment checks](deployment.md#paper-ledger-and-replay-upgrade) remain
necessary before relying on any production results.

1. Load only immutable keys for preflight. End that transaction before I/O.
   In a fresh short transaction lock source then accounts in stable order,
   reload accounts and positions, recheck status, activation, policy,
   idempotency, market ownership, marks and capacity. Discard stale work.
   If a session is reused, refresh clean objects with `populate_existing`
   before mutation. Keep pending writes out of that refresh.
2. Regression test with two independent sessions and a barrier. A reads 1000.
   B locks another source, debits 4 and commits. A locks, must see 996,
   debits 2 and commits. A third reader must see 994 and fees 6. Repeat for
   pause, reset, funding, liquidation, two sources and the same fill twice.
3. Give accounts an immutable ID and each reset an epoch. Store an opening
   balance, external changes, signed realized movements, fees, funding and
   adjustments with unique event keys in the same commit as the fill.
   Derive cash from these and equity from cash plus marked inventory. Compare
   before enabling a new reader. Alert on unexplained differences over one
   cent, stop new exposure on the affected account and keep exits available.
   Require exact decimal equality at ledger precision in tests. Investigate
   existing discrepancies per event before any audited correction.
4. At audit time `delete_paper_trading_account` omitted funding. The schema only cascaded
   equity snapshots. Three retired keys still had 41,248 funding rows, 39
   allocations and three generic account mirrors. Key creation checks the
   paper table alone. `load_paper_source_performance_rows` joins by key and
   accepts all funding when the reset is null. Archive instead of reusing
   identities. Quarantine unmatched rows in a reviewed migration, add foreign
   keys and verify deletion, recreation at the same amount and reset with
   open inventory. Keep an audit trail. Never delete records to balance sums.

### 2. P0 - Guarantee progress in recovery

**Confirmed at 16ed04e.** The paper recovery anchor was the oldest open
position minus five minutes, otherwise the latest processed source time
minus five minutes. The worker only requested the first 1,000 rows. An
unchanged anchor returned that page on every pass. A source with 1,879 rows
had its first page end on November 30 while data extended through December 11.
The remaining 879 rows are outside this replay page. Realtime, eligibility
and the flat watcher are separate, so this does not establish 879 lost orders.

**Implemented in engine 2026-12-11.3.** [Replay](../backend/app/services/paper_recovery.py)
stores each page before pricing and clears it in the decision transaction.
[PostgreSQL regression tests](../backend/tests/integration/test_paper_copy_activation.py)
cover 3,001 tied timestamps, restarts on each page, late data, corrections
committed out of order, source rotation, separate activation times, both
parts of a flip and exit retries after input retention. Corrections can
supersede pending inputs. Completed fills are never reversed automatically.
Section 3 covers partial IOC remainders.

- Persist a discovery cursor per source using a stable ingestion sequence,
  plus account, activation and event-part completion keys. Use keyset pages,
  a fixed high-water mark per pass, bounded work and round-robin fairness.
  Order business decisions by source time and exchange tie breakers. Handle
  late inserts and corrections via the ingestion sequence and an overlap.
  Commit cursor movement with decisions or durable pending work. Persist
  retryable exits separately so they survive progress and restarts.
- Prioritize exits. Keep watching flatness independently. A terminal skip
  needs an explicit reason. Never revive stale entries during recovery.
  Track oldest pending exit, replay age, duplicate rate and no-progress passes.
- Test 3,001 fills, more than 1,000 at the same time, a late older fill,
  an open position older than retention, two accounts starting apart, flips
  and a crash at each page boundary. Every in-scope component must have
  exactly one result or a visible retry. No source may starve.

### 3. P0 - Make liquidity and exits consistent

**Original finding.** One book per coin is loaded for a batch. Each call to
[simulate_ioc_fill](../backend/app/services/paper_execution_simulator.py)
walks that original book anew. For six distinct simultaneous SOXS close
events each account recorded six partial fills of 0.6 at the same price and
limit in one transaction. This is consistent with reusing displayed depth.
Historical replenishment cannot be determined. Missing books permit a fallback
execution price. Manual and recovery exits also have distinct pricing paths.

**Implemented in engine 2026-12-11.4.** [Liquidity accounting](../backend/app/services/paper_liquidity.py)
shares residual levels across transactions and uses exchange milliseconds
as the available snapshot identity. [PostgreSQL tests](../backend/tests/integration/test_paper_liquidity.py)
exercise the six-order fixture on two accounts, duplicate delivery, older
books, residuals, manual intervention, partial flips and hard-stop recovery.
The summary reports depletion and observed pricing gaps. Live submission
is unchanged. Historical depth and partial exit intents cannot be rebuilt
reliably from the old rows. Validate new observations after deployment.

- Track available depth by simulation account, market, side and book sequence.
  Consume it once per level across that account's decisions. Separate paper
  experiments each receive a fresh independent copy. Use sequence, exchange
  timestamp and receipt time. Refresh an expired book outside the lock and
  revalidate the plan. A missing book cannot certify a fill. Record an
  unavailable entry, retain exit work and make any fallback model explicit.
- Record requested, accepted, filled, residual and canceled quantity by
  intent. Distinguish a deliberate source reduction from a partial fill of
  a full exit. Retry only the residual against current inventory and fresh
  liquidity. Bound the effort, alert on age and reconcile before retry.
  Preserve reduce-only behavior. Do not retry an uncertain live submission
  without an authoritative lookup of its existing client order ID.
- A partial `flip_close` can retain its terminal action while size remains.
  Close a round trip only at zero remaining quantity. Block the opposite
  leg until flat. Persist the paper hard stop until flat even if drawdown
  recovers after a failed close. Today `run_paper_hard_stops` rechecks the
  threshold on every attempt. Exercise partial fills, missing prices,
  a rebound, restart and manual intervention.
- Acceptance fixture with six orders and 0.6 available gives at most 0.6
  total fill per account until a new event supplies depth. A repeated
  event cannot consume it twice. Report depletion and unpriced time.

### 4. P0 - Separate price types and run risk on current inventory

**Implemented locally in engine `2026-12-12`.** See the
[market simulation](architecture.md#paper-risk-and-market-simulation)
and [regression cases](../backend/tests/integration/test_marked_risk.py).
Execution references, marks, book fills and funding observations have
separate roles. Loss checks use current inventory on each entry and risk
pass. The chart keeps its own cadence. Funding uses frozen hourly inventory,
including closed positions. A late rate can settle once. An absent oracle
remains visible and unresolved. Live funding requires unique attribution.

Before comparing strategies, check pending hours, receipt ages and missing
DEX metadata on the VPS. Compare sampled funding and tier transitions with
observed exchange events. The bounded pre-hour oracle is an estimate.
Do not infer exchange liquidation priority or fills from observed depth.

### 5. P0 - Bound sizing error and validate collateral

Engine `2026-12-12.2` restricts entries to verified standard or unified
USDC sources. [Source state](../backend/app/services/copy_signal_service.py)
rechecks [account mode](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes)
and DEX metadata on each batch, since engine `2026-12-23` from a read at
most 15 seconds old. Keep portfolio margin and other collateral
disabled until borrowing, valuation and eligible balances can be validated
against exchange examples. Exits require no source equity.

[Shared sizing](../backend/app/services/copy_decision.py) checks exposure
after lot, price and buffered minimum adjustments. The order audit separates
proportional targets, wire values and fills. Check both positive excess
and margin share. Property tests cover directional exposures, outstanding
orders, coarse lots, collateral changes and small residuals after flips.

The optional `wait_for_minimum` paper experiment follows a fresh opening
through consecutive adds. Compare it with a new control under the same
source selection, starting balance, activation, policy version and observation
window. Include missed trades, partial fills, net results after costs,
drawdown, excess and entry latency. Replay correlated market moves and
verify capacity under stress before considering any change to live sizing.

### 6. P0 - Create a credible live-equivalent control

Engine `2026-12-12.3` makes exclusive market ownership the paper default.
Same-side cross sharing requires an explicit experiment. Increases require
source margin terms. Partial exit minimum and book slippage now match live.
[Parity gaps](../backend/app/services/copy_parity.py) describe remaining
differences in submission, reconciliation, fills, residuals and risk.

[Control tests](../backend/tests/integration/test_copy_control.py) compare
paper to a recording live submission boundary. At mid 100 and ask 100.15,
10 and 20 bps produce different policies and zero and one filled unit.
Cases include unconfirmed reservations, partial fills, missing settings,
retained exits and duplicate delivery. The live safety suite covers
restarts, uncertain dispatches and exchange fill reconciliation.

Before comparing performance, start fresh paper accounts at equal balances
with identical sources and activation times. Use standard ownership in
both and enable only `wait_for_minimum` in the second. Review input
fingerprints and missing trades. Do not mix earlier shared inventory
with this comparison. Historical score reconstruction remains in step 7.

### 7. P1 - Record what was known at each decision

The original daily backtest leaked later scores, substituted evaluable
wallets and used present inputs. The corrected diagnostic uses the prior
UTC day and reports gaps. [Decision studies](development.md#decision-studies)
add opt-in generation and allocation history, prospective observation and
offline replay. Existing experiments have no retroactive evidence. Before
operational use, measure database growth, observer coverage and latency
on an isolated run. The report replays recorded decisions. A counterfactual
execution simulator and execution-stage clocks remain outside this study.

1. Append a score run, data cutoff, completion time, universe membership,
   admission reason, each candidate's features and freshness, score, policy,
   rank, eligibility, retain/drop reason and actual slot. Store both observed
   and effective times. Index by run, wallet and availability. Keep daily
   summaries as derived views. Store immutable account and source lifecycles.
2. Require all inputs to have been available **before** the simulated
   decision. As a temporary diagnostic use the previous completed UTC day.
   Never backfill with present equity or fee terms in a confirmatory test.
   Freeze selection before measuring coverage. Publish missing and censored
   outcomes. Keep observing a sampled control group and archived selections
   through the entire horizon. Flag incomplete imported histories, unmatched
   exits, pre-existing positions, inactive intervals and data-source outages.
3. Keep a reproducible manifest of source fills, score inputs, market data
   and time boundaries. Use a strict replay clock. Append a huge profitable
   future trade in a fixture and assert all earlier scores, orders and
   selections remain byte-identical. An open loss must affect end equity.
   Compare the same run twice with identical manifests and seeds.

### 8. P1 - Attribute performance and skipped opportunities

Engine `2026-12-13.1` adds a shared entry deadline, execution clocks,
policy boundaries, attributed equity, opening coverage and a
[fixed-request replay](development.md#paper-attribution). The checklist
below describes the original audit. Further validation needs forward
depth coverage, storage and latency measurements, and comparison of the
approximate branch with a full alternate policy run. Previously collected
data cannot supply these clocks or missing books.

- Store event times for exchange fill, first receipt, queue admission, pricing,
  decision, submission, confirmation and actual simulated execution. Store
  monotonic stage durations for latency. `load_execution_market_prices`
  already sleeps for configured latency. `filled_at` uses source time and
  `created_at` defaults to transaction time. Neither measures confirmation.
  Add a decision-time deadline in addition to the ingestion check and
  existing live intent TTL. No deadline should suppress an exit.
- At each policy boundary snapshot cash, inventory, accrued funding, marks,
  pending orders, loss windows and selection. Tag carried positions with
  origin policy and current exit policy. Track retained exposure separately.
  Report total return, return since policy switch, peak drawdown, worst
  rolling loss, time underwater, turnover, gross/net and concentration by
  direction, source, coin and common underlying. Split realized, change in
  unrealized, fees and signed funding. Reconcile their sum to equity change.
  Execution shortfall is already in fills. Do not subtract it twice.
- Keep each skip reason and original requested size, with a lifecycle ID.
  Group scale-ins and partial exits. Compute fill and rejection ratios per
  eligible opening, not all source events. For a missed trade record the
  next executable book and simulate its entire path in an isolated branch
  of the same account. Include displaced trades, conflicts and risk pauses.
  Unknown liquidity stays unknown. Do not promote a wider price limit on the
  basis of profitable source fills alone.
- For historical data show portfolio marks and data quality together. The
  standard account displays cash plus unrealized PnL. Persisted allocation
  amounts use the cash-like account field while entry sizing uses marked
  equity. Use one explicit valuation in the API and UI. Show margin usage
  and notional headroom separately. Mirror pause, exit-only, disabled and
  pending-close states. Test a falling open position with rising cash.

### 9. P2 - Test selection separately from sizing

[Study A tooling](development.md#ranking-study) is implemented for
isolated research. The weekly protocol fixes rank order, flat starts,
costs and all draws before collection. It reports differences from active
subscriptions, paired net returns, drawdown and exclusions. No ranking
advantage is established without prospective observations.

[Study B tooling](development.md#rounding-study) enrolls a fresh paper
pair and compares recorded fills and skipped openings on a fixed window.
It checks input alignment and reports executed excess separately from
order excess. Existing experiments cannot supply a prospective baseline.
Run on an isolated paper deployment and review coverage before drawing
conclusions.

[Study C tooling](development.md#retained-risk-study) compares the
standard exit policy with one timeout per fresh pair. It reports sampled
retained hours, marked downside and realized exit costs. Run 24 hours
first and 72 hours in a separate trial. Engine `2026-12-13.2` protects
against stale deadlines on reselection. No timeout is promoted to live.

[Study D tooling](development.md#diversification-study) freezes groups
before a forward ranking week using the preceding week's common tape.
The experimental cap is 25% of initial equity per connected group.
Inspect coverage and the comparison at equal cash before attributing a
change in downside to diversification. These settings are research choices.

[Study E tooling](development.md#selection-study) freezes the current
top ten and two alternatives from a completed earlier week. The primary
test compares shrunk returns with low cost at USD 1,000. USD 250 and
10,000 test sensitivity to minimum orders. Check exclusions, turnover,
funding and exposure shares before interpreting differences. Two
successive weeks without an incremental gain flag a comparison for
rejection. Real forward evidence remains open.

Run these comparisons in order. Settings below are proposed research
choices. Freeze them in a manifest before observing the test period.

| Study | Fixed conditions | One change | Decision metric |
|---|---|---|---|
| A. Ranking | Same eligible universe, ten-slot budget, turnover and execution rules | Current top ten vs ranks 11-20 and 1,000 seeded random selections | Paired weekly net equity return and downside |
| B. Rounding | Same selected wallets and fills, fresh equal balances in each pair | Minimum opening vs accumulated target from item 5 | Excess notional, net return, missed trades, drawdown |
| C. Retained risk | Same entry policy and identical flat starts | Follow source vs existing retained-source timeout experiment at 24 h, then a separate 72 h trial | Time held, tail loss and forced-exit costs |
| D. Diversification | Same selection pool and risk budget | Equal shares vs capped clusters of similar exposures | Worst week, drawdown, net return and largest source contribution |
| E. Selection features | Same capital, costs and turnover | Current score vs a simple cost screen and then a shrinkage estimate of copied returns | Out-of-sample net return after costs |

Use the existing paper experiment infrastructure for B and C. A second
account currently shares source selection, so A, D and E need independent
selection state. Do not compare live subscriptions against slow historical
polls. Capture comparable data or run all variants on a common delayed
stream with identical observation rules. Record the excluded share. Reserve
live slots and API capacity for real exits. Run large resamples offline on a
read-only export. No new VPS workers are needed for random portfolios.

For D, estimate co-movement from aligned, marked source returns known at
selection, plus overlap in market and signed exposure. Require enough
overlapping observations, shrink noisy estimates and stress a common shock
when coverage is sparse. Predefine the cap and leave unused budget in cash.
For E, compute virtual copied returns at each capital tier. The current
shared score uses one reference amount or the largest active live account.
Shrink short records toward the eligible group. Check concentration by
wallet family, market, time and direction. Include turnover and copy costs.
Discard features that fail successive held-out periods.

### 10. P2 - Define when to stop or advance

[Controlled trials](controlled-trials.md) implement the comparison register
and an automatic paper review. A, D and E use forward blocks. B and C remain
single-pair diagnostics. The execution stresses use delayed observations
and modeled costs. Real liquidity, operational drills and independent
human approval remain separate evidence requirements.

1. Use existing data for diagnostics. Freeze one candidate and one primary
   comparison before new data arrives. Use expanding training windows,
   a gap at least as long as any overlapping forward label, and untouched
   subsequent test blocks. Keep a final holdout. Log each trial, including
   rejected variants. Repeated tuning restarts the holdout.
2. A proposed first review is after 12 non-overlapping weeks and 100 closed
   source lifecycles, whichever takes longer. These are review minima,
   not proof of significance. Keep collecting if there are too few
   independent market regimes, a large coverage gap or wide intervals.
   No claim of independent samples from wallets copying the same market.
3. Compare marked equity after fees, funding and execution. Report against
   cash and a risk-matched passive benchmark for context. Resample paired
   calendar blocks with wallets kept together. Report a 95% interval and
   sensitivity to block length. Adjust for multiple comparisons if several
   variants are eligible for promotion. Re-run without the best wallet and
   week, with doubled observed slippage, p95 delays and missing liquidity.
4. Require positive net performance and a positive lower bound on incremental
   return against the predeclared control, within a pre-agreed absolute loss
   budget under stress. A tiny sample, dependence on one source, uncovered
   losses or a failed engineering gate means continue paper or simplify.
   If ranking adds no measurable value, retain only the simplest defensible
   filters and retest. Cash is a valid outcome.
5. Before considering real funds require zero unexplained balance differences,
   no unresolved parity findings, a successful recovery drill, fresh
   reconciliation, alert delivery and a documented loss budget. Simulate
   exchange rejection, stale marks, disconnects, pending orders and close-all.
   Require separate human authorization. No automatic live promotion.

### 11. Operations - Lower contention and observe actual delays

Local implementation and measurement, 2026-12-13:

- [Copy operations test](../backend/tests/integration/test_copy_operations.py)
  uses three accounts, a synthetic page of closes without positions, then
  the same delivery in a new session. PostgreSQL counted 900 decision lookups
  before batching and 2 afterwards for 100 new fills (9,000 vs 20 per 1,000
  normalized). A separate 1,000-fill page and replay also took 2 lookups.
  All 3,000 expected skips were recorded once. In one local run p95 from the
  injected first receipt to the decision was 466 ms for this larger page.
  Both deliveries together took 2.59 seconds through commit. The two clocks
  measure different things. No production transport, order placement or
  real liquidity is represented here.
- The concurrent refresh case also exercises a booked partial exit, duplicate
  delivery and a cold account mirror. The unchanged refresh case verifies
  physical row versions. Copy rules and policy fingerprints are unchanged.
- See [deployment](deployment.md#copy-operations) for the diagnostic window,
  deployment guards and restore drill. Local results leave the following
  production checks open: recorded mixed bursts with real execution costs,
  priority under contention, disk and swap trends, alert routing, verified
  encrypted off-host recovery, downtime and loss budgets, access review and
  authenticated dashboard smoke tests. Keep live promotion separate.

Original objectives and baseline:

- The paper mirror upsert accounted for about 63% of cumulative statement
  time in the observed Postgres statistics, including potential lock waits.
  Roughly 51 million single-fill lookups occurred since the statistics reset.
  Profile transaction traces before blaming CPU or adding infrastructure.
  [refresh_copy_allocations](../backend/app/services/paper_trading_service.py)
  previously rewrote unchanged accounts and allocations. Move projection
  writes to changes, batch keys, skip unchanged rows and prefetch decisions
  per page. Keep unique constraints as the concurrency guard. Compare
  `pg_stat_statements` deltas per 1,000 new events on the same recorded burst.
- Priority budget goes to exits and reconciliation, then entries, then
  scoring and discovery. Keep one stable account lock order. Fetch network
  data outside business transactions. Test with 10x a recorded burst,
  a reconnect and a concurrent refresh. Initial targets are zero lost or
  duplicated events, zero deadlocks, at least 90% fewer redundant lookups
  and p95 receipt-to-decision under two seconds for connected sources.
  Alert on any pending exit older than 10 seconds, with a separate recovery
  dashboard for polled sources. Tune thresholds from measured distributions.
- Track rate-limit responses, source coverage, stale slot duration, fallback
  activation, reconnect reason and recovery time. Separate expected session
  expiry from transport loss. Monitor memory pressure, swap activity, disk
  growth, backup age and DB waits. Historical counters need time deltas.
- Verify encrypted backups outside the VPS, publish dumps atomically after
  validation and restore the latest dump regularly to isolated Postgres.
  Verify revision, row counts, ledger equality and a read-only dashboard
  smoke test. Keep signers and trading workers disconnected. Record restore
  time and recoverable data age. Define tolerated loss and downtime before
  going live. Sampled local dumps do not prove off-host recovery.
- Keep authentication mandatory, network exposure limited to the proxy
  and signing credentials limited to the required services. Verify container
  privileges, credential rotation and alert routing in a separate operations
  review. The old timer rebuilt even for documentation-only changes.
  Add a tested docs-only fast path and require worker heartbeats, functioning
  recovery and fresh price coverage after deployment.

### 12. Maintainability and dashboard

Extract the replay cursor, selection query, accounting projection and book
adapter from the large paper service one tested boundary at a time. Move
selection out of the paper namespace because live consumes it too. Keep
score calculation pure and separate storage, reporting and reconstruction.
Introduce a typed valuation snapshot shared by both engines. Avoid a new
service boundary until profiling shows a reason.

Show decision age, unpriced inventory, held exposure from former sources,
cash reconciliation and policy comparability next to marked equity. Let a
user drill from a portfolio loss to a position, source decision, raw timing
and reason for retaining it. Keep experiment results visibly separate.
Test account switching, stale data, disabled accounts, multiple policies,
keyboard navigation and an unavailable backend. Update overview, risk model,
architecture, runbook, changelog and tests with each shipped change.

## Verification for this review

Local checks on the reviewed code included Ruff lint and format, compilation,
mypy, 927 regular backend passes with 159 skips, a separate disposable
Postgres and Redis run with 160 integration passes, frontend lint, type
checking and 225 frontend passes. Counts overlap across invocations.
FastAPI emitted an OpenTelemetry deprecation warning. The concurrency
reproduction used an additional disposable local database. No production
write or live order was needed. Production build, dependency audits, real
exchange conformance, browser workflow tests and restore drills are outside
these results.
