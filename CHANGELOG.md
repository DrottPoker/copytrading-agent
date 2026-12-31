# Changelog

Notable changes, newest first. Dates are UTC. The historical development phases
at the end describe how the system was built and keep the detailed notes that
used to live in the README.

## 2026-12-31

### Wallets that cannot be copied take no place in the top ten

- Entries from wallets with portfolio margin, or another account type we do not
  support, have always been refused, but the selection of copy sources did not look
  at the type. One such wallet held one of the ten places for 28 of 82 hours in
  production, and each of its 384 opening fills was skipped. The selection now leaves
  these wallets out and gives the place to the next one, for paper and live alike.
- An open copy of a wallet that changes its account type is still followed out. The
  source shows the reason "the wallet's account type cannot be copied".

The engine version is `2026-12-31`, so paper results before and after the change stay
apart. Scoring is unchanged. No migration and no configuration change.

### Studies judge the age of a score by the real scoring interval

- Decision studies and the research data check called a score stale after 20 minutes,
  twice `scoring_interval_seconds`. That setting only applies when the pool import is
  off. Scoring otherwise follows the hourly import, so most scores would have been
  called stale. The limit is now twice the interval in use, two hours by default.

Copying and scoring are unchanged. No migration and no configuration change.

## 2026-12-24

### A restart no longer repeats the discovery import

- A restarted worker read every discovery source again, also one it had read
  minutes before. It now reads only the sources that no import has tried within
  the import interval, finishes interrupted candidate checks, and keeps the time
  of the next full import.
- A candidate whose check was cut off by a restart stayed in backfill status
  `running` for good and was never checked. After an hour it now counts as
  interrupted and is checked again.

Scoring and copying are unchanged, so the engine version stays the same. No
migration.

### Discovery reads the sources that give lasting wallets

Sources are now judged by the wallets that stay in the pool for at least 7 days,
not by how many they get admitted.

- New source `hyperliquid_builder_fills`: users of ten wallet apps, from the files
  of routed fills that Hyperliquid publishes each day. On 24 December it read
  8 million fills of 138,644 users and found 1,369 matches, 1,226 of them never
  seen before. Of a sample of 201 matches 19 passed the equity checks and the
  account size limit, and 11 the trade checks as well.
- The leaderboard screen asks for an all-time PnL of 0.9 times the month PnL
  instead of twice, so wallets with a short history are checked too.
- The 1D, 7D, and 30D leaderboards and the five HyperTracker sources are off by
  default. They took 3,701 of 8,288 candidate checks and gave 10 of 223 lasting
  wallets. They can still be imported by hand.
- A candidate whose source gives no account value is held to the account size
  limits with the value from its equity curve.
- `import.source_min_interval_hours` is the least time between two scheduled reads
  of a source, 20 hours for the wallet apps.
- The Discovery page shows checked, admitted, and lasting wallets per source, best
  first. `GET /analytics/discovery-sources` returns every source instead of twelve,
  with `durable` and `undecided` in place of the average ROI, whose unit differed
  between sources.

This adds the `lz4` package and changes a configuration file, so the automatic
deployment holds the commit until it is deployed by hand. A migration adds
`promoted_at` to `discovery_wallet_candidates` and fills it for the wallets
admitted so far. Scoring and copying are unchanged, so the engine version stays the
same.

## 2026-12-23

### Ranking test in the strategy replay

`python -m app.cli.strategy_replay ranking` checks whether a ranking of the
wallets predicts what copying them earns afterwards, as copied and without BTC's
own move. From 12 October to 22 December 2026 the score did not: its rank
correlation with the later result was -0.03 and its top ten beat 40% of random
tens.

The command holds one candidate ranking next to the score, six measures of
steady profit after copy costs. It was chosen on those days, so only days from
23 December test it, and the conditions are fixed in advance: 50 days with a
later result, a weekly t value of 2, better than 90% of the random portfolios
and a profit after costs. Scoring and copying are unchanged, so the engine version stays the same.
No configuration or migration changes.

### Discovery admits wallets by the same rules as the score

Discovery judged a candidate on 90 days of trades and never asked whether its
trades can be copied at our size and cost. The score counts 60 days and caps such
wallets at 45, below the copy minimum of 50. Of 276 wallets admitted in the 14
days before this change, 171 were archived within a day.

- The trade checks count the trades of the scoring window (60 days). The backfill
  still fetches 90 days, so trades opened before the window keep their entry.
- `copy_size_too_small` rejects a candidate when fewer than half of its trades
  reach the minimum order at our allocation, and `copy_cost_not_covered` when its
  gross PnL is below 1.5 times the cost of copying it. Both limits are read from
  `backend/config/scoring.json`.

Measured on the first score of those 276 wallets, the rules stop 173, among them
155 of the 171 that left within a day. Of all 237 admitted wallets with a
recorded cost coverage that the rules stop, one ever reached a score of 50.

Wallets already in the pool are not judged again. The score and the copy rules
are unchanged, so the engine version stays the same. No configuration or
migration changes.

### Archived wallets are rechecked once a day

An archived wallet is new to discovery again after 30 days. When it was rejected
once more, the next import removed that verdict and evaluated it from scratch,
so the same wallets were backfilled every six hours. In one import on this day
they were 56 of 77 backfills, and all were rejected.

- `promotion.readmit_recheck_hours` in `backend/config/discovery.json`, 24 by
  default, is the least time between two evaluations of such a wallet. Until
  then a source skips it as `archived_recently_checked`. 0 restores the old
  behavior.
- An archived wallet that several sources list is queued once per import and
  credited to the first source, like every other wallet.

This changes a configuration file, so the automatic deployment holds the
commit: run `bash infra/deploy-vps.sh` on the VPS.

### Fill bursts cost fewer requests

Engine `2026-12-23` keeps a burst of source fills from filling the shared API
queue. On 2026-12-22 one source sent 182 fills in 32 seconds. Paper splits such
a burst into small pages, and every page read the account mode and the market
metadata again. Recovery meanwhile decided 141 of the fills as too old, but the
realtime queue still fetched every input for them, so the queue stayed full
for four minutes.

- The pages of a burst share the account mode and the market metadata for up to
  15 seconds, the limit the source's positions already had. Paper and live use
  the same reads. A unified balance is still read for every page.
- A realtime page drops the fills that every account has decided before it
  requests anything.

Results before and after carry different policy fingerprints. No configuration
or migration changes.

### Discovery survives a failing source

One failing discovery source, such as a rate limited Hyperdash request, stopped
the whole import with `greenlet_spawn has not been called`: the rollback after
the failure expired the finished source runs, and the progress update then read
them. A failing candidate stopped the backfill the same way. The import now
records the failure and continues with the remaining sources and candidates.

## 2026-12-22

### Backups keep seven days of history

Many deployments in one day used to push out the older dumps, since the limit
of 10 counted every dump. Eight deployments on December 20 left two days of
history. Backups now keep the newest dump of each of the latest 7 days plus the
4 newest dumps, still at most 10 files. `BACKUP_RECENT_FILES` replaces
`BACKUP_MAX_FILES` in `backend/config/backup.env`. This changes a configuration
template, so the automatic deployment holds the commit: run
`bash infra/deploy-vps.sh` on the VPS. The first backup after that applies the
new rule to the existing dumps.

Shell scripts now keep Unix line endings on Windows. The local backup
container could not start from a Windows checkout before.

### Development branch

