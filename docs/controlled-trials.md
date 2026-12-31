# Controlled trials

Open Forskning, then Controlled trials (`/research/trials`). Use a private
paper installation with a separate database. Set `RESEARCH_TRIALS_ENABLED=true`
on its API and `DECISION_HISTORY_ENABLED=true` on the API and workers.
Keep live trading off and paper trading and copying on. Synchronize configured
paper accounts. Run scoring, allocation, copy, risk and funding as usual.
Check the network, available public API capacity, storage and clock
synchronization. Confirm a fresh score generation and selection frame before
enrollment. The default installation keeps the register read-only.

**Research data in this database** shows the API flags and the evidence
written by the workers. The check compares the latest score run with its
declared membership count, verifies its age against two scoring intervals
(the pool import interval while that import runs, two hours by default),
and checks the next selection's timing, policy, environment, fingerprint,
activation and member links. Older runs without a count are unverified.
Recent coverage uses at most the newest 500 events from the past day.
Storage includes indexes on score generations, members, selection frames,
execution events, attribution and trial records. Check available disk
space and backup capacity separately. The panel neither enables collection
nor starts a trial. Use **Data quality** for existing account comparisons.

The page reads the application's current database. Comparing accounts and
inspecting data collection require neither a separate server nor a new
registration. For a registered pair the same workers process two more
accounts, and history collection affects all accounts. Daily snapshots
cannot establish what a worker knew when it acted. See the
[deployment precautions](deployment.md#controlled-trials-upgrade) before
changing either switch during an existing experiment.

Choose one comparison and an absolute review budget in USD for $1,000 of
simulated starting equity. The budget is an evaluation threshold. Existing
risk controls still apply. Confirm the comparison and its account effects.
One dashboard trial can run per database. The page can close after confirmation.
It polls every 15 seconds while visible and displays the latest 50 registrations,
including incomplete, cancelled and rejected runs. Retuning requires a fresh
protocol and future observations.

The scheduler checks for work every ten seconds. If another worker holds
the trial lock or has committed an update since the current snapshot,
the scheduler skips that check. The next check reads the latest committed
progress before collecting another observation.

| Study | Candidate and control | Primary difference |
|---|---|---|
| A | Top ten and ranks 11 through 20 | Mean weekly net return |
| B | Wait for minimum and standard opening | Seven-day net return |
| C24 or C72 | Timed exit and follow source | Worst rolling 24-hour return |
| D | Capped groups and equal weights | Worst weekly return |
| E | Shrunk return and low cost, $1,000 tier | Mean weekly net return |

## Evidence before selection

With decision history enabled, each generation stores counts and positive
net source gains from reconstructed positions closed strictly before the
scoring cutoff. Trials compares the active set and the other eligible sources
on the latest verified selection. Only matching scores, run IDs and synced
fill revisions contribute. The table shows timed sources, timed closures and
the share of timed gains from positions held at most ten seconds. Missing
histories remain in the source denominator. No positive gains means an
undefined share. These descriptive measures never enter scoring.

Empty slots use the configured target at scoring. Changes in membership
compare consecutive recorded selections under the same network, policy and
engine. Older generations have no duration summary. No backfill is attempted.

## Paper pairs

B and C create and enable two fresh paper accounts in one transaction.
Follow both account links and check the last common sampling time. These
are seven-day diagnostics using the existing paired report and its coverage,
execution, cash and funding checks. One pair can never qualify for review.
The form opens on C24. Use fresh pairs for C72 and B afterwards. The
common sample time requires a marked value for both enrolled accounts at
the same timestamp and balance epochs. A failed valuation cannot advance it.
Expand each completed pair to compare matched parts, fees, turnover,
drawdown and unfilled openings. B also reports waiting outcomes and excess
size. C reports notional-hours, forced exits, their costs and the largest
delay beyond the deadline. Without a real wait or a timeout execution
the corresponding rule is untested. An overdue sample alone documents
delay but cannot establish execution cost. New reports with no qualifying
event are incomplete. Stored historical verdicts are preserved.
The review compares the largest marked dollar decline from a prior peak
with the declared budget. The dashboard stops entries for the original
account activations on completion, cancellation or recorded failure.
Existing positions continue to follow exit rules. Check them manually.
Check any changed account separately. A stopped API cannot enforce the end
of a study, and disabling the feature pauses the scheduler. Cancel a run
before disabling it. The standalone CLI still leaves its accounts running.

## Local collection rehearsal

From the repository root with the integration dependencies and Docker
running, use the disposable Compose database.

```powershell
.\infra\run-integration-tests.ps1 -ResearchRehearsal
```

The rehearsal runs with history off and on. It uses 133 synthetic wallets,
deterministic ranks, one selected source, a simulated market and nine paper
accounts. It checks score and selection links, a copied opening, recorded
depth, funding settlement from a prepared hourly input and marked equity.
It also checks preselection timing for the selected source and 132 controls,
then verifies visible depth on both sides of the quality comparison.
It never registers a trial. Measurements cover five scoring and allocation
passes after a warmup, index-inclusive growth of the three generation and
selection tables, and the last of nine decisions on one fill. The timed
custom-format dump of the small test database includes Docker invocation
and compression. Output is discarded. This does not measure archive writes,
public API requests, worker contention or recovery time on the VPS.

## Offline capacity replay

Run from `backend`. No database, worker, trading credentials or network
access are required. The fixture contains synthetic depth.

```powershell
python -m app.cli.capacity tests/fixtures/capacity-synthetic.json
python -m app.cli.capacity tests/fixtures/capacity-synthetic.json --cap-usd 1000
```

Use the [fixture](../backend/tests/fixtures/capacity-synthetic.json) as
the input schema. For recorded data preserve the decision arrival time
(`at`), contemporaneous mark, mid, lot precision, fee rate, minimum,
leverage and limit slippage. Each `book` uses the captured paper depth
format with exchange milliseconds, receipt time and ordered price/size
pairs. Keep the file private. The evidence label is a statement by the
supplier. Do not label reconstructed or generated depth as recorded.

The comparison takes one isolated position on one market, starting flat,
with target entry notional equal to the capital tier before an optional
cap. It reuses the order precision, IOC and isolated liquidation functions.
Each tier has its own depth. Equal exchange times reuse only the remainder.
A newer book restores available depth. Supply one opening followed by
mark observations and explicit full-exit attempts, including retries.
A mark can trigger liquidation. Time to flat starts at the first attempted
exit, including a forced one. Unfilled openings and outstanding residuals
have no time to flat. Net marked PnL includes both sides' fees and any
open residual at the final mark.

The replay rejects stale, future, conflicting and crossed books and tapes
crossing an hourly funding boundary. It assumes constant leverage limits
and no tier changes. The input hash stays fixed across size caps. This
measures sensitivity to capacity on the supplied arrivals. It cannot
determine future market impact or simulate a whole trading account.

## Forward comparisons

A, D and E use public observations and never enroll trading accounts.
Each protocol spans 18 seven-day blocks. Allow time between blocks for a
fresh selection frame. One calibration week is followed by 12 validation
weeks, a seven-day gap and four reserved weeks. The gap covers a full
forward label. The dashboard hides returns through the final block.
Each weekly selection uses only previously received data. D and E retain
their frozen one-week lookbacks, including during sequential evaluation.
The passive risk calibration expands over all prior completed blocks.
No hyperparameters are fitted on forward returns.

To rehearse the full schedule offline, run the following command from
`backend`. It reuses the synthetic ranking, diversification and selection
fixtures at five-minute cadence. Each new selection reads only the preceding
completed tape. The rehearsal checks the final period boundaries, reference
coverage and review outcomes without starting a worker or using the database.
Repeated fixtures deliberately lack market variety.

```powershell
python -m pytest -q tests/research_schedule.py
```

The observer uses the ranking study's five-minute common stream, next
mark, costs, hourly funding and weekly flat reset. One BTC mark per batch
also supports a passive price benchmark. Scale it by the square root of
past candidate squared equity changes divided by past squared BTC changes,
capped at one. Use the same round-trip cost assumption, no funding on the
passive price proxy and zero return on cash. A missing risk estimate
blocks a positive review. BTC weekly price moves above 1%, below -1%
and the rest define three rough regimes. These labels cannot establish
statistical independence.

- Require 100 observed closures of previously opened source positions
  in the candidate during validation. A flip closes one lifecycle.
  Ignore inherited inventory, partial reductions and terminal reserves.
  Require at least two BTC regimes. A missing required selected path
  invalidates the run. D and E also flag historical exclusions above 10%.
- Resample paired validation weeks together, with 5,000 deterministic
  circular block draws for each of one, two and four weeks. Report 95%
  percentile intervals with both tails divided by the registration number
  to account for earlier trials. Require every lower bound above zero,
  width at most five percentage points and sufficient tail resolution.
  This screen cannot correct for unregistered tuning.
- Require positive net and incremental results in validation and the
  holdout separately. For D re-evaluate the difference of the two minima.
  For E two consecutive nonpositive differences within either block
  trigger simplification. Across scored weeks, repeat without the best
  candidate week and with the best contributor's weight in cash in both
  arms. Keep every other weight fixed.
- Stress both arms with doubled modeled slippage, added p95 observed
  fill-to-receipt delay rounded up to a batch, and unavailable increases
  on every fifth batch. Reductions remain available. Track cumulative
  dollar peak losses with fixed weekly capital. These are execution
  proxies. Actual depth, slippage, rejection and recovery evidence still
  require separate verification before any real-funds decision.

The register reports incomplete evidence, simplification, continued paper
testing or an engineering review. Check unexplained ledger differences,
current parity gaps, fresh reconciliation, alerts and documented recovery
drills for rejection, stale marks, disconnects, pending orders and close-all.
None of these human checks can be cleared by a statistical result.
No dashboard study can authorize live trading.

### Reading the final comparisons

Open a completed study in **Forskning / Controlled trials** and expand
**Capital, coverage and turnover**. Validation and holdout are separate.
Each closed week replays the full ranked set from the same five-minute
observations and checks their digest against the primary replay. This
adds local computation at week close without new market requests. The
dashboard reports aggregates only. Private weekly memberships, the best
contributor's identity and the underlying observations stay out of the
response. Older studies without these records retain their original results.

| Study | Comparisons in the report |
|---|---|
| A | Top ten, ranks 11-20 and the mean of 1,000 seeded ten-source portfolios per week at USD 1,000. Any missing sampled path suppresses the random mean. No redraws. |
| D | Correlated group caps, equal weights and an equal-weight reference with the same cash reserve at USD 1,000. The primary metric remains the difference in worst weekly returns. |
| E | Returns shrunk toward the group mean, low cost and current score at USD 250, 1,000 and 10,000. Each size uses its own prior-week eligibility and entry floor. Only the USD 1,000 comparison of adjusted returns against cost is primary. |

Coverage counts a source once per eligible week. The unselected denominator
is everyone outside that week's score top ten, including sources used by
other strategies. The E screen count is retrospective eligibility for the
two alternatives at selection time. It is separate from forward coverage.
An idle slot has a complete path and no turnover. Missing paths never
become idle slots or zero returns. An incomplete week suppresses the
strategy's averages for that period. Replacements count new members across
consecutive weeks with known selections within the same period.

Net, signed funding, trading costs, cash weights and idle slots are weekly
means. Modeled fees, slippage, closing costs and funding are already in
net. Only the frozen primary comparison drives the review. The references
are descriptive and do not test execution against real order books. Use
the separate capacity replay for depth. A new speed or liquidity rule
requires its own prospective registration.