Work is now merged into `development`, and a pull request from `development`
into `main` publishes it. CI runs on both branches, Dependabot targets
`development`, and a ruleset on GitHub protects both. See
[Git Workflow](docs/development.md#git-workflow).

### Strategy replay

`python -m app.cli.strategy_replay` exports the stored history and replays it
under changed copy rules next to the live rules and random portfolios, in
under a minute and without a database. Use it to test a rule before a paper
experiment.

### Shortest source holding time

Scoring stores each wallet's typical holding time, shown on the wallet page. It
changes no score. A paper experiment can copy only sources that hold at least
a chosen time (`min_source_hold_hours`), alone or with the existing time limit
for reduce-only sources. Accounts on the live rules copy as before, so the
copy engine version is unchanged. Migration `7c1d94e5a3f8` adds a nullable
column.

## 2026-12-20

### Shared API queue

Engine `2026-12-20.11` reserves enough weight for a full exit history
page (120) within the existing 1,100 per minute and 275 burst limits.
Redis protects waiting exit and execution reads across processes. Priority
reads recheck refunds within 100 ms of budget sleep. Log waits of at least
one second when a priority read receives its grant. Paper and live use
the same queue. Review the changed `backend/config/app.json` before deployment.

### Paper risk marks

Engine `2026-12-20.10` measures quote age from the successful request's
dispatch or an earlier exchange timestamp. Periodic checks for held
positions use execution priority and can refresh expired marks or new
inventory once outside locks. Record request waits and valuation gaps
without changing the mark lifetime or substituting a mid price.

### Source selection and capital diagnostics

Forskning compares selected sources with eligible alternatives using
holding times recorded before selection. Data quality shows visible entry
depth, reconciled net returns and valuation gaps after recovery. Completed
forward reviews now separate validation and holdout coverage, costs,
funding and membership changes. Random portfolios, matched cash and
capital tiers remain diagnostic. No trading rule or study setting changed.

### Dashboard dependency maintenance

Update the locked transitive `semver` packages to 7.8.6 and 6.3.2.
The dashboard's direct dependencies are unchanged.

### Realtime exit processing

Engine `2026-12-20.7` reuses locked positions, depth and reservations
within a realtime burst of reductions. A partial fill or skip forces
a new reservation read before another reduction.

### Pending paper exits

Engine `2026-12-20.6` schedules up to three further recovery attempts
for pending paper exits between periodic sweeps.

### Funding observations

Engine `2026-12-20.5` retries an incomplete paper oracle sample once per
DEX and hour if the current pre-hour window still has time.

### Realtime entry processing

Engine `2026-12-20.4` groups paper writes per source signal and reuses
locked positions, depth and historical loss inputs during an entry burst.
Refresh the inputs when a rolling window changes or a fee is charged.

### Risk marks

Engine `2026-12-20.3` refreshes incomplete market data for paper
entries and checks held markets again after waiting for account locks.
Record quote times on valuation gaps, the source check on skipped live
decisions and the outcome of hourly oracle writes.

### Paper recovery

Engine `2026-12-20.2` wakes paper recovery for pending realtime exits
after commit. Extend ingestion, replay and burst checks to seven accounts.

### Source position checks

Engine `2026-12-20` checks for an already closed source position before
increasing exposure in paper and live. Recheck unsent live dispatches
after preparation. Record paper claim times and add a read-only copy audit.

## 2026-12-15

### Dashboard performance

Overview shows jobs, wallet counts and activity while account prices load.
Forskning loads execution history for the selected account. Wallets fetches
one list at a time and uses a small summary for the counters. Analytics
uses an index to find the newest fill receipt. Navigation gives immediate
feedback and table timestamps share timers.

## 2026-12-14

### Dashboard design

The dashboard uses a shared blue navigation accent, higher contrast text,
and consistent controls in light and dark themes. The mobile menu supports
keyboard dismissal. Overview and Forskning now show account figures as
labeled rows on narrow screens, with the same links and account actions.

### Research data quality

Compare paper decisions by source signal and engine version in Forskning.
Show timing coverage, skip categories, unresolved funding, sampled equity
changes, full closes and the processing order of shared decisions.

### Paper entry bursts

Engine `2026-12-14.2` groups realtime entry bursts, rotates the first
evaluated account and refreshes expired risk quotes once outside locks.
Reduce database round trips for portfolio and loss checks. Add an opt-in
BTC burst matrix and interrupted delivery regression tests.

### Paper funding and decision diagnostics

Engine `2026-12-14` adds independent pre-hour oracle sampling for held
paper markets. Report missing prices, rates and affected hours in Forskning.
Compare overdue payments with archived observations using a read-only audit.
Paper decisions also record signal identity, stage durations and valuation
failure details. Historical records remain unchanged.

## 2026-12-13

### Paper dashboard upgrade compatibility

Keep older positions visible in Forskning when the simulation timestamp is
unknown. Validate the dashboard summary against stored positions on deployment.

### Copy operations and recovery

Batch paper decisions and write only changed account mirrors and allocations.
Give exit and reconciliation reads priority over entry data under contention.
System reports paper decision latency by path, coverage gaps, waiting exits
and reconnects. Validate dumps before publication, rehearse restores without
a network, check worker recovery after deployments and skip service restarts
for verified documentation-only updates.

### Controlled research trials

Add opt-in dashboard enrollment, monitoring, cancellation and automatic
review. Preserve immutable weekly observations and predeclared protocols.
Separate short paired diagnostics from forward comparisons with a reserved
holdout, block resampling and execution stress tests.

### Research workspace

Move paper accounts and experiments to Forskning. Keep live creation and
controls in Trading with separate selections and drafts. Redirect legacy
paper links and add a local viewer for study A through E comparisons.

### Selection study

Freeze score, cost and estimated-return selections before a forward
ranking week. Compare net results at three capital levels on the same
observations. Report exclusions, trading costs, turnover, concentrated
exposure and repeated failures to improve on each control.

### Diversification study

Freeze groups from prior hourly marked returns and signed exposure.
Compare equal weights, capped groups and an equal-weight portfolio with
the same cash reserve on one forward ranking tape. Show market overlap,
stress losses, weekly downside and individual return contributions.

### Retained-source risk

Engine `2026-12-13.2` cancels stale paper timeout exits on reselection,
including returns during pricing. Add separate paired 24 and 72 hour
studies with marked downside, sampled retained exposure, partial fills,
exit costs and delay. Standard paper and live exit rules are unchanged.

### Paired minimum-order study

Start two fresh paper accounts together and compare standard rounding
with waiting for the minimum. Verify common source inputs and reconcile
marked results before reporting paired differences. Include partial and
full paper liquidations in execution history for the current balance epoch.

### Ranking study

Freeze weekly eligible ranks and 1,000 seeded control portfolios. Compare
net return and drawdown offline using shared delayed observations. Report
missing evidence and differences between active wallets and the top ten.

### Execution attribution

Engine `2026-12-13.1` adds a decision-time deadline for paper and live
risk increases. Preserve execution traces, policy baselines and paper
opportunities. Show marked portfolio values, exposure and reconciliation
on the dashboard. Add isolated fixed-request analysis for missed openings.

### Decision history and study replay

- Add opt-in immutable score and selection history, frozen control cohorts,
  separate observation and deterministic offline reports.
- Restrict daily score diagnostics to prior information, preserve missing
  top picks and report censored outcomes. No copy rule changed.

## 2026-12-12

### Single-source paper control

Engine `2026-12-12.3` reserves each market for one source. Existing
co-owners can exit independently. Same-side sharing is now an explicit
paper experiment. Increases require verified leverage and margin mode.
Paper partial exits use the live minimum and book limit. New entry audits
separate policy and sizing inputs. Review the updated parity warnings
before starting live. This change requires no additional migration.

### Verified copy sizing and optional delayed openings

Engine `2026-12-12.2` checks source mode, USDC collateral and market
precision for new exposure. Paper and live now share order normalization
and a final capacity check. Orders record target and executed exposure.
The optional `wait_for_minimum` paper rule accumulates consecutive small
openings. Migration `15cf8e710da2` stores active deadlines. Existing
accounts keep their opening policy.

### Paper risk and hourly settlement

Engine `2026-12-12` checks marked equity before increases and on risk passes.
Tiered liquidations spend available depth. Pending funding and price gaps
appear in Attention. Delayed rates settle against recorded hourly inventory,
even after a close. Source loss includes attributed funding in both engines.
Live skips increases when the source's unrealized PnL is unavailable.
Migration `2b7ec0908c11` begins collecting observations at deployment.

## 2026-12-11

### Paper orders share executable depth

Engine `2026-12-11.4` consumes a book once per account and timestamp.
Missing books defer exits and prevent new fills in book mode. Partial
reductions reserve their remaining quantity. Manual closes can continue
after a partial execution. Hard stops survive a rebound and keep the
account stopped until explicitly restarted after closing. The dashboard
reports missing books and pending requests. Live submission is unchanged.

### Paper replay resumes after interruptions

Engine `2026-12-11.3` stages bounded pages, tracks late changes, retries
unfilled exits against their original position and rejects expired replay
entries. The dashboard reports stalled recovery and pending exits. The parity
registry identifies the extra replay age check and the paper cash check.

### Paper cash is checked independently

Engine `2026-12-11.2` records signed cash events by immutable account ID and
reset epoch. A discrepancy above USD 0.01 blocks new entries for the affected
account. Archive replaces destructive account deletion. Earlier cash balances
stay unchanged. See the [upgrade notes](docs/deployment.md#paper-ledger-and-replay-upgrade).

### Paper accounts keep concurrent balance changes

The paper engine reloads account and position values under lock before
booking fills, funding and liquidations. A fee or funding payment committed
while a copy waits for prices now counts toward its sizing and final balance.
The worker checks for account pauses, restarts and source deselection after
pricing. Recovery leaves a replacement position for the next observation.
Engine version `2026-12-11` separates new results from earlier simulations.
Historical balances are unchanged.

## 2026-12-05

### Sources followed for another account no longer show Waiting for slot

A source that left the copy pool stays listed on every paper account while one
account still holds its positions. On an account without a position from it,
the Copy sources table showed Waiting for slot, as if copying would start when
a realtime slot came free. That is true only for a copy candidate without a
slot. The other sources now show Not copied with the reason, such as no longer
in the top ranked wallets, and are not counted as waiting for a slot.

### Policy markers in the performance chart are easy to hover

The policy of a copy policy change showed only while the pointer was at the
one sample after the marker, and it was appended to the line above the chart,
which wrapped and pushed the chart down. The pointer then sat on another
sample, the text went away, and the chart jumped back: a flicker. The policy
now shows in the floating box only, while the pointer is within 12 pixels of
the marker line, with the time the policy started. The hovered marker is drawn
as a solid, thicker line. The arrow keys still show the policy in the line
above the chart, where nothing follows the pointer.

### Loss limits restart per rule, and the 24 hour limit lifts by itself

Two weaknesses of the account loss limits, in paper and live alike.

Starting an account again after a breach restarted all three limits and the
drawdown peak from that moment. An account that lost 10% a day and was started
again every day never reached the 7 day limit or the drawdown limit, which
exist for exactly that. Each limit now has its own restart
(`daily_loss_reset_at`, `weekly_loss_reset_at`, `drawdown_reset_at`, replacing
`loss_limits_reset_at`), and a start restarts only the limits that are
breached at that moment. The migration copies an earlier restart to all three.

The rolling 24 hour limit made the account exit-only until someone started it
again, although its window heals by itself. Paper accounts stood still until
somebody looked, which made their results depend on when that was. The limit
is now a pause: the account stays switched on, entries are skipped, and they
resume when the loss over the last 24 hours is back inside the limit. The
7 day and drawdown limits still latch and take precedence. The dashboard shows
Entries paused with a notice, live returns the pause as `entryPauseReason` and
records one `live_entries_paused` risk event when it begins. Paper accounts
that were exit-only for `max_daily_loss` resume on the next risk pass once
they are inside the limit. `COPY_ENGINE_VERSION` is `2026-12-05`.

### Resume trading for an exit-only paper account

A paper account that a loss limit made exit-only is still switched on, so the
header only offered Stop trading and Close all and stop, and the notice said
"Reset or restart the account" without a control that did it. The header now
shows Resume trading for such an account. After a confirmation it takes new
entries again and measures the loss limits from that moment, which the start
route already did. The notice, the header and the attention list name the rule
in words, such as "loss limit over a rolling 24 hours" instead of
`max_daily_loss`.

### Unique wallet names

Discovery names a wallet after its rank in the source at that moment, such as
`Hyperdash profitable #51`, and ranks repeat between runs: 227 of the 811
wallets shared a name with another wallet. A promoted wallet whose name is
taken now gets the tail of its address appended, `Hyperdash profitable #51
(12f2)`, with a longer tail if that is taken too. Adding or renaming a wallet
by hand to a name another wallet has answers 409. A migration renames the
existing duplicates, where the oldest wallet of each name keeps it, and adds
the unique index `ux_watched_wallets_label`.

### At most 10 database backups

`BACKUP_MAX_FILES` in `backend/config/backup.env` caps how many dumps
`backups/postgres` holds, 10 by default. The daily backup and the backup
before each deployment both count, and both delete the oldest dumps past the
cap. The 7 day limit stays, but a week with many deployments left 25 dumps and
7.5 GB on the VPS. This changes a configuration template, so the automatic
deployment holds the commit: run `bash infra/deploy-vps.sh` on the VPS.

### Operations: logs that survive a deployment, less disk, query statistics

- **Logs.** The VPS services log to the systemd journal instead of Docker's
  `json-file`, so a container's log is still there after a deployment
  recreates it: `journalctl CONTAINER_NAME=copytrading-agent-trading-worker-1`.
  `httpx` and `httpcore` log from WARNING up; their one line per request was
  99% of the trading worker's log.
- **Disk.** `infra/deploy-vps.sh` prunes the Docker build cache to 2 GB
  (`BUILD_CACHE_MAX`) and removes replaced images after a successful
  deployment. The cache had grown to 15 GB.
- **Indexes.** Two partial indexes on `wallet_fills` are dropped. Their
  conditions held for more than 99% of the fills, so both duplicated the plain
  index on wallet and timestamp, at 1.1 GB of the table's 2.6 GB of indexes.
  The queries they served run as fast on the plain index.
- **Query statistics.** Postgres on the VPS loads `pg_stat_statements`, and a
  migration creates the extension. See Query Statistics in
  `docs/deployment.md`.
- The deploy script stops the application before it starts Postgres and
  Redis, so a changed database container is recreated with nothing connected.

The first deployment of this change recreates every container, Postgres and
Redis included, because their logging and startup options changed.

### Paper recovery no longer deadlocks with the copy of new fills

The check that closes paper copies their source has left only committed when
it changed something. A recovery pass that found nothing to do kept the source
lock and the locked account rows while it moved on to the next source, and
deadlocked with a transaction copying that source's fills: Postgres logged 5
to 15 `deadlock detected` errors a day and aborted one of the two. The check
now ends its transaction every time, and so does a copy that finds no account
for the source. What paper copies is unchanged, so the engine version stays.

## 2026-12-04

### The allocation budget is 100% of the account

`trading_copy_max_total_allocation_pct` now defaults to 1.0 instead of 2.0,
so each of the ten copy sources gets 10% of the account instead of 20%. Every
copied position is half its former size. The share still scales the source's
positions rather than reserving margin, so a leveraged source gives a copy
larger than its share in notional, and the exposure caps stay unchanged. The
setting is part of the policy fingerprint, so paper results before and after
the change stay apart without an engine version bump.

## 2026-12-03

### A paper account starts flat, like a live one

A new paper account opened twelve positions in its first minute, dated up to
eight days back, and listed closed trades from before it existed.

- **The cause.** Recovery replays the stored fills of a source for every
  paper account, and the entry age rule judges a fill by when it was first
  stored. An account without a record of a fill therefore copied it as an
  entry, at today's price and with the source's old time: a new account, and
  equally an account started again after a stop, because a stopped account
  without positions is not loaded for a source's fills. The price drift rule
  let through only the markets that had since moved against the source, and
  round trips the source had already finished cost their fees.
- **The rule live already had.** A live account copies a source's entries
  only from when its lane was activated: the later of the account's Start and
  the source's selection. That rule now lives in `copy_decision.py` as
  `entry_follows_activation` and both engines call it. Paper takes the moment
  from the new `paper_trading_accounts.copy_started_at`, set at creation and
  on every start, and from `watched_wallets.copy_eligibility_started_at`.
  Earlier fills leave no decision and no record on the account. A copy the
  account held when the source traded is still followed through such a fill:
  exits and same-side adds apply, the new side of a flip does not.
- **Existing accounts.** The migration sets the start of an existing account
  to its last balance reset, or its creation, so nothing it already holds
  changes. Positions an account opened through the fault stay until they
  close; a balance reset gives such an account a clean measurement.
- **Copy engine version `2026-12-03.5`.** Paper accounts enter less than
  before, so results from here on form a new policy segment.

### A performance chart that explains its curve

The PnL view of a paper account showed one line, so a dip could be an open
position marked down or a closed loss, and the time axis named only its start
and end. Dashboard only: no copy, scoring or simulation behavior changed.

- **Closed trades next to equity.** A stepped line draws the net PnL of
  closed trades beside the marked-to-market curve, and the header splits the
  inspected moment into closed trades plus open positions. The gap between
  the two lines is what the open positions are worth then. For an account
  with more closed trades than the API lists, the line starts at the oldest
  listed trade and is lifted by the net PnL of the trades before it.
- **Peak and underwater.** A dashed line follows the equity peak, and the
  area down to the curve is shaded while equity is below it, so the depth
  and the length of a drawdown are visible in the PnL view.
- **Copy policy changes.** A dashed vertical line marks each move to another
  copy policy since the reset, and the header names the policy when the
  inspected sample is the first under it.
- **Readable axis and pointer.** The time axis shows dates, or the time of
  day over a short range, with a grid line each. A box at the pointer shows
  the time and the values there. The curve is red below zero, the charts are
  300 px tall, and a legend names the lines. The exposure view uses the same
  time axis.

### An exit watch without blind spots

Two more findings of the same review, both ways for a copy to stay open after
its source had reduced or closed.

- **No silent pause.** The watcher reads which sources hold a realtime slot
  from the allocation snapshot of the realtime loop, and did nothing, without
  a word, while that snapshot was older than two subscription refreshes. A
  stalled realtime loop therefore stopped the exit watch as well. With an
  overdue snapshot the watcher now follows every source with open copies
  until a fresh one arrives, logs a warning, and publishes a system event.
  Right after a start it still waits for the first snapshot, for at most the
  same time.
- **An exit is handled when its fill is in.** A position changes before the
  fills API shows the fill behind it, and the fetch that follows can store
  older fills without it. The watcher recorded the exit as handled all the
  same, so the fill came with the pool import minutes later. A reduced
  position now counts as handled only once a fetch returned a fill from
  after the last unchanged observation. Until then the watcher fetches again
  on the next passes and still requests recovery, which closes the copies of
  a source that went flat without its fills. After three fetches without the
  fill it logs a warning and leaves it to the pool import. A fetch that
  stopped at its page limit continues on the next pass, and a source without
  a fill history to continue from is logged.
- **Copy engine version `2026-12-03.4`.** Exits of watched sources can reach
  the copies earlier than before, in paper and live alike, so paper accounts
  start a new policy and the parity registry lists no new difference.

### A steadier copy set and a bounded exit watch

A review of the changes of the last two days found three weak spots: the exit
watcher could take any share of the info request budget, the cost coverage cap
could drop and re-add a source between two scoring runs, and a changed scoring
rule did not start a new copy policy.

- **A budget share for the exit watcher.** The watcher polled every retained
  source without a slot every 5 seconds, whatever their number. Each poll
  costs weight 2, so 40 source and dex pairs took 960 of the 1100 a minute
  that all processes share, and scoring, discovery and catch-up waited. The
  watcher now uses at most a quarter of the budget its process draws from
  (`trading_copy_exit_watch_max_budget_share`, `exit_watch_max_budget_share`
  in `trading.json`): up to 11 pairs keep the 5 seconds, 40 pairs are read
  about every 17 seconds. The worker logs the interval when it changes, and
  the Exit watch status stays fresh for three of the current intervals.
- **A lower cost coverage ratio for copied wallets.** The cap drops a score
  from above the copy floor to at most 45 in one step at 1.5x, so a source
  whose coverage moved between 1.49x and 1.51x left and re-entered the copy
  set, each time turning its copies reduce only. A wallet that is already
  copied is now capped only below 1.2x
  (`copyability.cost_coverage_cap.retain_ratio`) and has to reach 1.5x again
  once it has been dropped. The score backtest keeps the 1.5x for every
  wallet.
- **Scoring rules in the copy policy.** The score picks the sources and sizes
  their allocations, but a changed scoring rule left the policy fingerprint
  alone, so paper results from both sets of rules were shown as one policy.
  The `scoring_*` settings are now part of the fingerprint, except those that
  only set how often and how fast scoring runs, and a code change to the
  scoring rules bumps the copy engine version like any other copy change.
  The results by policy name the settings an earlier policy did not record
  yet once, as settings not recorded then, instead of one name each.
- **A new policy on this update.** The copy engine version is `2026-12-03.3`
  and the fingerprint holds more settings, so every paper account starts a
  new policy with this deploy. Paper and live share all three changes, so the
  parity registry lists no new difference.

### Paper experiments next to the live rules

Every paper account ran the same rules as live, so a rule change could only be
measured by changing it for every account. Two candidates came out of three
weeks of paper trading: about a fifth of the source entries were skipped
because the source already held the position before it was followed, and
copies of a source that was no longer copied stayed open until that source
closed them.

- **Experiment accounts.** A new paper account can be an experiment that
  changes chosen rules on purpose, fixed for its lifetime. It runs next to the
  accounts on the live rules against the same sources. Its key and label start
  with `experiment_` and Experiment, every account list badges it, and the
  account page and Analytics open with a warning that its results are no
  forecast for live. Existing accounts stay on the live rules (migration
  `e6a8c0d2f4b5`).
- **Join on the next add.** When a source adds to a position it held before it
  was followed, the experiment opens a copy with the add's own share instead
  of skipping it, and later adds copy their own share only. The part the
  source held before is never copied.
- **A time limit for reduce-only sources.** Once a source is kept only to
  close its copies, the experiment closes each copy at market after the set
  number of hours, from 15 minutes to 30 days. Analytics counts these closes
  apart from copied exits, and closed trades carry a Time limit flag.
- **Kept apart from live.** An experiment's rules are part of its copy policy
  fingerprint, so its fills never mix with the accounts on the live rules.
  Live never applies them, so the copy engine version stays `2026-12-03.2`
  and the parity registry lists no new difference: live is still in sync with
  the accounts on the live rules.

### A score cap for edges too thin to copy

Every copied trade pays a taker fee and slippage on the way in and out, so a
wallet whose trades earn little more than that leaves its copies nothing. In
three weeks of paper trading, the copied sources' BTC trades earned less per
dollar than the fee of a copied round trip alone, and the score could not see
it.

- **Cost coverage.** Scoring divides each wallet's gross realized PnL, before
  its own fees, by what copying the same trades costs: the taker fee paper and
  live pay on each market, HIP-3 fee terms included, plus 5 bps of slippage
  per fill (`copyability.cost_coverage_cap.slippage_bps`). It uses gross PnL
  because a copy pays its own fees, so the wallet's fees would otherwise count
  twice. PnL and cost scale alike with the traded notional, so the ratio
  describes the wallet's trading at any copy size, not the copy's results.
- **The cap.** Below 1.5x (`copyability.cost_coverage_cap.min_ratio`) the
  final score is capped proportionally from 45 down to 0, below the copy floor
  of 50, as the small-copy cap does. A wallet that loses money before costs
  is capped at 0.
- **Where it shows.** The wallet page lists Edge over copy cost among the risk
  signals and names every active copy cap, including the small-copy cap,
  which it did not show before. The score dialog has a Copy cap summary and
  lists the coverage as an input. `wallet_scores.cost_coverage_ratio`
  (migration `d5f7a9c1e3b4`) and the daily snapshots store it, and the score
  backtest applies the same cap to recomputed scores.
- The wallet ranking is not part of the copy policy, so the copy engine
  version stays `2026-12-03.2`. Paper and live rank sources from the same
  scores, so the parity registry lists no new difference.

### How far the account leans, and caps on it

The paper account's results move with the market, but the trading page showed
only gross exposure, so how far the account leaned long or short, and how that
lined up with BTC, could not be read. Nothing stopped the account from leaning
further when many sources traded the same direction or the same coin. Paper
also charged one fee on every market.

- **Net exposure, now and over time.** The risk panel and the headline strip
  show the net exposure of equity, long minus short. The performance panel's
  new Exposure view draws it over time, with BTC's price change in a panel
  below on the same time axis. Paper equity snapshots record the long and
  short notional at mark and the BTC price (migration `c4e6a8b0d2f3`), so the
  history starts at this update.
- **Net and coin caps.** The shared entry sizing has two more caps: the net
  exposure in the entry's direction may reach 1.5x equity
  (`trading_copy_max_net_exposure_multiple`), and one coin across all sources
  0.5x equity (`trading_copy_max_coin_exposure_multiple`). They limit entries
  only, in paper and live alike, and a blocked entry is skipped with
  `net_exposure_cap_reached` or `coin_exposure_cap_reached` (live adds the
  `live_` prefix). The defaults sit above what the paper account holds today,
  so they bound a further run in one direction rather than change today's
  copying.
- **Sizing at mark, like live.** Paper sized entries against its cash and
  counted exposure at entry notional. It now uses equity at mark, cash plus
  unrealized PnL, and exposure at the mark price, which is how the exchange
  values the live account.
- **Fees per market.** Paper charges each market's own taker fee: the base
  0.045% on validator perps, and on HIP-3 markets the base rate scaled by the
  deployer fee scale and growth mode the exchange publishes for each market.
  Most `xyz` markets are in growth mode and cost 0.009%; `xyz:GOLD` and
  `xyz:MSTR` cost 0.09%.
- The copy engine version is `2026-12-03.2`, so these results stay apart from
  the earlier ones. Live gets the same caps and sizing basis, so the parity
  registry lists no new difference.
- A chart that replaces its empty state measures its width when it appears,
  instead of drawing at a default width.

### Analytics for one account, with the misses that matter

The analytics page blended every paper account and all history into one skip
rate, which also counted closes of positions paper never held and entries the
rules blocked on purpose, so it could not show whether paper copied well. It
now describes one paper account in one period and separates what paper missed
from what it was right not to copy.

- **One account, one period.** The paper sections describe the account last
  selected on the Trading page, since its last reset, by default. Another
  account, the current copy policy, the last 7 or 30 days, or all history can
  be picked. Only all history reaches back past a reset.
- **Missed entries instead of the skip rate.** Every skip is an entry or an
  exit, and missed, blocked by rules, or nothing to copy. The headline is the
  share of the entries the rules let through that paper still did not take.
  Paper fills keep the action the copy engine planned
  (`paper_copy_fills.planned_action`), so a skip is known as an entry or an
  exit; migration `b2d4f6a8c0e1` fills it in for earlier rows. A test fails
  when paper can store a skip reason the classification does not know.
- **Capture rate per source.** Of the source trades opened while their source
  was followed, the share paper opened too.
- **How much rests on single sources.** Closed net PnL without the best
  source, the median per source, the long and short results, and the profit
  factor and worst trade, also with open positions at the current mark.
- **Labels that say what they mean.** The risk watchlist shows how scoring
  treats each current drawdown (low, penalized, or score capped) instead of
  "Ok" for every drawdown that could be read. Data freshness shows the latest
  wallet poll and the wallets not polled within three poll rounds, apart from
  wallets that have not traded for 24 hours, and no longer shows the position
  snapshot time, which only the wallet page updates.
- `GET /analytics` takes `account` and `period` and no longer returns the
  blended paper figures or the discovery funnel. The Overview and Discovery
  pages read the funnel from `GET /analytics/discovery-sources`.

### Paper trading mirrors live trading

Three weeks of paper results could not be read as a forecast for live: paper
and live gave the realtime slots in different orders, let retained sources add
in paper only, judged entry age from different times, and closed abandoned
copies at different times. Each rule is now the same in both engines, and the
differences that remain are listed and enforced.

- **Candidates get the realtime slots first.** The top ranked copy candidates
  get the ten `userFills` slots before retained sources, which only hold open
  copies, in paper and live alike.
- **Exit watch.** A retained source without a slot is followed by the new
  `copy-exit-watch` loop. About every 5 seconds
  (`trading_copy_exit_watch_seconds`) it reads the source positions behind the
  copied markets; when one shrinks, closes, or flips, the worker imports the
  source's fills and runs paper and live copy recovery for it. These sources
  show the status Exit watch.
- **Reduce only is reduce only.** A retained source can no longer add to a
  copied position in paper: adds are skipped with `retained_source_add_blocked`
  as in live (`live_retained_source_add_blocked`).
- **Entry age from the first observation.** Paper judges a late entry from the
  stored first observation of the source fill, like live, and skips it with
  `source_fill_too_old`.
- **Same grace for flat sources.** Paper recovery closes a copy whose source
  no longer holds the position only after the source stayed flat for the 60
  second grace period live waits, instead of at once.
- **Subscriptions change in place.** A changed wallet list is applied on the
  open WebSocket with `unsubscribe` and `subscribe`, so the wallets that stay
  lose no fills to a reconnect. WebSocket error messages are logged.
- **Results by copy policy.** Paper fills and accounts record the app version
  and a fingerprint of the copy engine version and copy settings. The account
  page warns when the results since a reset mix policies, and Account details
  lists the results per policy with the settings that changed.
- **Parity registry.** `copy_parity.PARITY_GAPS` lists where live still
  differs from paper; today that is paper's shared coins. While any difference
  exists, every live account warns that live is not in sync with paper and
  should not be used yet, and starting a live account requires accepting each
  difference. A paper change that live does not get adds an entry and bumps
  `COPY_ENGINE_VERSION`; a test fails until the registry is reviewed.

## 2026-11-27

### Version in the sidebar

- The bottom of the dashboard sidebar shows the running version: the commit
  date (UTC) and short hash, such as `2026.11.27-ae25439`. The deploy script
  bakes it into the frontend and backend images, so `/health` and the System
  page report the same value instead of a fixed `0.1.0`. Builds outside the
  deploy script show `dev`.

### Catch up on fills missed during a restart

A `userFills` snapshot after a restart or reconnect holds only a wallet's
newest fills, and it also marked the wallet as polled until now. Fills between
the last poll and the snapshot were therefore never fetched, so an exit or
reduction a source made during a long downtime could be missed.

- **Snapshot catch-up.** Before snapshot recovery runs, the trading worker
  imports the fills between the wallet's last complete poll and the snapshot
  through `userFillsByTime`, then recovery replays them. A snapshot that
  already reaches back into the stored history needs no request. A failed
  request retries the snapshot from the durable inbox.
- **Honest poll time.** Realtime and snapshot fills no longer move
  `last_polled_at`; only a complete read does. The hourly pool import therefore
  also polls the monitored sources again. When the page budget cannot reach
  the oldest missed fill, a `fill_catch_up` warning names the wallet for
  `python -m app.cli.repair_fill_gaps`.
- Entries older than the 20 second entry window are still skipped, so the
  copy never opens a position at a price the source did not get.

### Automatic VPS deployment

- **Deploy on green CI.** `infra/install-auto-deploy.sh` installs a systemd
  timer that runs `infra/auto-deploy-vps.sh` every five minutes. It fetches
  `main`, waits for the `CI` workflow on the new commit, and runs the deploy
  script only when CI succeeded. The VPS polls GitHub, so no port, SSH key, or
  webhook secret is needed. The installer runs as root or with `sudo`, and the
  timer runs as the user that owns the checkout.
- **Held commits.** A commit is held instead of deployed when the configuration
  templates changed, when the deployment failed, or when `main` no longer
  fast-forwards. `--status` shows the reason and `--retry` tries again.
- **Deploy script.** `infra/deploy-vps.sh --commit <sha>` deploys an exact
  fetched commit, a lock keeps two deployments from running at once, and only
  the 20 newest `.env.before-update-*` copies are kept.

## 2026-11-18

### More candidates and a recalibrated score

A review of the pool of 2026-10-12 found two reasons for a thin pool with few
scores above 70. Discovery read 146 of the 47,827 wallets on the Hyperliquid
leaderboard, the top 100 by PnL per window, with a median account value of 11
million USD. And the low-score prune archived wallets below 70 while the
highest score in the pool was 76.6, so 92 of 122 archived wallets fell to that
one rule.

- **Leaderboard screen.** The new `hyperliquid_leaderboard_screen` source
  filters every leaderboard row on account size, month return, turnover, and
  track record, using only the download discovery already makes. On
  2026-11-18 the default screen matched 527 wallets, 2 of which were among the
  146 the windowed sources read. It takes at most 150 new candidates per run.
- **Rejections expire.** A rejected candidate that a source lists again is
  evaluated again after `import.retry_rejected_after_days`, 14 by default. A
  rejection used to be permanent, although the most common reasons are
  temporary.
- **Per-source limits.** `import.source_limits` overrides the import limit per
  source. The three Hyperdash profitable cohorts, the sources with the highest
  share of promoted candidates, now read 300 rows instead of 100.
- **Low-score prune at 55.** The cutoff drops from 70 to 55, just above the
  copy minimum of 50. On the reviewed pool, 53 of 106 wallets with at least 40
  closed trades score 55 or more, against 9 at or above 70 before.
- **Score calibration.** Full-score points move to about the 90th percentile
  of the pool: equity return from 10% to 30%, trade ROI from 4% to 2%, profit
  distribution from 0.75 to 0.5. The highest score on the reviewed pool rises
  from 76.6 to 83.4.
- **Averaging down outweighs a clean loss record.** Adds into losing
  positions cost nothing up to 20% and up to 35 points at 60%, from 20 points
  at 40%. Loss ratio drops from 40 to 25 points and losing trade rate from 15
  to 10. Four of the ten highest ranked wallets had a win rate of at least 80%
  with at least 40% of their notional added at a loss; after the change none
  of the top ten do.
- **Not validated by backtest.** The score backtest on the same data does not
  show the top ten beating a random selection, before or after these changes
  (14 day horizon: 3.3% before, 3.8% after, against 10.9% for all wallets).
  That test is weak: its wallets were admitted with hindsight and a recompute
  has no equity history. Run it on the production snapshots before trusting
  the ranking further.

## 2026-11-13

### Close all

- **Paper close-all deadlock.** Close all and stop closed every paper position
  in one transaction. It held the account lock while waiting for the next
  source wallet's lock, which deadlocked with a copy of that source, so the
  whole close rolled back after the account had already been stopped. Each
  position now closes in its own transaction. A position that cannot close,
  for example without a price, stays open and is named in the error while the
  others stay closed. The paper hard stop uses the same path.
- **Live close-all feedback.** When a live close-all returns before the
  exchange account is flat, the dashboard now says so instead of showing
  nothing.
- **Close all in Open positions.** The Open positions panel has a Close all
  button for the selected account.

## 2026-11-12

### Fixes from a full code review

- **Liquidated sources.** Hyperliquid reports a liquidation or
  auto-deleveraging with its own fill direction, so those fills were planned
  as nothing and the live copy stayed open with no source to follow. They are
  now copied as closes. Live recovery also closes a copied position once its
  source has held no position on that side for 60 seconds, as paper already
  did, and records a `live_source_flat_close` risk event. Our own forced exits
  are recorded as closes instead of opens.
- **Unified sources.** A unified or portfolio margin account keeps its equity
  in the spot USDC balance; its perp account value is a fragment. Sizing read
  that fragment whenever it was positive, which made copies of such sources
  several times too large. The account mode now decides where the equity is
  read. On a sample of large leaderboard wallets, 44 of 112 were unified.
- **Builder dex prices.** The HTTP price fallback matched a coin such as
  `xyz:BTC` to the main dex market with the same symbol. Prices now come only
  from the coin's own dex.
- **Restart after a loss limit.** Drawdown was measured from the highest index
  ever, so an account stopped by a limit was stopped again at its first entry
  after a restart. Starting a breached live or paper account now stores
  `loss_limits_reset_at` (migration `d2a4c6e8f0b3`) and the limits measure
  from there. The start confirmation says so.
- **Order expiry.** The exchange client kept the 10 second order expiry and
  signed later leverage updates and cancels with it. It is cleared after every
  order.
- **Performance snapshots.** One was stored at every reconciliation and kept
  forever. Snapshots older than 8 days are thinned to the last and the highest
  one per hour, which keeps the index history and the drawdown peak exact.

### Source selection

- No wallet scoring below 50 becomes a copy source
  (`trading_copy_min_source_score`).
- A source that is already copied keeps its place while it ranks within the
  best 12 eligible wallets (`trading_copy_source_retain_rank`). New sources
  still have to reach the top ten.

### Hard stop

- `live_trading_hard_stop_drawdown_pct` closes every position and stops the
  account when drawdown from the peak reaches it, for live and paper accounts.
  It is off by default. The Trading page shows it with the other limits.

### Security and dependencies

- Next.js 15.5.29 fixes the critical advisories reported by `npm audit`; vite
  and undici move to patched releases. `constraints.txt` gains security floors
  for certifi, filelock, and msgpack.
- The API and the deploy script warn when `DASHBOARD_DOMAIN` serves the
  dashboard over plain HTTP.

### Tests

- The integration test services use host ports 25432 and 26379. The old ports
  sat in the Windows dynamic range, where reserved blocks move between
  restarts and could make the runner fail to start Redis.

### Structure

- `live_trading_service` shrinks from 6,700 to 900 lines. Parsing, exchange
  reads, account state, reconciliation, performance, order submission, and
  closing each have a module; see the list in
  [docs/architecture.md](docs/architecture.md).
- The types both copy engines share are named for what they are:
  `CopyBatchResult` and `CopySourceAllocation` in `copy_types`, and
  `refresh_copy_allocations`.

## 2026-10-24

### Paper statistics from equity and round trips

- The paper performance panel drew the cumulative PnL of closing fills only.
  Partial closes were missing, each row paid only its closing fee, and the
  maximum drawdown ignored open positions, so the panel looked better than the
  account.
- Paper closed trades are now round trips, like live: one row per position
  from its opening fill through adds and partial closes to the fill that
  leaves it flat, with the fees of every fill and the funding paid while it
  was open. Win rate, profit factor, and the other trade figures cover every
  round trip since the last balance reset, not only the loaded rows.
- The chart shows marked-to-market PnL and the drawdown from the equity peak,
  from the 5 minute equity snapshots plus the live mark. Maximum and current
  drawdown and the recovery factor use equity, so losses in open positions
  count.
- Closed trades and recent fills were loaded with one limit shared by all
  paper accounts, so a busy account could hide another account's older trades.
  Recent fills are now limited per account, and closed trades come from the
  new per-account endpoint
  `GET /paper-trading/accounts/{account_key}/performance`.
- Source PnL in Copy sources and Source history was gross realized PnL summed
  over every paper account and every fill since the account was created. It is
  now per account, net of fees and funding, and counts only activity after the
  last balance reset, which is stored as
  `paper_trading_accounts.balance_reset_at` (migration `c5e7a9b1d3f6`,
  backfilled from the audit log).
- `GET /paper-trading` no longer returns `closedTrades` and no longer accepts
  `closed_trade_limit`.

## 2026-10-12

### Shared coins in paper accounts

- Paper copy let several source wallets hold the same coin in one paper
  account, even on opposite sides. Hyperliquid keeps one net position per
  account and coin, so paper results could include trades no real account can
  hold.
- Earlier today paper reserved each coin for one source, like live copy does.
  That blocked good trades for as long as another source held the coin, which
  can be weeks for BTC or ETH.
- Paper now lets sources share a coin when it fits in one exchange position:
  same side and cross margin. Each source keeps its own part of the position,
  sized and closed by its own fills, so one source's exit never closes
  another's part. Entries are skipped with
  `paper_market_held_on_opposite_side` when another source holds the opposite
  side, and with `paper_shared_market_requires_cross` when the coin is held in
  isolated margin or the new entry would be isolated.
- Hyperliquid has one leverage setting per account and coin. The source that
  opened the coin keeps setting it, and joining sources use the owner's
  leverage. In cross margin the setting only decides the margin locked, not
  size, PnL, or liquidation.
- Live copy still reserves each coin for one source. It will follow once the
  paper results show the sharing is worth it, so paper deliberately differs
  from live here until then.
- Paper positions that several sources hold on opposite sides from before
  today stay open and follow their sources' exits, but take no adds.

## 2026-10-11

### Hourly pool reimport

- Pool reimport now starts 60 minutes after the previous run finished instead
  of 30 (`pool_fill_import.interval_seconds: 3600`). Scoring and pruning follow
  each reimport that stored new fills, so they also run hourly.

### Fill imports keep the newest fills

- Hyperliquid returns the oldest 2,000 fills of a time range per request, and
  imports read forward from 90 days back until a five page limit. For a busy
  wallet with more than about 10,000 fills in that window, the import stopped
  weeks before now, and later polls only continued from the time of the
  import, so the newest weeks were never stored. In a recent discovery run 20
  promoted wallets missed between one and 54 days of their newest fills, and
  some were then archived as stale or low scoring.
- Imports now read one page forward, which covers most wallets. When that page
  is full, they anchor on the newest page and read back in windows sized by the
  wallet's fill rate, so a page limit cuts the oldest history instead and the
  stored fills never have a gap.
- `python -m app.cli.repair_fill_gaps` finds and fills gaps left by the old
  reader, including the missing stretch up to each wallet's last poll.
  `--include-archived` also repairs archived wallets and lists those that had
  missing fills, so they can be reviewed and readmitted.
- A manual fill import reports when the page limit kept only the newest
  history.

### Job timers

- Running background jobs show a timer that counts up from their start, in the
  jobs panel, the Discovery run panel, and the status bar. Finished, failed,
  and canceled jobs show how long their last run took.
- A job that has never run no longer shows "Finished -".

### Shared Hyperliquid request budget

- Every process now measures its Hyperliquid info requests: weight per minute
  split into copy execution and background work, the heaviest minute, time
  spent waiting for budget, 429 responses, and the most expensive request
  types. Workers report it with their heartbeat and the System page shows all
  processes against the 1,200 per minute limit per IP address. A 429 response
  raises a warning.
- Hyperliquid's limit is per IP address, so running more processes cannot make
  imports faster. The trading worker and the maintenance worker each had a
  fixed 550 per minute, even when the trading worker used little of its share.
  The backend and both workers now draw from one budget of 1,100 per minute in
  Redis, so maintenance work can use whatever copy execution and the dashboard
  leave. Copy execution still goes first: background work must leave 60 in the
  bucket, and a large fill page reserves its full weight before it is sent.
- If Redis cannot be reached, each process falls back to its own 550 per
  minute, as before, and tries Redis again after 30 seconds. The System page
  warns when a process runs outside the shared budget.

### Faster discovery, reimport, and scoring

Every Hyperliquid request the maintenance worker makes passes one rate budget,
so the jobs now spend less of it on repeated work.

- The three leaderboard sources downloaded the 39 MB leaderboard once each and
  looked up every master's subaccounts once per window, about 300 lookups of
  weight 20 per run. They now share one download and one lookup per master per
  run, and a master whose subaccounts were listed within the last 24 hours is
  skipped (`import.subaccounts.recheck_hours`). The two vault sources share one
  vault list.
- Subaccounts without perp value are valued from the spot balances the lookup
  already returns. The account mode request runs only when the subaccount holds
  spot USDC, and the separate spot request is gone.
- A promoted discovery wallet no longer has its full 90-day fill history
  downloaded a second time by its first pool import. The candidate backfill
  counts as that poll.
- Scoring read every scored wallet's account mode (`userAbstraction`, weight
  20) in every run, ten times the cost of its perp state. The mode is now cached
  on the wallet for 24 hours (`risk.current_drawdown.user_abstraction_refresh_hours`)
  and read again when the account value comes out as zero, so the live risk
  step costs about a sixth of the weight.
- Integration tests close the app's cached database engine after each test, so
  a test that writes operation status after another one no longer fails with a
  closed event loop.

### Dashboard redesign

- The dashboard has a new design and structure. Seven pages replace nine:
  Overview, Trading, Activity, Wallets, Discovery, Analytics, and System. The
  old routes redirect: `/accounts` and `/paper-trading` to `/trading`,
  `/live-feed` to `/activity`, and `/ops` and `/database` to `/system`.
- A status bar on every page shows the trading mode, network, API, Postgres,
  and Redis health, realtime wallet slots, and running jobs with progress.
- The Overview explains the current state in a sentence and shows accounts, the
  wallet pipeline from discovered candidates to wallets followed live, a list of
  problems that need attention, background jobs, top ranked wallets, and recent
  events.
- Trading merges the former Accounts and Trading pages into one view per
  account, with an account switcher, headline figures, performance and risk
  panels, open positions, copy sources, history tabs, and account details.
  Destructive actions ask for confirmation in a dialog that explains the
  consequence, and starting a live account now asks for confirmation too.
- Wallets can be filtered, searched, and sorted on every score metric, show
  their score components as small bars, and archived wallets have their own tab
  with a Readmit action. The wallet page explains each score component and links
  to the Hyperliquid explorer.
- Discovery shows exact funnel counts per source from the analytics endpoint,
  why candidates are rejected, and pages through all candidates instead of the
  first 500.
- Activity filters events by category, searches payloads, expands raw payloads,
  and can pause the stream.
- System combines health, database statistics, and the cleanup tools in tabs.
- Light and dark themes follow the operating system and can be pinned from the
  sidebar. Type is IBM Plex Sans and Mono, self-hosted from npm. Numbers use
  en-US formatting with a real minus sign, and times show as relative times
  with the full timestamp on hover.
- Business logic moved out of components into tested modules under
  `frontend/src/lib`.

### Larger text

- Text is larger across the dashboard: tables and body text 14px instead of
  13px, and secondary lines, table headers, and status text 13px instead of
  11px. Muted text has more contrast in both themes.
- A text size setting in the sidebar makes the whole interface about 9% or 19%
  larger. It is stored in the browser.
- Figure labels and sub lines wrap to two lines instead of being cut off.

### Fixes

- A canceled background job showed "Stopping" forever because the cancel flag
  stayed in its payload. It now shows Canceled.
- The paper total PnL on the Trading page was gross of fees and funding. Paper
  and live figures now use the same net semantics everywhere.
- The wallet page rendered up to 5,000 rebuilt trades at once; it now pages
  through them.
- The live event stream closed every five seconds, so the feed kept falling back
  to polling. redis-py 8 times out socket reads after five seconds by default,
  and the stream blocked for ten. It now blocks for four seconds and sends a
  keepalive.

### Documentation

- The VPS guide installs Docker from the official Docker apt repository, since
  Ubuntu's `docker.io` package lacks the `docker compose` plugin. It adds `ufw`
  rules, swap for servers under 4 GB of RAM, and notes that Docker's published
  ports bypass `ufw`.
- First install creates `backups/postgres` before the first start, so Docker
  does not create it as root and break the host-side backup and export scripts.
- Moving from an external database covers a new VPS taking over from another
  machine, with the source URL entered at a hidden prompt.
- Live trading must run from one deployment per Hyperliquid account.

## 2026-10-10

### Ten copied sources

- The top 10 ranked wallets are copied, each with 20% of the account, a 200%
  allocation budget. The exposure caps (3x a source's allocation and 3x the
  account) still bound the total size, and the budget may not exceed the total
  exposure cap.

### Faster discovery backfill

- Discovery reads each candidate's equity curve (one light request) before its
  fills, and rejects candidates with an equity drawdown above 40% or, with the
  new `quality.require_positive_equity_return` setting, without a positive
  return, before any fill is fetched. Fills cost Hyperliquid rate-limit weight
  per row returned, and in a measured run more than half of the fetched rows
  belonged to candidates that were rejected afterwards. The curve is reused for
  scoring, so no candidate costs more than before.
- Fill imports no longer lose fills that share the last millisecond of a full
  page; the next page starts at that millisecond and skips fills already read.
- A discovery run now finishes candidates an interrupted earlier run left
  behind. Before, a deploy, restart, or rate-limit pause during backfill left
  the remaining candidates unprocessed for good, because later imports skip
  existing candidates and only backfilled their own.

### Review fixes

- An exit that the order book could not fill in paper is now retried by paper
  recovery, as live retries an IOC exit without a match. Before, the paper
  position stayed larger than the source's until the source closed fully.
- A paper account's total PnL and return on the Accounts page are net of fees,
  like the Trading page and live accounts. The Accounts page also shows when a
  paper account is exit-only.
- The paper drawdown limit measures from the account's peak equity since the
  last reset, stored on the account, instead of the highest snapshot in the
  last 35 days. Migration `e8a2c4f6d1b3` adds the column and fills it from the
  existing snapshots.
- Manual paper closes lock the account before the position, the order the copy
  engine and the paper risk loop use, so they cannot deadlock. The copy engine
  no longer reads prices from Hyperliquid while it holds account locks.
- Postgres, Redis, and Caddy are pinned to their latest patch releases.

### Data and infrastructure

- Production live trading signs only with a Hyperliquid API wallet, which can
  trade but cannot withdraw. The signing key is checked with Hyperliquid
  `userRole` during reconciliation and on every start; a main wallet key makes
  the account exit-only. The Ops page shows the Live Signing Key per account.
- A one-off `migrate` Compose service applies migrations before the backend
  and workers start, and `infra/deploy-vps.sh` runs the whole VPS update:
  backup, pull, build, migrate, head check, and health check.
- Docker logs rotate at 10 MB with five files per service. Postgres, Redis,
  and Caddy images are pinned and updated by Dependabot. Local Compose ports
  are published on `127.0.0.1` only.
- The backend runs on Python 3.14 everywhere: Docker, CI, and local
  development through `.python-version`.
- Documented how to copy backups off the VPS, what to do after a suspected
  compromise, and Hyperliquid's S3 fill history.

### Paper simulation shares the live decision rules

- Paper and live copy now call one decision module, `copy_decision`, for entry
  rules, target-position sizing, exit sizing, final-close detection, and the
  combination of small partial closes. The shared reading of source fills,
  source account state, and market prices moved out of the paper service into
  `copy_signal_service`, and the account and source loss rules into
  `copy_risk_rules`.
- Fixes found by sharing the rules: paper exits are no longer blocked by price
  drift, a final source close now closes the whole paper position at once, and
  paper combines partial closes below the minimum order like live does.
- Paper accounts apply the live loss limits: 10% over a rolling 24 hours, 20%
  over 7 days, and 25% drawdown from the peak, measured on marked-to-market
  equity snapshots, plus the 5% per-source loss limit. A breach makes the paper
  account exit-only until it is started again.
- Paper market simulation: entries and exits fill against the Hyperliquid order
  book like a live IOC order within the live limit slippage, so they can fill
  partially or not at all. Open positions pay or receive hourly funding from
  Hyperliquid funding history, and positions are liquidated with isolated or
  cross margin rules using maintenance margin from exchange metadata. Paper
  positions copy the source's margin mode.
- Migration `d7f1b3c5e9a2` adds paper margin mode, funding, exit-only state,
  equity snapshots, funding payments, and the `liquidation` paper fill action.

### Documentation

- Short README, this changelog, a plain-language overview, a development guide,
  and a risk model document that records the lessons from the loss incident.
- Removed the outdated Codex model routing document.

### Strategy and scoring

- Wallets are ranked on the return and drawdown of their own equity curve from
  Hyperliquid portfolio history, with averaging down penalized and
  copyability measured at our copy size. Wallets whose trades fall below the
  minimum order at our size are capped.
- Minimum 20 closed trades and shrinkage toward a neutral score until 40.
- Daily score snapshots and the `python -m app.cli.score_backtest` tool.
- Pruning archives wallets instead of deleting them; discovery readmits them
  after 30 days. Ops reports discovery source health.
- Migration `c4e8a2f6b1d3`.

### Execution latency

- Shared pooled info client, cached allocation snapshots, lane synchronization
  only on change, cached source account state with a warm-up loop, cached SDK
  exchange objects, and a weight-based Hyperliquid rate limiter that serves copy
  execution first. WebSockets reconnect when a heartbeat goes unanswered.

### Sizing and live risk

- Copied entries are sized against a target position instead of rounding each
  small source fill up to the minimum order. Notional exposure caps of 3x the
  source allocation and 3x account equity, equal-weight allocation over five
  sources, rolling account loss limits, and a per-source loss limit.

### Platform and security

- Dashboard on Node.js 24 LTS and Tailwind CSS v4; dependency updates through
  Dependabot; SQLAlchemy 2.1 typing.
- Hardened dashboard authentication, login throttling, Next.js security
  updates, and a green CI with lint, format, type checks, dependency audits,
  coverage, and Hypothesis property tests.

## 2026-07-10 to 2026-08-06

- Live copy lifecycle, durable live work queue, cash-flow-adjusted account
  performance, the live funding ledger, the accounts page, scoring
  optimizations, operation progress and cancellation, and recovery of abandoned
  job locks after worker restarts.

## Development phases (2026-06 to 2026-07-10)

### Phase 1

This repository currently contains the foundation:

- FastAPI backend with `/health`
- Redis and local Postgres connection checks
- Worker entrypoint placeholder
- Next.js internal dashboard shell
- Docker Compose for backend, trading worker, maintenance worker, frontend, local Postgres, Redis, and Caddy
- Paper-first config defaults with one explicit `LIVE_TRADING_ENABLED` switch

The dashboard uses a compact operations interface with grouped navigation for
execution, intelligence, and system views. Shared semantic UI tokens and
reusable panel, metric, control, button, status, and table primitives keep every
page visually consistent. Status colors are reserved for actual state, risk,
and outcome information. Account selection and account lifecycle actions are
kept in a dedicated control bar instead of being mixed into global page status.
All large data tables remain horizontally scrollable on narrow screens, and the
application includes loading, not-found, and recoverable error states.

### Phase 2

The database layer uses Alembic migrations and SQLAlchemy models.

Current schema includes:

- `watched_wallets`
- `wallet_fills`
- `wallet_positions`, current open perp positions with `position_value_usd`
- `wallet_scores`
- `wallet_score_snapshots`
- `active_copy_wallets`
- `copy_signals`
- `copy_trades`
- `source_trade_links`
- `source_trades`
- `source_trade_ignored_fills`
- `source_trade_sync_states`
- `risk_events`
- `settings`
- `job_locks`
- `realtime_execution_inbox`, durable realtime copy work and retry ownership
- `trading_accounts`, generic paper and live account registry
- `trading_positions`, live-ready account/source/coin position state
- `trading_orders`, idempotent order intent and exchange status records
- `trading_order_dispatches`, append-only live exchange-attempt ledger and delivery state
- `trading_close_all_operations`, resumable live close-all workflows
- `trading_close_all_items`, per-position close-all progress and latest order
- `trading_reconciliation_runs`, auditable live reconciliation results and
  component completeness
- `trading_fills`, reconciled paper or live execution fills
- `trading_funding_payments`, idempotent signed Hyperliquid funding ledger for live accounts
- `trading_account_cash_flows`, idempotent external deposit and withdrawal ledger
- `trading_account_performance_snapshots`, cash-flow-adjusted live account return history
- `paper_trading_accounts`
- `paper_copy_allocations`
- `paper_positions`
- `paper_copy_fills`, simulated paper fills with source perp equity snapshots
- `audit_logs`

`wallet_fills.notional_usd` is stored for imported fills and backfilled from
`price * size` by migrations when older databases are upgraded.

Run migrations from the repository root:

```bash
.\.venv\Scripts\python.exe -m alembic -c backend\alembic.ini upgrade head
```

Check current migration:

```bash
.\.venv\Scripts\python.exe -m alembic -c backend\alembic.ini current
```

When running with Docker Compose on an existing deployment, stop the API and
workers before applying schema changes:

```bash
docker compose -f docker-compose.vps.yml stop backend trading-worker maintenance-worker frontend caddy
docker compose -f docker-compose.vps.yml run --rm --no-deps backend python -m alembic upgrade head
```

Phase 6 migration `e5a1c7d9b3f2` adds account lifecycle and integrity controls:

- It preserves financial child rows and creates disabled archived parent rows for
  unambiguous legacy orphans.
- It stops for manual review if account types conflict, orphan account types are
  ambiguous, or duplicate active live routes contain history or active state.

Migration `a7d3e9f1c5b2` removes the former global live-entry gate and restores
accounts that were automatically moved to `exit_only` by its migration default.
`LIVE_TRADING_ENABLED` in `.env` is the only global live execution switch.
Migration `b8e4f0a2d6c1` expands wallet fill ingest latency to `BIGINT` so old
snapshot fills cannot overflow during realtime ingestion.
Migration `c9d5a1e7f3b2` stores the authoritative live margin mode on orders and
positions so cross and isolated execution survive retries, reconciliation, and
dashboard reads.

After upgrade, verify the current migration head before restarting the backend
and both workers. Starting an individual live account still requires complete
fresh reconciliation and the normal account lifecycle checks.

Migration `d1f6a9e4c2b3` adds the live-copy lifecycle foundation. It adds the lifecycle
state tables, source lifecycle key columns on live positions, the global
`watched_wallets.copy_eligibility_started_at` selection epoch, and strict
restart/bootstrap rules for live source attribution. On a deployment, apply the
migration, then verify the revision before starting workers:

Migration `e3b7f9d8c4a1` adds the unified durable live-copy work queue and
explicit execution timing columns. Realtime ingestion and every recovery path
now converge on one unique work item per source fill.

Migration `f9a1c5d2e7b4` changes live order dispatches into an append-only
attempt ledger. Existing rows are backfilled as attempt 1. A logical
`TradingOrder.client_order_id` remains the source-part idempotency key, while
each exchange submission uses its own deterministic 128-bit CLOID.

Migration `a2c4e6f8b0d1` adds the live funding-payment ledger. Live
reconciliation imports signed USDC funding payments from Hyperliquid separately
from trade fills. Live net realized PnL is Hyperliquid `closedPnl`, minus
Hyperliquid fill fees, plus signed Hyperliquid funding.

Migration `b3d5f7a9c1e2` adds the external account cash-flow ledger and
cash-flow-adjusted live performance snapshots.

Migration `d6a8c1e4f9b2` adds transactional wallet fill revisions so scoring
refreshes only changed wallets. Migration `e1f4a7c9d2b6` adds partial raw-fill
indexes for scoring. Migration `f3b7d9a1c5e8` adds the ordered source-trade
stream index. Migration `c4e8a2f6b1d3` adds wallet equity metrics, daily score
snapshots, the averaging-down trade column, new score columns, and wallet
archiving; it marks every materialized trade set for one rebuild on the next
scoring run. Migration `d7f1b3c5e9a2` adds the paper market simulation and
paper risk state. The current head is listed in
[docs/deployment.md](docs/deployment.md#updating-an-existing-vps).

```bash
python -m alembic current
```

The command must show the current head. Do not start the backend or workers
until that revision is current.

For an existing VPS deployment after pulling this phase:

```bash
mkdir -p backups/postgres
docker compose -f docker-compose.vps.yml exec -T postgres \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > backups/postgres/pre-live-copy-lifecycle.dump
test -s backups/postgres/pre-live-copy-lifecycle.dump
docker compose -f docker-compose.vps.yml build backend trading-worker maintenance-worker frontend
docker compose -f docker-compose.vps.yml stop backend trading-worker maintenance-worker frontend caddy
docker compose -f docker-compose.vps.yml run --rm --no-deps backend python -m alembic upgrade head
docker compose -f docker-compose.vps.yml run --rm --no-deps backend python -m alembic current
docker compose -f docker-compose.vps.yml up -d backend trading-worker maintenance-worker frontend caddy
```

### Phase 3

Wallet management is available through the API and dashboard.

API:

- `GET /wallets`
- `POST /wallets`
- `GET /wallets/{address}`
- `PATCH /wallets/{address}`
- `DELETE /wallets/{address}`

Dashboard:

- `http://127.0.0.1:3000/wallets`

Example wallet payload:

```json
{
  "address": "0x0000000000000000000000000000000000000000",
  "label": "Research wallet",
  "notes": "Candidate source wallet"
}
```

### Phase 4

Historical Hyperliquid fill import is available as a manual operation.

API:

- `GET /wallets/{address}/fills`
- `POST /wallets/{address}/fills/import`

Import request defaults to the last 30 days:

```json
{
  "days": 30,
  "maxPages": 25,
  "targetFills": 10000,
  "aggregateByTime": false
}
```

Dashboard:

- Use `Import fills` in the Wallet Pool row.
- Open a wallet detail page from the address link to inspect recent fills.
- Wallet detail pages show 24h, 7d, 30d, 60D score-window, and all-time
  performance windows from reconstructed source trades. Close-only and
  pre-existing-position fills are excluded from these windows.
- Wallet detail pages also show current perp state, open position times when
  reconstructed, unrealized PnL, current unrealized drawdown, and spot balances.

Notes:

- Hyperliquid `userFillsByTime` is queried through `POST /info`.
- Wallet detail current state queries Hyperliquid `perpDexs`, then fetches
  `clearinghouseState` for default perp plus each known perp dex. Perp account
  value and open positions are aggregated across those venues. Position storage
  is only synced when every requested perp state fetch succeeds.
- Hyperliquid `userAbstraction` and `spotClearinghouseState` are queried
  separately. If a wallet is unified, account value and current drawdown
  denominator use unified USDC from `spotClearinghouseState`; `perp_equity_usd`
  remains the raw perps-only value.
- Each response is capped by Hyperliquid, so large backfills are paged conservatively.
- Imported fills are deduplicated by `wallet_address + external_fill_id`.
- By default, imports only store perp fills; spot-only wallets can be pruned.
- `targetFills` is counted after filtering, so `targetFills: 10000` means up to
  10k stored perp fills, not 10k raw spot/perp fills.
- Fill rows store only compact configured raw payload fields to keep database growth under control.
- Database stats use a fast fill summary by default. Add
  `exact_fill_stats=true` to `GET /database/stats` when an exact
  `wallet_fills` scan is needed for diagnostics.
- The Database page exposes per-index storage and scan counts so large unused
  indexes can be reviewed before any schema change.
- Docker Compose gives the Postgres container a 512 MB shared memory limit so
  heavier aggregate and cleanup queries do not hit Docker's small default
  `/dev/shm` limit.
- The Database page also includes manual fill retention cleanup. It defaults to
  dry-run, keeps 90 days, and protects active, realtime, copy-enabled, open
  paper-position, source-position, live-position, in-flight-order, active
  paper-allocation, and top scored wallets.
- The Database page includes separate ignored-fill cleanup for raw close-only
  and pre-existing-position fills that are not needed for reconstructed source
  trades.
- Wallet scores can be recalculated synchronously with `POST /scores/recalculate`
  or started as a background dashboard operation with
  `POST /scores/recalculate/start`.
- Wallet pool list and wallet detail responses include `poolRank`, which is the
  current rank among wallets with a stored score.
- Scoring reconstructs source perp trades and ignores close-only PnL from positions that opened before the observed import window.
- Close-only and pre-existing-position fills are diagnostics only. They do not
  reduce wallet score or discovery quality because they usually mean the import
  window missed the original entry.
- Reconstructed source trades are materialized in `source_trades` and refreshed
  only when the wallet's database-maintained `fill_revision` changes. Insert and
  delete statement triggers increment the revision in the same transaction as
  the fill mutation, including concurrent realtime imports.
  Changed wallets are rebuilt through a server-side fill stream in bounded
  batches. Progress and cancellation are checked every 25,000 relevant fills,
  and each completed wallet is committed as a durable checkpoint so a later
  failure does not restart already-finished wallets.
- Recurring scoring does not recalculate trade PnL, ROI, concentration, or
  realized drawdown from millions of raw fills. Those metrics come from the
  smaller materialized `source_trades` set. The raw-fill query only keeps the
  exact score-window fill count, first fill, latest non-liquidation activity,
  and liquidation event summary.
- Partial raw-fill indexes support non-liquidation recency, liquidation event
  ordering, and source-trade stream ordering without blocking normal fill
  ingestion while the indexes are built.
- Wallet detail source trades default to all materialized history for the
  wallet. Callers can still pass `days` to inspect a bounded window.
- Wallet score values on the same page remain score-window metrics and are
  labeled separately from all-history source trade totals.
- Wallet detail open perp positions show live unrealized PnL from Hyperliquid
  plus realized PnL, add fills, reduce fills, and liquidation fills from open
  reconstructed source trades when available.
- Score-window realized PnL and Profitability include realized partial closes
  from still-open source trades. Win rate and closed-trade count still only
  count fully closed reconstructed trades.
- Materialized source trades store whether an observed close was a liquidation,
  the liquidation fill count, and liquidation notional so trade history can tag
  affected closed trades. Scoring uses forced exits as normal component inputs:
  severity reduces Risk and liquidation close-fill ratio reduces Copyability,
  while there is no standalone final-score liquidation deduction.
- Recency score uses the latest non-liquidation trading fill, so opens, adds,
  reduces, closes, and flips count as activity while liquidation fills do not.
- Consistency score measures repeatability and evenness through profit
  distribution, largest-win dependency, ROI stability, downside stability,
  active-day regularity, and max inactive gap. It does not score win rate or
  profit factor.
- The score ranks wallets by their own history. Copies are sized from the
  source's equity, so the score uses the wallet's return and drawdown on its own
  equity, read from the Hyperliquid `portfolio` equity curve and stored in
  `wallet_equity_metrics`. Deposits and withdrawals never count as returns.
- Profitability combines the 30 day time-weighted equity return (50%, full
  score at 10%), capped average trade ROI (20%), and median trade ROI (30%).
- Risk uses the equity-curve drawdown, which includes unrealized losses, and
  penalizes adds into losing positions (averaging down). The closed-trade
  drawdown is only a fallback when equity history is missing.
- Copyability scales each closed trade to our per-source allocation, based on
  the live account equity or `copyability.reference_equity_usd`, and scores how
  many trades reach the minimum order. When fewer than half do, the final score
  is capped, so very large wallets whose trades map to cents at our size cannot
  enter the copy set.
- Wallets need 20 closed trades, and profitability, consistency, and risk are
  pulled toward a neutral 50 until a wallet has 40 closed trades.
- Every scoring run writes a daily `wallet_score_snapshots` row per wallet for
  later backtests. Run `python -m app.cli.score_backtest` to check whether the
  score predicted later wallet performance against random selections.
- Score rows are kept only for active pool wallets, so archived wallets do not
  remain rankable through stale scores.
- Wallet detail pages show reconstructed source trades from `GET /wallets/{address}/source-trades`.

### Phase 5

Realtime fill monitoring is available through the trading worker, Redis, API events, and dashboard.

Automated sourcing runs through Discovery. Hyperliquid leaderboard data is used
as a discovery source, not as a separate direct-to-pool import flow.

Worker runtime:

By default, `worker_role` is `all`, which starts both trading and maintenance
loops in one process. Run `python -m app.workers.monitor_worker` with
`WORKER_ROLE=trading` to run realtime copy execution, copy recovery, and live
reconciliation, or
`WORKER_ROLE=maintenance` to run only discovery, pool reimport, scoring, and
pruning.

Docker Compose runs two dedicated worker services and overrides
`WORKER_RUN_IN_API_PROCESS=false` for the backend service:

- `trading-worker`: realtime top-wallet subscriptions, realtime fills, paper
  copy, live copy when enabled, copy recovery, and live reconciliation.
- `maintenance-worker`: discovery, pool reimport, scoring, and pruning.

Each runtime acquires renewable Postgres capability leases named
`worker_runtime:trading` and `worker_runtime:maintenance`. An `all` worker owns
both capabilities. A duplicate worker waits and retries before starting its
loops instead of opening a second realtime subscription or maintenance
scheduler. Worker containers receive a 40 second stop grace period so the normal
30 second shutdown drain can release leases and durable claims. Every
renewal has a deadline shorter than the lease TTL. Renewal timeout or ownership
loss sets the runtime stop signal before the owner task is canceled, so intake,
heartbeat, and supervised loops stop together.

Long-running loops are supervised by name. An unexpected exit records the
failure, waits for the configured restart delay, and restarts the loop. Worker
heartbeats include the process instance, capabilities, per-loop state, restart
counts, last progress, and realtime execution queue health. The Ops Health page
uses this payload instead of treating a live heartbeat as proof that every loop
is healthy.

The trading worker commits every realtime source fill, its paper execution
payload, and a unique `live_copy_work` item in one Postgres transaction. The
bounded in-process queues are low-latency wakeup buffers only. Paper execution
continues to use `realtime_execution_inbox`. Live execution claims only
`live_copy_work`, in canonical per-source order, with `FOR UPDATE SKIP LOCKED`.
Both consumers retry failures with bounded backoff and reclaim stale claims
after a crash. Queue overflow cannot lose accepted work. Shutdown closes
WebSocket intake first and returns interrupted claims to pending state.
When idle, both consumers poll their durable Postgres work table every five
seconds as a bounded fallback for a restart or lost local wakeup. An in-process
queue item wakes the consumer immediately. Redis is not an execution queue
because event delivery is best effort and must never determine trading work.

The copy execution hot path avoids repeated network and database work. Both
execution consumers share one pooled, execution-priority Hyperliquid info client
and one live trading client that reuses the SDK exchange per account and skips
unchanged leverage updates. Execution reuses the allocation snapshot from the
latest realtime refresh, skips live lane synchronization while the active source
set and account lifecycles are unchanged, and reuses recent source account state
for pure entries on coins the source already holds. Exits, flips, and new coins
always read fresh source state. A `source-state-warmup` loop keeps the state of
active sources with open positions fresh at background priority. A per-process,
weight-based limiter follows Hyperliquid's documented info request weights and
serves copy execution before background requests, and every WebSocket
reconnects when a heartbeat ping goes unanswered.

Redis Streams powers the recent event feed and SSE resume cursor. Runtime event
publication is presentation-only and best effort. Redis latency or failure is
logged but cannot prevent fill persistence, live execution, paper execution, or
recovery. Raw fill, result, and error events are collected during processing and
published as bounded batches after their durable paper or live execution path.
Startup recovery runs in the background and prioritizes live copy before paper
copy.

API:

- `POST /wallets/fills/import-pool`
- `POST /wallets/prune-all`
- `GET /events/recent`
- `GET /events` Server-Sent Events stream
- `GET /ops/health`
- `GET /analytics`
- `GET /trading/accounts`
- `POST /trading/accounts/live`
- `PATCH /trading/accounts/{account_key}/status`
- `DELETE /trading/accounts/{account_key}`
- `POST /trading/accounts/{account_key}/start`
- `POST /trading/accounts/{account_key}/stop`
- `POST /trading/accounts/{account_key}/disable`
- `POST /trading/accounts/{account_key}/close-all-and-stop`
- `POST /trading/accounts/{account_key}/reconcile`
- `POST /trading/positions/{position_id}/close`
- `POST /trading/testnet/orders`
- `GET /paper-trading`
- `POST /paper-trading/accounts`
- `DELETE /paper-trading/accounts/{account_key}`
- `POST /paper-trading/accounts/{account_key}/start`
- `POST /paper-trading/accounts/{account_key}/stop`
- `POST /paper-trading/accounts/{account_key}/close-all-and-stop`
- `POST /paper-trading/positions/{position_id}/close`
- `POST /paper-trading/sources/{source_wallet}/close`

`GET /trading/accounts` returns the generic paper/live account registry plus
live positions, recent live fills, and recent live order attempts for Trading
dashboards. `GET /paper-trading` remains the paper simulator summary and manual
paper action API. Use `include_market_prices=false` for fast server-rendered
navigation and `refresh_allocations=true` only when the caller explicitly needs
to rewrite copy allocations.

Dashboard:

- `http://127.0.0.1:3000/live-feed`
- `http://127.0.0.1:3000/analytics`
- `http://127.0.0.1:3000/ops`
- `http://127.0.0.1:3000/accounts`
- `http://127.0.0.1:3000/trading`

Notes:

- The trading worker subscribes to Hyperliquid `userFills` for up to
  `max_realtime_wallets`.
- Realtime subscriptions are derived from the same paper allocation refresh used
  by the paper summary and copy engine. When live trading is enabled, sources
  with open live exposure reserve slots first and the remaining slots go to the
  highest scored eligible copy candidates. Paper-only exposure does not displace
  live candidates and continues through historical fill import and paper-copy
  recovery. In paper-only mode, open paper-position sources retain realtime
  priority. The worker checks the desired subscription list every
  `realtime_subscription_refresh_seconds` and reconnects when the list changes
  or when Hyperliquid does not acknowledge every requested wallet within one
  refresh interval.
- The worker persists confirmed Hyperliquid `userFills` subscriptions separately
  from desired realtime slots. Allocation refresh records monitored time in
  `wallet_monitoring_stats` only for wallets with a confirmed subscription. The
  trading dashboard exposes monitored duration and realized PnL per monitored
  hour for each source wallet. Paper rows use the paper fill ledger. Live rows
  use all-time source-attributed `trading_fills`, divided by the same wallet's
  accumulated monitored seconds. Historical monitored time never determines
  current state.
- Automated sourcing runs through Discovery using `backend/config/discovery.json`.
- Discovery defaults to Hyperliquid 1D, 7D, and 30D leaderboard sources,
  Hyperliquid 7D and 30D vault leaders, leaderboard subaccounts, HyperTracker
  PnL segments, HyperTracker avg daily perp PnL leaderboard, and configured
  Hyperdash profitable cohorts. All-time leaderboard discovery is available as
  a manual source, but it is not enabled by default because it is less useful
  for current copy trading candidates.
- Vault discovery imports open normal vault addresses and their leader wallets as
  separate candidates, while skipping HLP protocol parent/child vaults. Vaults
  below the discovery `min_account_value_usd` threshold are skipped before the
  source limit is filled. Vault leader sources rank by their own window ROI
  first, 7D or 30D, then TVL as the stability tie-breaker.
- Discovery auto-import runs every 6 hours by default.
- Discovery config is organized into discovery sources, import scheduling,
  prefiltering, candidate backfill, quality checks, and promotion.
- Discovery candidate backfill and pool fill reimport use 90 days of historical
  fills by default so source-trade reconstruction has a larger entry window.
- Pool reimport and shared fill-import guards live in
  `backend/config/pool_fill_import.json`.
- Discovery imports only new addresses, skipping wallets already in candidates or in the pool.
  Archived wallets are evaluated again 30 days after archiving.
- Discovery prefilters new candidates, then backfills accepted candidates.
- Candidates that pass backfill quality checks, including at least 20 closed
  trades and at most 40% equity drawdown, are inserted directly into the wallet
  pool.
- Several discovery sources are unofficial endpoints. `/ops` shows each source's
  last success and consecutive failures and warns when one breaks or returns no
  wallets. Check each source's terms of use before relying on it.
- Discovery retries Hyperliquid 429 responses with backoff and stops the current
  backfill batch cleanly if rate limits persist.
- Manual pruning runs through `POST /wallets/prune-all`, which applies orphan-fill,
  zero-fill, stale-fill, minimum closed-trades, equity drawdown, and low-score
  cleanup in one reviewed operation. Wallet rules archive instead of deleting:
  archived wallets leave the pool, scoring, and copying, but keep their
  reconstructed trades, score snapshots, and equity history for backtests.
  `GET /wallets?archived=true` lists them.
- Current drawdown is handled by scoring and paper allocation filters, not by
  the normal manual prune flow.
- The Database dashboard surfaces backend proxy and validation errors directly
  when manual prune cannot run, so a missing backend process or invalid request
  is visible instead of a generic failure banner.
- The frontend backend proxy uses `SERVER_API_BASE_URL` as the only upstream in
  production containers. In local development it can fall back to the configured
  local backend URL.
- Pruning and direct wallet deletion use one wallet dependency policy. They
  protect sources with active copy state, open source, paper, or live positions,
  active paper allocations, legacy open copy trades, or non-terminal trading
  orders. `DELETE /wallets/{address}` returns `409` while any protection remains.
- Manual wallet deletion removes research and materialized source data,
  including fills, scores, equity metrics, monitoring state, reconstructed
  source trades, ignored-fill state, inactive allocations, and legacy copy
  links. Discovery records and completed paper or live execution history remain
  available for audit.
- Wallet risk scoring can include current open perp drawdown from Hyperliquid.
  It also calculates open position stress from live unrealized loss, margin
  usage, and notional exposure. Unified wallets use unified account value from
  `spotClearinghouseState` as the denominator; standard wallets use perps
  account value. `backend/config/scoring.json` controls whether live state is
  enabled, fetch concurrency, missing-state penalty, max risk penalties, and
  current-drawdown final score caps. By default, current drawdown penalty scales
  from 5% to 75% drawdown, and the final score cap scales from 25% to 100%
  drawdown.
- Live current-drawdown enrichment has a five-minute run budget and checks
  the strongest history-based candidates first. Wallets not completed inside
  that budget still receive refreshed history scores with live risk marked
  unavailable, so scoring and score-dependent prune cannot remain blocked.
- Wallet detail pages include a Detailed scoring modal next to the score header.
  It shows gross score, penalty, final score before sample cap, component
  weights, weighted scores, live risk score cap, and the input-level subscores
  behind profitability, consistency, risk, copyability, recency, and penalty
  scoring.
- The Analytics tab aggregates pool coverage, score distribution, drawdown
  state, opportunity wallets, risk watchlists, 30D source and coin performance,
  paper source performance, skip reasons, discovery funnel quality, and data
  freshness from `GET /analytics`.
- Paper allocation only selects positive-score enabled wallets. When current
  drawdown scoring is enabled, the source wallet must also have
  `current_drawdown_status = "ok"` from its latest score.
- Pool wallets are incrementally refreshed from their last poll time with a small overlap.
- Manual pool reimport forces the enabled pool to refresh regardless of last poll time.
- The maintenance worker runs pool reimport every 30 minutes by default.
  Scoring and configured prune rules run after that import only when it persisted
  new fills.
- Worker pruning is intentionally sharp by default. `backend/config/prune.json`
  sets `wallet_prune_worker_dry_run` to `false`, so scheduled pruning deletes
  matching wallets and related rows after pool import.
- Discovery import, pool import, scoring, pruning, and paper-copy recovery use
  database-backed job locks so worker services and manual dashboard actions do
  not run the same long job concurrently.
  Job owners renew these leases at least every 30 seconds. A row without a
  renewal for 90 seconds is stale and can be taken over even when its long
  safety TTL has not expired.
- The home dashboard shows live stage text and compact progress bars for
  discovery import, pool reimport, and scoring.
- `POST /operations/{key}/cancel` records a run-specific cancellation request
  for those three jobs. The active job acknowledges it at a safe checkpoint,
  rolls back uncommitted work, and finishes with `canceled` operation status.
- Status polling reconciles stored `running` or `Stopping` state with the durable
  job lock. A status without an active worker becomes `interrupted` or
  `canceled` instead of remaining stuck.
- Pool maintenance prunes changed data only after scoring reports success. A
  failed or lock-skipped scoring run cannot silently feed stale scores into prune.
- The pool fill importer works through all due wallets in configured batches so older pool wallets are not left unpolled.
- Snapshot messages are stored safely through the same dedupe key as historical imports.
- Non-snapshot realtime fills are committed to Postgres, queued for ordered copy
  execution, and then published to the best-effort Redis event feed.
- Non-snapshot realtime fills for selected scored wallets feed paper copy and
  live copy when live execution is enabled.
- A source wallet that falls out of the top 10 stays monitored while any paper
  account or live source-attributed account still has an open position from that
  source. When those positions are closed, the slot is released to the next
  highest eligible wallet.
- Sources with open paper positions are immune to pruning until every paper
  position for that source is closed.

### Phase 6

Paper copy simulation remains the default execution layer. Live execution now
adds durable entry safety, guarded account lifecycle transitions, auditable risk
trips, and fail-closed defaults.

API:

- `GET /paper-trading`
- `POST /paper-trading/accounts`
- `POST /paper-trading/accounts/{account_key}/start`
- `POST /paper-trading/accounts/{account_key}/stop`
- `POST /paper-trading/accounts/{account_key}/close-all-and-stop`
- `POST /paper-trading/accounts/{account_key}/reset`
- `POST /paper-trading/positions/{position_id}/close`
- `POST /paper-trading/sources/{source_wallet}/close`

Dashboard:

- `http://127.0.0.1:3000/trading`
- `http://127.0.0.1:3000/accounts`

Config:

- `backend/config/trading.json`
- `backend/config/paper_trading.json`
- `backend/config/live_trading.json`

Live activation and account lifecycle:

- `LIVE_TRADING_ENABLED=true` in `.env` is the only global live execution
  switch. Automatic live copy follows the same value.
- Starting an account performs a complete exchange reconciliation, requires a
  fresh snapshot, validates the configured wallet identity, and only then
  transitions the account to `enabled`.
- Stop transitions the account to `exit_only` and cancels unsent entries.
  Reduce-only position management remains available when configured through
  `risk.reduce_only_when_stopped`.
- Disable requires complete flat reconciliation and no non-terminal orders or
  unfinished close-all operation. Delete archives a disabled, freshly
  reconciled, flat account while retaining orders, fills, positions, close-all
  records, reconciliation runs, risk events, and audit history.
- Lifecycle changes record `lifecycle_version`, `status_changed_at`, and
  `status_reason`. Active live wallet routes are unique by network, wallet, and
  optional vault.
- Every new live entry must pass a fresh reconciliation check, intent TTL, the
  rolling 24 hour, rolling 7 day, drawdown, and per-source loss limits, the 50
  orders-per-minute limit, and price safety checks. A breached stateful
  account limit or stale reconciliation trips the account to
  `exit_only`, cancels unsent entries, and persists the event for audit. Expired
  intents and invalid exchange leverage or slippage values are rejected
  before submission without opening exposure.
- The renewable `live_execution:{account_key}` fence is shared by order
  submission, reconciliation, and margin-setting synchronization. A transient
  busy result does not imply that another visible fill exists. A fully validated
  entry that cannot submit because the fence is busy is persisted as
  `skip:live_execution_busy` and retries with its original logical order ID,
  size, notional, leverage, margin mode, limit price, and `created_at`.
  This retry uses the persisted leverage without requiring a fresh source
  leverage read. It rechecks current price drift and the normal account,
  lifecycle, reconciliation, risk, and capacity gates. The original 30-second TTL is
  never renewed, and expiry becomes `live_entry_intent_expired`. The operator
  message distinguishes expiry before any submission from expiry after an
  earlier exchange attempt or rejection. Generic leverage-missing skips are not
  reusable persisted intents.
- Account loss limits use the time-weighted performance index from each
  reconciliation, so deposits and withdrawals never count as losses: 10% over a
  rolling 24 hours, 20% over a rolling 7 days, and 25% drawdown from the peak. A
  breach leaves the account exit-only until it is started again. A single source
  stops opening new positions once its 7 day realized loss plus current
  unrealized loss reaches 5% of account equity.
- Non-reduce-only orders copy both source leverage and source margin mode from
  current Hyperliquid `clearinghouseState`. Hyperliquid still requires positive
  whole-number leverage and enforces the market's supported leverage. The
  adapter applies `updateLeverage` with `isCross=true` for cross and
  `isCross=false` for isolated before order submission, and requires an `ok`
  response. Live entry is skipped when either source setting is unavailable.
  Reduce-only orders never change margin settings.
- Live copy recovery rechecks every open source-attributed position and updates
  the target leverage and margin mode when the source changes either setting
  without producing a fill. The default configured recovery interval is 15
  seconds.
- A live account and coin can belong to only one source while copied exposure
  is open. Another source on the same coin is skipped until the market is free,
  because Hyperliquid exposes one physical position and margin setting per
  account and coin. Different coins can independently use cross or isolated.

Live copy lifecycle and recovery:

- `watched_wallets.copy_eligibility_started_at` is the global source-selection
  epoch. `live_copy_source_states` stores one durable lifecycle state per live
  account and source wallet, with its own activation time and baseline. Normal
  entries require both an immutable first observation at or after
  `activated_at` and an authoritative source timestamp at or after the
  activation time. Baseline fill IDs only scope recovery candidates; they never
  grant entry permission. Same-timestamp arrivals can be candidates, but are
  not automatically eligible. A flat source lane becomes inactive when that
  account is no longer entry eligible. Start captures a fresh baseline before
  enabling entries, including lanes retained for exits, so fills accumulated
  while entries were off cannot replay.
- `live_copy_source_states.entry_eligible` is the authoritative per-account
  entry-routing flag. It is true only for a currently selected source lane.
  A retained lane with owned exposure or unresolved work remains active with
  `entry_eligible=false`, so it can manage the owned lifecycle without opening
  a new market. Reselection sets the flag to true only after a fresh baseline.
- Pending and retryable `reduce`, `close`, and `flip_close` lifecycle rows retain
  the source lane, realtime slot, watched-wallet record, account route, and
  recovery priority even when a source-attributed position or logical order row
  is temporarily missing.
- `live_copy_fill_states` stores one durable state per account, source fill, and
  planned fill part. It records the processing origin (`realtime`,
  `snapshot_recovery`, `startup_recovery`, or `periodic_recovery`), outcome,
  retry attempt count, next due time, expected part count, plan version, and the
  optional linked `TradingOrder`. Every part is committed before sequence zero
  may dispatch, so a worker crash cannot lose the second half of a flip. The
  final entry gate takes the account lifecycle lock before source-state and
  fill-state locks, then commits before exchange submission.
- Raw `WalletFill` rows remain the complete source audit record. A
  `TradingOrder` is created only for a real live order or a terminal order-level
  decision. Baseline and unowned preexisting source lifecycle parts are recorded
  as `baseline_ignored` in the live-copy state ledger and never manufactured as
  failed execution rows.
- An unowned preexisting add, reduce, close, or flip-close is ignored as part of
  the source lifecycle baseline. A post-baseline flip-open is a fresh lifecycle
  and can be copied only when the normal live guards pass. Crossing a fresh
  retained baseline for an entry is limited to a narrowly proven same-side
  continuation of an already owned position. The compact source marker is
  updated as the unowned lifecycle changes, without replaying its historical
  orders.
- Temporary reconciliation, source-state, source-equity, leverage, margin-mode,
  or execution-price failures use bounded backoff in `live_copy_fill_states`.
  When the event came through the realtime inbox, that inbox item remains
  pending for retry. No fake `TradingOrder` is emitted for a prerequisite that
  was not yet decided. Pipeline decisions without a `tradingOrderId` remain
  operationally visible in lifecycle state, but are not labeled as fills or
  orders.
- Each account, source, and coin is an ordered execution lane using canonical
  numeric source-fill ordering, with close and flip-close parts before opens.
  An unfinished earlier fill blocks later fills in that lane until it completes
  or becomes a terminal decision. Other coins continue independently.
- If reconciliation retained matching aggregate exchange exposure but lost the
  source-attributed position row, a continuation fill can restore attribution
  only when the current executed fill lifecycle reconstructs the same side and
  aggregate size, no competing source owns the market, and no unexplained
  manual exposure exists. Only the mathematically proven source size is
  restored. Ambiguous ownership retries without placing an order.
- Reconciliation repairs a previously exchange-attributed fill when its stored
  exchange order id or dispatch CLOID now matches exactly one durable logical
  order. The repaired ledger restores the missing source position before normal
  reduce-only exit recovery closes it. Unmatched manual fills and unproven
  exchange exposure remain untouched.
- A source flip closes the copied old side first. The new-side part waits for
  reconciliation to remove the old side before it can submit an entry.
- Entry fills that exceed the configured entry TTL receive one terminal stale
  decision. This is distinct from a transient retry and remains auditable with
  the original source timestamp and decision context. The decision API also
  exposes its processing origin, source timestamp, observation timestamps, and
  update time. The dashboard renders ingest lag, source-to-decision age, and
  processing lag so operators can distinguish delayed ingest from slow processing. A stale
  decision is a no-order terminal state and does not create a `TradingOrder`.
- Recovery removes completed fill dispositions before applying its per-source
  limit. It retains work for nonzero owned positions and unresolved orders,
  including filled orders whose exchange fills are not fully materialized. This
  overlap keeps older exits recoverable without allowing a fixed historical
  prefix to starve new fills. Recovery only revisits due pending or retryable
  state and unfinished terminal parts. Later non-stale fills behind an
  unfinished same-market predecessor are excluded before the recovery limit,
  while stale entries may bypass that query barrier only to become terminal
  decisions without submitting an order.
- Legacy attribution and lifecycle keys bootstrap only from strict current
  executed-fill proof. Exchange and manual-test reserved sources are excluded;
  historical existence alone cannot create attribution or an active lane.
- Existing `TradingOrder` history is never deleted or hidden by lifecycle
  recovery. New baseline and transient prerequisite states stay in the separate
  lifecycle ledger because they are not exchange execution attempts. Recent
  Execution Activity therefore remains sourced from actual order decisions,
  while separate pipeline decisions stay visible without being called fills or
  orders when no `tradingOrderId` exists.
- `live_copy_source_states` and its fill-state children are audit state protected
  by `RESTRICT` foreign keys. They are not owned by wallet cleanup and must not
  be deleted as wallet research data.

Paper accounts:

- Paper accounts are stored in Postgres and created from the dashboard or API.
- `backend/config/trading.json` owns shared copy allocation, exposure caps,
  min-order rounding, price drift, and mid-price cache policy.
- `backend/config/paper_trading.json` owns paper simulation settings only, not
  account creation.

Sizing policy:

- The top 5 scored wallets (`trading_copy_top_wallet_count`) are eligible for
  copy allocation.
- Open paper-position sources have realtime priority in paper-only mode. When
  live trading is enabled, open live exposure and the current top 10 own the
  realtime slots while paper-only exposure is maintained by fill import and
  recovery.
- Retained sources outside the current top 10 can add to existing matching paper
  positions and can reduce or close them, but cannot open completely new paper
  positions.
- Each source receives an equal share of the allocation budget, 20% each for
  five sources.
- Entries follow a target position: allocation divided by source perp equity,
  times the source position after the fill. Orders are placed at the source
  fill, so the copied entry price stays close to the source, and each order only
  buys the gap to the target.
- A new position always opens with at least the 10 USD minimum at the source's
  first fill price. Later adds round to the nearest minimum step, and an add
  never buys more than its own fill plus one minimum order. The copied position
  stays within one minimum order of the target, instead of growing by 10 USD for
  every small source fill.
- Notional exposure is capped at 3x the source allocation per source and 3x
  account equity in total. Exits close the same share of the copied position as
  the source closes of its own.
- Paper fill rows store that source perp equity snapshot as
  `paper_copy_fills.source_perp_equity_usd`. The API also exposes the read alias
  `sourceAccountValueUsd` for the same value.
- Stored paper position margin represents simulated entry margin. Adds increase
  margin by the copied fill margin, and partial closes reduce margin
  proportionally. Live current notional is calculated separately from mark price.
- Source perp equity is fetched from Hyperliquid `clearinghouseState` per perp
  dex. Spot balances are not used for paper copy sizing. For isolated HIP-3
  positions, Hyperliquid `accountValue` can be isolated position equity and can
  move together with margin used.
- Source perp equity is required for opens and adds. It is not required for
  reduce, close, or flip-close parts against existing paper positions, because
  Hyperliquid can report zero source equity after the source has already exited.
- Paper copy reads the source wallet's current per-coin leverage from
  Hyperliquid `clearinghouseState` and uses it for margin accounting. If leverage
  is unavailable for a coin, paper falls back to 1x.
- A configurable fee rate is applied to paper fills. The default is 0.045%,
  matching Hyperliquid's base perp taker fee because paper fills model immediate
  taker-style execution.
- Rounding to the 10 USD minimum never exceeds an exposure cap. The minimum
  matches Hyperliquid's live perp minimum order value.
- New entry fills first observed more than
  `trading_copy_max_entry_age_seconds` after the source timestamp are skipped
  before opening or adding exposure. The default is 20 seconds. Admission is
  fixed from the durable
  `WalletFill.received_at` timestamp, so the worker's own queue, preflight, or
  retry time cannot later reclassify a promptly received fill as stale. This
  still prevents late snapshot or recovery fills from creating exposure. Close
  and reduce processing runs regardless of entry admission so exits can catch
  up safely. Live copy stores a stale-entry decision as a terminal per-fill
  disposition, linked to a `TradingOrder` only when it is an actual order-level
  decision.
- Paper execution starts the configured simulated latency immediately while
  source account state is fetched in parallel.
  It then reads live mids and applies adverse slippage to the execution price.
- The trading worker keeps a WebSocket `allMids` cache for copy execution when
  `trading_copy_market_price_cache_enabled` is enabled. Fresh cached prices are
  used before HTTP, so realtime fills do not wait on a new `allMids` request per
  batch.
- Realtime execution uses every valid non-snapshot WebSocket fill, even when a
  concurrent poll inserted the same wallet fill first. Database insertion
  counts remain deduplicated, while the source-fill order key keeps live and
  paper execution idempotent.
- Live execution has one durable `live_copy_work` row per source fill. Realtime
  ingestion creates the work row in the same transaction as the source fill.
  Startup, snapshot, and periodic recovery enqueue that same unique work item
  instead of executing through a competing recovery path. A worker claim is
  committed before Hyperliquid reads begin, and retry state remains durable
  across worker restarts.
- The ordering pre-pass only claims entry parts that are already stale and must
  become terminal before an earlier unresolved fill. Fresh entries are claimed
  exactly once by the normal execution pass, so they cannot lease themselves as
  `processing` and then wait for their own retry timeout.
- The 30-second live entry-intent TTL starts when the local execution intent is
  constructed, not at the source fill timestamp. An existing retryable order
  keeps its original construction time, so retries cannot renew that TTL.
- Before an order exists, entry preparation has the same bounded window from
  the part's first durable processing claim. If attribution or another
  prerequisite is still unresolved when that window expires, the part becomes
  the terminal no-order decision `live_entry_preparation_expired`. Exit parts
  remain retryable because they may still be needed to reduce owned exposure.
- A market already reserved by another source terminalizes a new entry as
  `live_market_reserved_by_other_source` before attribution recovery. Strict
  attribution proof is never weakened to force an order through.
- An exit from a source that does not own the market is recorded once as
  `live_exit_market_owned_by_other_source` without creating an order or retrying.
  Genuinely incomplete or conflicting lifecycle proof remains retryable as
  `live_source_attribution_ambiguous`.
- The time-sensitive copy path uses the most recent authoritative account
  reconciliation snapshot and does not run a full reconciliation before a new
  entry. Dedicated reconciliation remains responsible for refreshing exchange
  truth, and the existing snapshot-age gate still blocks entries when that
  truth is too old or incomplete.
- Live-copy decisions record the original observation, execution claim,
  processing start, and final decision as explicit wall-clock timestamps. The
  dashboard reports ingest, queue, preparation, work, and total decision
  latency from those timestamps rather than from a transaction-scoped database
  timestamp.
- If the cache is stale or missing a coin, paper copy falls back to HTTP
  `allMids`, then dex-specific `allMids`, then `metaAndAssetCtxs`.
- Paper fills and live entries are skipped when adverse live mid price drift
  from the source fill price is above `trading_copy_max_price_drift_bps`, which
  defaults to 100 bps. Favorable drift in the execution direction counts as
  0 bps. Live reduce-only exits are never blocked by the entry drift guard.
- Recent paper fill rows show source price, live mid, adverse drift bps, the
  per-fill drift limit, and min-order adjustment markers when execution details
  are available.
- Open paper position rows show entry execution delay in milliseconds, measured
  from the source fill timestamp to when the paper position was created. Open
  live position rows show the same source-to-open delay when a matching live
  fill and source wallet fill are available. Realtime live-copy execution runs
  before paper-copy simulation so live orders do not wait for paper latency or
  paper-only bookkeeping.
- Same-timestamp source fills are processed with close and flip-close fills first
  by descending source `startPosition`, so split source exits reduce paper
  positions in a stable order.
- Skip reasons distinguish a reached target position, a gap below half the
  minimum order, the source and total exposure caps, missing matching positions,
  and price safety guards.
- The Trading page polls the paper summary API and generic trading account API,
  but the cockpit has an explicit Paper or Live mode toggle. The active mode
  owns top metrics, accounts, copy sources, wallet PnL history, open positions,
  closed activity, and recent execution activity. Paper mode shows only paper
  accounts, positions, closed trades, and paper fills. Live mode shows only live
  accounts, live positions, live source activity, reconstructed closed live
  trades, live exchange fills, rejected live orders, and live pre-submit skips
  with skip reasons. Recent Execution Activity uses the same result-oriented
  row semantics in both modes, so filled, skipped, rejected, and failed attempts
  are visible without mixing paper and live rows. Individual live reduce and
  close fills stay in Recent Execution Activity.
- Live Copy Decisions remain a separate diagnostic list. Correlated orders show
  logical status plus the latest exchange attempt CLOID, reject message, submit
  attempts, and status lookups. Stale no-order rows
  show their realtime or recovery origin, source time, first observed time,
  ingest lag, total source-to-decision age, and processing lag when available. They never
  appear in Recent Execution Activity because no `TradingOrder` was created.
- Closed live trade history includes copied source trades and manual exchange
  position closes. If only an exchange close fill is available locally, the
  backend shows a close-only row and estimates the entry price from Hyperliquid
  realized PnL. Unmatched exchange closes inherit the source wallet only when
  the current source position or the complete source-attributed fill inventory
  proves one owner with enough remaining size. Historical unattributed closes
  are repaired during normal account reconciliation. Ambiguous closes remain
  explicitly unattributed instead of guessing a wallet.
- Live fills and reconstructed closed live trades expose a liquidation flag
  only when the raw Hyperliquid fill contains its `liquidation` marker. The
  Trading page shows a compact red `liquidated` badge and a forced-liquidation
  result while retaining the attributed wallet link when ownership is proven.
- Copy source selection is shared across paper and live execution, but live mode
  reserves realtime capacity only for open live exposure and current eligible
  candidates. Paper-only retained sources are excluded from Live Copy Sources
  and remain managed by historical fill import and paper recovery. Each mode
  renders its own exposure, PnL, activity, and execution status. Live-only
  historical sources from the complete source-attributed live fill ledger remain
  visible through Wallet PnL history. Recent orders remain visible there and in
  Recent Execution Activity.
- The Accounts page stores the last selected account in the browser and
  defaults to that account on the next visit, otherwise the first synced account
  is selected. Its compact trading workspace shows paper and live account KPIs,
  cumulative or per-trade performance, profit factor, drawdown, expectancy,
  payoff, win and loss streaks, allocation, leverage, long and short exposure,
  market concentration, source performance, positions, closed trades, activity,
  balances, reconciliation, and routing details. The interactive performance
  chart supports 25, 50, 100, or all loaded trades and pointer or keyboard
  inspection. Trading open-position rows show local opening day and time in the
  existing Execution detail line without adding row height. Live-account
  diagnostics include a compact transaction ledger
  with every automatically reconciled external deposit, withdrawal, and
  account-to-account transfer, including signed amounts, fees, timestamps, and
  totals. The panel has no separate reconciliation control.
  The live Reconciled card includes a manual refresh icon that posts to
  `POST /trading/accounts/{account_key}/reconcile` and refreshes the selected
  account snapshot. Operators can pass `lookback_minutes` to backfill older
  live fills when a previous reconciliation window missed exchange history.
- The Accounts page can create dashboard-managed paper accounts with a selected
  USD starting balance and live accounts with a wallet name, optional wallet
  address, and optional vault address. Empty wallet address fields use and save
  `HYPERLIQUID_WALLET_ADDRESS`. Live account keys are generated internally from
  the wallet route, so the display name can change without creating a duplicate
  route. New accounts start with trading disabled, and creation immediately
  reconciles the exchange wallet snapshot so equity, balance, and open live
  positions are visible before trading is started. Repeating live account
  creation for an existing wallet route returns the existing local account
  instead of creating a duplicate.
- The Accounts page skips scheduled auto-refresh while the create account
  dialog is open, stores the in-progress draft in browser session storage, and
  keeps the dialog open until the user cancels, presses Escape, closes it, or
  finishes account creation.
- The Accounts page shows whether `LIVE_TRADING_ENABLED` is active and displays
  the effective risk limits.
- The Accounts page can start, stop, verify flat and disable, or close all live
  positions. Starting requires `LIVE_TRADING_ENABLED=true` and performs a fresh
  complete reconciliation. Stopping changes the account to `exit_only`.
  Disable succeeds only after a complete flat reconciliation. Close all uses the
  resumable durable dispatcher and disables only after the exchange is confirmed
  flat.
- Paper delete removes local account positions, fills, allocations, and history.
  Live delete is an archive operation. It requires a disabled account, fresh
  complete reconciliation, no open positions, and no pending work, then preserves
  all financial and audit history.
- The dashboard shows paper accounts, monitored sources, currently trading
  sources, open positions, wallet PnL history, closed trade history, and recent
  fills as compact lists without horizontal scrolling.
- Source, position, wallet-history, closed-trade, and fill rows show the wallet
  label when available and fall back to the short address.
- Source rows split source PnL into realized and unrealized values, with total
  PnL shown as supporting context.
- Wallet PnL history rows use `monitored` only while the source has a confirmed
  realtime subscription and `history` otherwise.
- Wallet PnL history, closed trade history, and recent execution activity show
  10 rows per page with pagination controls.
- Closed trade history rows show compact close time and duration when the
  original paper position open time is available.
- Account rows include a reset action that restores that account's starting
  balance, cash balance, equity, realized PnL, and fee counters while leaving
  open positions, copied fills, and closed trade history intact.
- Source rows show a primary monitor status and a source substatus. Primary
  status is `monitored` only after Hyperliquid acknowledges that wallet's
  `userFills` subscription. An assigned but unconfirmed source is `connecting`,
  an assigned source without a current worker connection is `offline`, and a
  source without an assigned slot is `waiting`. `hasRealtimeSlot` represents
  allocator intent while `isRealtimeMonitored` represents confirmed runtime
  truth. Substatus is `trading`, `retained`, `entries paused`, `waiting for
  trades`, or `waiting for slot`. With live trading enabled, sources outside the
  current top 10 retain slot intent only while they have open live exposure.
  Paper-only retained sources do not consume a live realtime slot or appear in
  Live Copy Sources.
- Live Copy Sources always includes the worker's current desired and confirmed
  realtime wallets, independently of live-account entry readiness. Allocation
  and open-position sources supplement that authoritative runtime set.
- A source with open exposure and a current realtime slot is `trading`, even
  when new entries are paused. `Retained` is reserved for open exposure that no
  longer owns a current slot. A slotted source without exposure is `entries
  paused` when no account accepts new entries and `waiting for trades` when it
  is entry-ready.
- The Sources summary and Copy Sources header count `trading`, `monitored`,
  `connecting`, `offline`, and `waiting for slot` from the same current source
  rows that render the badges. Exchange aggregate display positions and
  historical monitoring duration are not used for those counters.
- Source rows display `pool #` from the wallet score pool rank, not the realtime
  monitor slot or retained-source order. Retained rows are labeled `reduce only`
  and also show the blocking
  reason, such as outside copy top 10, drawdown blocked, paper account disabled,
  cooldown, or missing score.
- Copy Sources is sorted by allocation-used percentage descending. Used USD,
  realized PnL, source status, pool rank, and wallet address provide deterministic
  tie-breakers. Wallet PnL History is sorted by realized PnL descending, followed
  by total PnL, pool rank, and wallet address.
- Open Positions is sorted by durable opening time ascending with deterministic
  position identity tie-breakers, so price updates cannot move existing rows.
- Trading uses compact responsive cards and list rows. Open Positions shows the
  owning source as a clickable name and keeps the full wallet address in the
  link tooltip instead of printing it in every row.
- Closed trade history comes from paper `close` and `flip_close` executions.
  Raw fills and skip rows remain available in the API for diagnostics, but they
  are not shown as trade history. Closed trade rows show a liquidation tag when
  the source close fill was marked as a liquidation by Hyperliquid.
- Open position rows include a manual close action. Manual closes use the same
  live mark, adverse slippage, and fee model as automated paper closes, then
  record a normal `close` row in `paper_copy_fills`.
- Successful manual live closes immediately reconcile the live account so the
  exchange fill and closed trade row can appear without waiting for the next
  worker loop.
- Copy source rows with open exposure include a close-all action. It closes all
  open paper positions for that source wallet across paper accounts using the
  same manual close execution model.
- Allocation source rows show current pocket usage from open paper margin.
- Paper account state, copied positions, copied fills, and allocations are stored
  in Postgres. Worker restarts recover missed fills for open-exposure sources
  and currently monitored allocation sources, and rely on copied fill IDs to
  avoid duplicate simulation.
- Realtime fills, recovery reconciliation, and manual closes are serialized per
  source wallet with a Postgres advisory transaction lock.
- Live order dispatch, account reconciliation, and margin-setting
  synchronization share the renewable `live_execution:{account_key}` Postgres
  fence. Reconciliation and margin sync revalidate after acquiring it. Periodic
  margin sync first compares the local exchange and source-attributed rows; when
  both already match, it updates local metadata without taking the fence or
  calling the exchange. Actual exchange changes still acquire and revalidate
  under the fence. The order and outbox row are committed before an exchange
  request, and no account or order row lock is held while Hyperliquid is called.
- New entry finalization reruns intent freshness and risk checks under the
  per-account execution lock immediately before dispatch.
- A lost exchange response is stored as `uncertain`, not `failed`. The trading
  worker queries Hyperliquid by that attempt's deterministic CLOID before any retry
  decision, so a possibly accepted order is not submitted blindly a second time.
- Live close-all first moves the account to `exit_only`, persists an operation
  and one item per exchange position, then submits each reduce-only close through
  the same durable dispatcher. Worker reconciliation resumes unfinished
  operations after restart and disables the account only after the exchange is
  confirmed flat.
- Live reconciliation treats Hyperliquid as authoritative only for components
  that returned a complete snapshot. Default perps and every HIP-3 dex are
  separate scopes. A failed scope preserves its exchange and source positions,
  while complete empty scopes remove stale local positions.
- Fill pagination, order status, perp catalog, each perp dex, spot state, and
  account abstraction report independent completeness. Partial attempts retain
  the last known capital for failed components, do not advance the last complete
  reconciliation timestamp, and block new live entries until a complete attempt
  succeeds. Reduce-only exits remain available.
- Every live reconciliation attempt is stored in
  `trading_reconciliation_runs`. The Accounts dashboard distinguishes complete,
  partial, failed, and never-reconciled accounts and marks stale capital scopes.
- Paper account rows are locked before copied fills are written, so different
  source wallets cannot concurrently update the same paper account balance.
- Recovery can retry exit skip rows caused by unavailable source state or
  unavailable execution price, so a copied close is not permanently blocked by a
  transient data issue.
- Recovery also compares open paper positions against source live perp state. If
  the source no longer has the same coin and side, paper closes the position at
  the current simulated market price with normal fee and slippage.
- In split-worker deployments, the trading worker runs paper-copy recovery every
  `paper_copy_recovery_interval_seconds` so maintenance imports cannot block
  trading state reconciliation.
- Trading-worker startup recovery runs in the background and prioritizes live
  copy before paper copy, so realtime subscriptions can start without waiting
  for historical recovery to finish.

Notes:

- Live trading can place Hyperliquid orders only when
  `LIVE_TRADING_ENABLED=true`, credentials are configured, and the live account
  is enabled. Paper execution remains the default simulation layer.
- Live copy reserves one source per live account and market while exposure or a
  nonterminal entry order exists. Another source opening the same market is
  skipped until the market is free, even if it is the same side, because
  Hyperliquid nets the exchange position and leverage at account level.
  Matching exits and adds from the already reserved source are still allowed.
- Full old history is not imported into fresh paper accounts. Recovery only
  replays fills for current allocation sources or sources with open paper
  positions.
- Existing paper account balances are not reset when `starting_balance_usd` is
  edited. Use the dashboard account reset action to apply configured starting
  capital to an existing paper account.
