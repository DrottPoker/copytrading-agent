# Development

How to run the system locally, where configuration lives, and how to run the
same checks as CI. For production see [deployment.md](deployment.md).

## Local Development

Runtime versions: Python 3.14 for the backend and Node.js 24 LTS (24.15 or
newer) for the dashboard. `.python-version` pins the backend Python for version
managers and CI, and the backend Docker image uses the same version.
`frontend/.nvmrc` pins the Node major for version managers, and the frontend
Docker image and CI use the same major.

Tweakable non-secret settings live in config files:

- `backend/config/app.json`
- `backend/config/backup.env`
- `backend/config/discovery.json`
- `backend/config/database.json`
- `backend/config/live_trading.json`
- `backend/config/paper_trading.json`
- `backend/config/pool_fill_import.json`
- `backend/config/prune.json`
- `backend/config/scoring.json`
- `backend/config/trading.json`
- `frontend/config/app.json`

`backend/config/scoring.json` uses organized sections for schedule, window,
component weights, profitability, consistency, risk, copyability, recency,
penalties, and window scores.

`backend/config/app.json` owns non-secret runtime defaults such as worker mode,
worker supervision, realtime execution inbox timing, Ops monitoring, backup
status monitoring, wallet pool page limit, network, and shared infrastructure
request settings. `hyperliquid_info_shared_weight_per_minute` (1100) is the
Hyperliquid info request weight that all processes sharing this Redis may use
together, below Hyperliquid's 1200 per minute IP limit, with
`hyperliquid_info_shared_burst_weight` (275) and
`hyperliquid_info_execution_reserve_weight` (120) shaping bursts and the share
kept for copy execution. When changing request weights, verify that a full
exit page fits the reserve and a full maintenance page fits alongside it.
`tests/integration/test_shared_info_budget.py` exercises both workers against
one Redis bucket, including refunds and abandoned waits.
`hyperliquid_info_weight_per_minute` (550) is each
process's own budget when Redis is unavailable or
`hyperliquid_info_shared_budget_enabled` is false. Lower the budgets when more
deployments share the same public IP.

`backend/config/backup.env` owns the automated Postgres backup interval and
retention. The Compose backup service and the backup before each deployment
both read it. See [Backups](deployment.md#backups).

`backend/config/prune.json` uses organized sections for prune rules, scheduled
worker behavior, and worker execution defaults.

`frontend/config/app.json` owns non-secret dashboard defaults such as dashboard
auth enablement, browser proxy URL, server backend URL, polling intervals, and
server-side backend fetch timeout.

`backend/config/discovery.json` uses organized sections for discovery sources,
discovery import, prefiltering, candidate backfill, quality checks, and
promotion.

`backend/config/pool_fill_import.json` owns scheduled pool reimport settings and
the shared fill-import storage and market-filter settings.

`backend/config/database.json` owns manual database maintenance defaults such as
fill retention days, batch size, max rows, and protected top scored wallets.

`backend/config/live_trading.json` owns account capital mode, execution limits,
reconciliation, and risk guardrails. `account.capital_mode` defaults to
`unified`, where Hyperliquid `spotClearinghouseState` is the balance source of
truth for live trading capital. Set it to `standard_per_dex` only when the live
wallet is intentionally using separate default and HIP-3 perp balances.

`backend/config/trading.json` owns shared copy policy used by both paper and live
copy: source count, equal-weight allocation budget, source and total exposure
caps, copy minimum notional and rounding, max entry age, price drift guard, the
live mid-price cache settings, and the source account state cache.
`copy.source_state_cache_max_age_seconds` (15) bounds how old a reused source
state, account mode or market metadata read may be, and
`copy.source_state_refresh_seconds` (5) sets the warm-up interval, which must
be shorter than the cache age. A cache age of 0 always fetches all of them.

`backend/config/paper_trading.json` owns paper-only simulation settings:
paper copy enablement, simulated fee rate, simulated slippage, simulated latency,
paper recovery cadence, order book fills, funding, liquidation, paper loss
limits, and the paper risk loop cadence.

Worker, inbox, Ops, and backup status settings are read from
`backend/config/app.json`. Backup interval and retention are read from
`backend/config/backup.env`. Do not duplicate these settings in `.env`.

Use `.env` only for secrets, connection strings, deployment identity, and the
single live trading switch:

```bash
cp .env.example .env
```

Docker Compose uses local Postgres by default. Set `POSTGRES_DB`,
`POSTGRES_USER`, and `POSTGRES_PASSWORD`; the compose files build
`DATABASE_URL` and `DATABASE_URL_DIRECT` for the app containers.

Change the default `DASHBOARD_AUTH_PASSWORD` before exposing the dashboard or
API. Production requires a non-empty username and a password of at least 8
characters other than the literal default `change-me`, although a longer unique
password is recommended. Both the backend and the dashboard enforce this when
`APP_ENV=production`. Backend auth is enabled by default and protects every route
except `/health` and `/ready`. The dashboard also enforces Basic Auth before serving pages or
`/api/backend` proxy routes, and throttles failed logins per client IP. Backend credentials are attached by the Next.js
server, so they are not placed in the client bundle. Browser mutation requests
must be same-origin or match the configured backend CORS origin allowlist.
Behind Caddy, the frontend reconstructs the public request origin from Caddy's
trusted `X-Forwarded-Host` and `X-Forwarded-Proto` headers instead of comparing
the browser origin with the internal `frontend:3000` address. The frontend proxy
performs the same-origin check before forwarding and the backend checks the
forwarded origin again. Non-browser clients without an `Origin` header continue
to use Basic Auth normally. These paired origin checks are the CSRF protection
for authenticated mutation routes.

Run the stack. The one-off `migrate` service applies Alembic migrations
before the backend and workers start, also on a fresh database:

```bash
docker compose up --build
```

Services:

- Dashboard: http://localhost:3000
- Backend: http://localhost:8000
- Health: http://localhost:8000/health
- System health: http://localhost:3000/system
- Postgres: localhost:5432
- Postgres backup worker: `postgres-backup`, writes to `backups/postgres`
- Caddy dashboard proxy: http://localhost:8080
- Caddy API proxy: http://localhost:8001

The local Compose file publishes these ports on `127.0.0.1` only, so the
development passwords are not reachable from other machines on the network.

## Decision studies

Use a dedicated research database with revision `87b429e6a10c` or later.
Enable `decision_history_enabled` in `backend/config/app.json` for its scoring
and allocation workers, or override with `DECISION_HISTORY_ENABLED=true`.
Wait for a complete scoring run and a subsequent allocation refresh. Old
daily rows cannot populate this history. Run from `backend` with a private,
durable directory and one writer per study. Keep the final printed hash
separately to detect truncation. Never commit study files.

```bash
python -m app.cli.decision_study freeze --file cohort.study.jsonl --controls 10 --seed 7 --horizon-days 14 --interval-seconds 300
python -m app.cli.decision_study observe --file cohort.study.jsonl
python -m app.cli.decision_study replay --file cohort.study.jsonl
```

- Freeze creates a new file exclusively. It fixes the latest earlier
  allocation, scores, policy, account epochs, horizon, seed and eligible
  control sample before looking at outcomes. Inspect requested and actual
  control counts. A small pool may have fewer controls.
- Start observation promptly. It reads paper decisions in read-only
  transactions and polls public fills, signed funding and marks for the
  frozen addresses, including wallets later archived. The report lists
  observations of removed, disabled, archived and cooldown wallets without
  excluding them from the cohort. The observer never submits
  orders. Budget for at least two public reads per wallet per sample.
  Resume with the same command after interruption. `--once` writes one
  batch. The last sample covers the exclusive horizon end. Gaps over
  twice the interval, failed source reads and incomplete pages censor
  outcomes. One second of overlap catches short publication delays.
  Late exchange updates or long-running database commits can still be missed.
- Replay verifies the hash chain offline. `--as-of` takes an exclusive Unix
  millisecond receipt cutoff, defaulting to one millisecond after the final
  recorded batch. The report hashes the manifest and visible evidence.
  Paper orders are observed ledger rows, including skips. Their transaction
  timestamps do not measure execution latency. The report does not regenerate
  orders or forecast copy profitability.
- The result tracks newly observed USDC perpetual trades. It computes
  signed cash flows less fees plus funding and remaining signed inventory
  at an observed mark. Marks must precede the horizon, follow the last
  trade and be at most two sampling intervals old. The equity estimate
  starts from the score's recorded current account value. It excludes
  unrelated positions, deposits and withdrawals. Missing capital, stale
  scores (over two intervals between scorings, where scoring follows the
  pool import while that runs), changed policies, entry gaps,
  unsupported fills or missing marks prevent a return. Historical import
  warnings remain visible. Inspect per-wallet issues and cohort coverage.
  Group means require complete coverage. A partial window is provisional.

## Strategy replay

Test a copy rule on the stored history before spending weeks of paper trading
on it. The export only streams rows, so production does no heavy work. The run
needs the file and no database, and takes well under a minute for six million
fills. Export files (`*.replay.csv.gz`) are ignored by Git.

```bash
python -m app.cli.strategy_replay export --output history.replay.csv.gz
python -m app.cli.strategy_replay run --input history.replay.csv.gz --min-hold-hours 1 --close-dropped-days 1
```

[Deployment](deployment.md) shows how to export from the VPS.

- The report puts the live rules, read from the configuration, next to the
  changed rules. `--min-hold-hours` skips entries of sources that typically
  hold for less, as the paper experiment does, and `--replace-quick` gives
  their places to the next in rank. `--close-dropped-days` closes the copies of
  a dropped source, `--rank`, `--sources`, `--retain-rank` and `--min-score`
  change the selection, and `--cost-bps` and `--lag-ms` the execution.
  `--json` writes the full result.
- Every source position from flat to flat is copied `--lag-ms` after the
  source, at the price the coin last traded at among all stored fills, and
  marked at the end of each UTC day. Copies scale by the source's account
  value and share a fixed starting balance.
- Selection for a day uses the score snapshots of the day before and the
  holding times known when the day began. Nothing later is used.
- A dropped source leaves the selection at midnight, up to a day after the
  paper engine drops it. `--close-dropped-days 1` closes its copies 24 hours
  later, 2 closes them after 48. Read both when you judge the 24 hour paper
  rule.
- Read more than the total. The 95% range draws the copied sources again,
  Without the best source shows how much one wallet matters, and the random
  portfolios test a rule apart from the score: each draws the same sources
  under both rules. A rule that helps in most of them does not depend on the
  picks. Trying many settings and keeping the best one finds luck, not a rule:
  check that it holds in both halves.
- Left out are funding, liquidations, minimum orders, one owner per market,
  total and net exposure caps and the depth of the order book. The cap per
  source scales a whole copy by its largest size, where the engine stops
  adding, and an open copy keeps following adds after its source was dropped
  or became too quick, where the engine follows exits only. The replay
  compares rules; it does not forecast an account.
- `replay_history.py` holds the file format, `replay_copies.py` the copies and
  `strategy_replay.py` the selection and the portfolio. The holding time comes
  from `source_holding.py`, which scoring uses as well.

### Ranking test

The replay also judges how the sources are ranked: does a wallet that ranks
high today earn more for its copies afterwards?

```bash
python -m app.cli.strategy_replay ranking --input history.replay.csv.gz
```

On 12 October to 22 December 2026 the score did not. Its rank correlation with
the later result was -0.03, and its top ten beat 40% of random tens. The command
compares it with one candidate, defined in `replay_measures.py`: the mean daily
rank of six measures of steady profit after copy costs over 60 days. They are
the t value of the mean return per copy, the win rate, the median return, the
profit factor, the daily Sharpe ratio with open copies marked, and the largest
drawdown. The candidate changes nothing in scoring or copying.

- Both rankings order the same wallets: those with at least 20 closed copies in
  the window and an account of at least 1,000 USD. The measures use only what
  was known as the day began.
- The later result of a wallet counts the copies opened during the next seven
  days, after costs and marked to the end of the history. The top sources also
  run as a portfolio with the live places, retain rank and exposure cap, next
  to 300 random portfolios of the same wallets.
- Read both tables. The second takes out what the copies would have made held in
  BTC, from trade to trade. BTC fell 47% while the candidate was chosen, and
  wallets that were merely short looked skilled. Other coins often move more than
  BTC, so a part of the market can remain. A day without a BTC price is refused.
- **Only days from 23 December 2026 test the candidate**, because it was chosen
  on the days before. That is the default start. An earlier `--from` describes
  the past, and the report then says that it is no test.
- The conditions were fixed before the first new day and are constants in
  `replay_ranking.py`: at least 50 days with a later result for 12 wallets or
  more, a weekly t value of 2 without BTC's move, better than 90% of the random
  portfolios both ways, and a profit after costs as copied. The last six days of
  a history have no result yet, so this takes 56 days or more. Until then the
  report says too early.
- Judge once, on the first export with enough days. Reading it every week until
  it passes finds luck. A candidate that holds has earned a paper experiment,
  not a place in the live score. One that does not hold is dropped.
- To change a measure, a limit or the window, move `CANDIDATE_CHOSEN_THROUGH` to
  the last day you looked at. The new candidate needs new days.
- Do not use Delete old history on the System page before the export. It removes
  fills older than 90 days, and the first test days need the 60 days before them.

## Dashboard layout

Use the theme and text size controls at the bottom of the navigation menu.
Below 64rem the menu opens as a modal. Escape, the close button, a route
selection or switching to the desktop layout dismisses it.

The dashboard shares colors, type sizes and table styles in
`frontend/src/app/globals.css`. Use the shared UI primitives for panels,
actions and figures. Blue marks navigation and primary actions. Keep signs,
labels and status text visible alongside outcome colors.

Below 48rem the Overview and Forskning account tables switch to a grid
per account. Each numeric cell needs a short `data-label` for this layout.
Keep the table headers for assistive technology. Check both themes and
the largest text size on a narrow viewport when changing these tables.

## Viewing research in the dashboard

For server-managed enrollment, progress and automatic review, follow
[Controlled trials](controlled-trials.md). The file viewer below remains
available independently of the opt-in scheduler.

Use Forskning (`/research`) for paper accounts and experiments. Trading
(`/trading`) controls live accounts. The Study reports tab opens the JSON
output of the commands below. For A, D and E use the report's `--output`
file. For B and C save stdout from the report command as UTF-8 JSON.
The viewer accepts one report up to 32 MB. It displays the published
comparisons locally without uploading, storing or verifying the underlying
observations. Use the CLI to check the original evidence. Opening a report
never starts a study, modifies accounts or authorizes trading.

## Ranking study

Study A isolates selection on a delayed public stream. Use the dedicated
research database and decision history setup above. Require a recent
selection with at least 20 eligible wallets. Run from `backend`. Keep the
files private and save the printed hashes separately.

```bash
python -m app.cli.ranking_study freeze --file week-01.study.jsonl --seed 7 --interval-seconds 300
python -m app.cli.ranking_study observe --file week-01.study.jsonl
python -m app.cli.ranking_study report week-01.study.jsonl --output week-01.ranking.json
```

1. Freeze reads one consistent database snapshot. The new file records
   the complete eligible order, score evidence, cost parameters, weekly
   start, seed and 1,000 draws of ten distinct indices from the full
   pool. Draws may overlap each other and the two rank groups. The
   primary comparison is ranks 1-10 against 11-20. Check
   `ineligibleEvidence` before allocating observation capacity. Missing
   evidence never moves another wallet into a frozen group.
2. Start observation promptly on a separate research host with its own
   API budget. Allow at least one public fill read per eligible wallet
   per interval plus market quotes and hourly funding history by market.
   No trading subscriptions, orders or database writes are required.
   Resume with the same command. `--once` records a single batch. Choose
   60-900 seconds at freeze time. Collection exceeding the interval
   invalidates the week. Keep the final end record. Only receipts strictly
   before the seven-day cutoff contribute prices or trades.
3. For each new week freeze a fresh file before observation. Pass all
   non-overlapping files to one offline `report` command with identical
   policy, engine, network, seed, costs and cadence. Omit `--output` to
   print the complete JSON. Output files are created exclusively. Report
   verifies the hash chain and needs neither a database nor an API.
4. Read `topMinusNext` and `topMinusRandom` in fractional units. Positive
   `return` favors the top ten. Positive `drawdownReduction` means a
   smaller peak-to-trough loss for that group. Inspect `excludedShare`,
   per-wallet issues, history warnings and `randomEvaluated`. Missing
   outcomes invalidate affected portfolios. The random mean requires all
   1,000 draws. Each paired mean requires every supplied week. A complete
   observation with no trades stays in cash.

Each ten-wallet portfolio starts flat with equal independent balances.
Use new net positions per batch, scaled by the source's frozen account
value. Ignore existing exposure until flat or reversed. On a signal,
rebalance at the next fresh mark with gross exposure capped at the slot's
positive equity before costs. Charge the frozen paper fee and slippage
on traded value, including an exit reserve at the final available mark.
Apply hourly funding to signed holdings at the last observed oracle before
the boundary when the published rate arrives. A depleted slot stays at
zero. Track drawdown on synchronized portfolio values. A final unfilled
signal is flagged. Missing rates, inconsistent positions, stale marks,
incomplete pages or observation gaps over two intervals prevent complete
results. A one-second overlap cannot detect every late exchange update.

This is a selection diagnostic. It approximates execution and funding
and omits order book depth, minimum order sizes, deadlines, margin and
shared risk limits. Do not treat the estimate as paper or live performance.

## Diversification study

Study D asks whether limiting similar exposures improves the worst
weekly return of the frozen top ten. Use the private research setup and
cost model in the [ranking study](#ranking-study). Collect one complete
ranking week first. Wait for a new selection frame after the final receipt.
The previous week must end within 24 hours before that frame. Keep the
network, policy, engine, costs and cadence unchanged.

Run from `backend`. Supply the earlier file when freezing the new week,
before collecting outcomes. One observer supplies both studies.

```bash
python -m app.cli.ranking_study freeze --file week-02.study.jsonl --diversification-history week-01.study.jsonl --interval-seconds 300
python -m app.cli.ranking_study observe --file week-02.study.jsonl
python -m app.cli.ranking_study report week-02.study.jsonl --diversification --output week-02.ranking.json
```

Save the printed hashes separately. For subsequent weeks use the most
recent completed file as history. Supply the non-overlapping forward
files together to `report`. The report runs offline and needs no history
files beyond the embedded evidence. A plain ranking week can serve as
history but cannot acquire a diversification plan after observation.

### Frozen research assumptions

- At each receipt, mark the previously observed source quantities at
  current prices before changing the quantities. The first receipt in
  each hour of the prior study starts a new interval. Sum price PnL to
  the next boundary and divide by frozen source equity. These are gross
  price returns on observable positions. Pre-existing inventory, deposits,
  source fees and funding are outside this estimate. A missing required
  mark or incomplete source week removes that wallet's historical evidence.
- The 45 pairs use hours starting with known exposure in both wallets.
  At least 48 aligned hours are required to link a pair. Shrink the
  Pearson correlation toward zero by multiplying by `n / (n + 24)`.
  Constant returns leave correlation unknown. Report shared hours by
  exact market and side. One hour can include both aligned and opposing
  positions. Normalize each market's signed notional by gross notional.
  Overlap is the smaller absolute share per common market. Signed overlap
  subtracts opposing shares from aligned shares, averaged across joint hours.
- Link a pair at 0.60 or higher on either shrunk correlation or signed
  overlap. Connected wallets form one group, including indirect links.
  The control assigns 10% to each source. A group can start with at most
  25% in the capped portfolio. Divide its weight equally and leave the
  balance in cash. This starting cap can drift with prices. A third
  portfolio, `cashMatched`, spreads the same invested amount equally.
- Sparse pairs add no links. Review `sparsePairs`, historical issues
  and `activeHours` before interpreting groups. A lack of observations
  cannot establish independence. Stress moves all markets up or down
  10% at 1x gross exposure per funded slot. Use the worst prior hourly
  mix, assigning absent books and wallets with fewer than 48 hours the
  adverse direction. `equalAllAdverse` and `cappedAllAdverse` assume
  every slot loses together. Sparse losses isolate the budget touching
  any sparse pair. All stress losses are hypothetical fractions.

### Reading the report

Weekly accounts start flat. Gross exposure limits, next-observation
pricing, funding, trading costs and exit reserves are identical across
allocations. `cappedMinusEqual.worstWeek` compares the minimum weekly
net returns. A positive difference favors the cap. Negative differences
in maximum weekly drawdown mean less downside. Check the same metrics
in `cappedMinusCashMatched` to separate the effect of holding cash.
The largest contribution is the signed weekly return contribution with
the greatest absolute magnitude. Means use independent weekly starts.

No pair meeting the coverage threshold or a missing selected outcome
suppresses the comparison for that week. An incomplete supplied week
also suppresses aggregate comparisons. All selected wallets retain their
slots. This analysis changes no production weights or trading behavior.

## Selection study

Study E compares the current score, a low-cost screen and a return
estimate that gives less weight to short records. Use the private
[ranking study](#ranking-study) setup. A complete preceding week must
end within 24 hours before the new selection frame. All receipts,
including the closing marker, must precede that frame. Keep the network,
policy, engine, cadence and modeled execution costs fixed.

Run from `backend`. Keep the printed hashes separately. Use the completed
forward file as history for the next freeze.

```bash
python -m app.cli.ranking_study freeze --file week-02.study.jsonl --selection-history week-01.study.jsonl --interval-seconds 300
python -m app.cli.ranking_study observe --file week-02.study.jsonl
python -m app.cli.ranking_study report week-02.study.jsonl --selection --output selection.ranking.json
```

Add `--diversification-history week-01.study.jsonl` at freeze time to
record D and E together. Observe once. Run each report separately offline.
For known wallet groups, add `--family-map families.ranking.json` at freeze
time. Use a private JSON object mapping exact wallet addresses to opaque
labels. The entire mapping is embedded in the header. Keep it unchanged
across weeks. Unmapped exposure appears under the reserved key `unknown`.
This measures missing coverage. It implies no common ownership.

### Frozen selection and evaluation rules

1. Replay each wallet independently for USD 250, 1,000 and 10,000 accounts.
   Divide starting capital equally among ten slots. Apply the same weekly
   reset, next-observation execution, fees, slippage, funding and terminal
   exit reserve as A. Freeze the larger configured copy and live minimum
   notional. Skip smaller increases without rounding up. A subsequent
   signal can reach the floor. Always allow reductions, including the
   closing leg of a flip. This research approximation omits exchange size
   precision, margin, depth and shared risk limits.
2. Keep the actual top ten by eligible rank as the score control. The two
   alternatives require usable current evidence and at least one copied
   entry or increase in a complete prior wallet record at that tier.
   Include depleted slots. Report exclusions and preserve eligible rank
   on ties. The cost screen minimizes weekly execution costs plus any net
   funding debit as a fraction of initial slot capital. Funding credits
   still count toward returns. Lower activity can reduce this cost.
3. Rank the other alternative by descending estimated net return. Let
   `m` be the equal-weight mean prior copied net return of those candidates
   and `r` the wallet's prior return. Use `m + n/(n+3) * (r-m)`, where
   `n` counts distinct 24-hour periods from the prior start with a copied
   increase. Multiple fills in a burst cannot inflate this count.
4. Compare the three locked portfolios during the following seven days.
   Inspect `traded` (absolute turnover), `cost` (fees and slippage) and
   `funding` (signed cash flow), all relative to initial capital. Review
   net PnL, drawdown, inactive slots and skipped increases. Exposure shares
   weight last marked absolute notional by time held, split by wallet,
   family, market, long or short and UTC hour. Flat portfolios have no
   exposure shares. Historical exclusion rates cover the eligible universe.
   Forward exclusions cover the union of frozen picks at each tier.
5. Supply all non-overlapping forward files to one report. Overlapping
   prior evidence must match the preceding supplied week. Fewer than ten
   candidates or a missing selected outcome suppresses that tier's paired
   summary. Never backfill with later ranks. The primary difference is
   estimated-return selection minus cost selection at USD 1,000. The other
   tiers and comparisons are diagnostics. Flag a comparison for rejection
   after two successive nonpositive weekly differences (at most 24 hours
   between weeks). A tie counts as no added value. A false rejection flag
   carries no approval to trade. No rule changes production scoring.

## Rounding study

Study B measures the effect of waiting for a proportional opening to
reach the buffered minimum. Run from `backend` on an isolated research
deployment with paper copying and decision history enabled, live trading
disabled and normal allocation, copy, risk and funding workers running.
Use the same settings for the CLI and the workers. Synchronize configured
paper accounts first. Keep each export private.

```bash
python -m app.cli.rounding_study start --balance-usd 1000 --days 7
python -m app.cli.rounding_study export --study STUDY_UUID --file pair.rounding.json
python -m app.cli.rounding_study report --file pair.rounding.json
```

1. **Start writes to the configured database.** Each invocation creates
   and enables two fresh paper accounts. Save the returned study UUID,
   hash, keys and end time. The control follows standard rules. The
   other account changes only `wait_for_minimum`. Both start flat with
   equal USD balances and a common activation. Seven days is the default.
   The end time limits analysis only. Stop the two accounts through the
   dashboard after the window and manage any remaining positions there.
2. Replace `STUDY_UUID` with the returned ID. Export after the window.
   A repeatable read-only snapshot includes events through the last
   sampled valuation at or before the cutoff. The command creates a new
   file exclusively. Save its printed digest. Report checks the file
   digest offline. Compare `protocolHash` with the saved enrollment hash.
3. Read `waitingMinusControl`. Positive net return favors waiting.
   Negative drawdown, unfilled count or excess indicates a reduction.
   Returns, maximum drawdown and margin shares are fractions. Net return
   uses marked portfolio equity including realized and unrealized changes,
   fees and signed funding. Open inventory stays marked at the cutoff.
   Wire and executed excess sum positive entry order differences from
   the desired USD amount. These totals measure cumulative order excess.
   Partial fills count executions. A later add that first enters
   the position counts as one delayed opening. Latency runs from the
   initial source receipt to the first simulated entry. Unfilled openings
   include opportunities still pending at cutoff. Check `waitedForMinimum`,
   `enteredAfterWaiting` and `unfilledAfterWaiting` to see how often the
   experimental rule applied and what happened to those openings.
4. Inspect the issue lists and per-account diagnostics. The report checks
   source wallet, fill ID, part sequence, ordering, activation, allocation,
   prices, book hashes and source terms. It validates each sizing fingerprint
   separately because policies and balances differ. Missing or divergent
   inputs, manual closes, changed policies, restarts, insufficient sampling,
   unresolved funding or accounting differences suppress the paired result.
   Recovery closes and liquidations affect equity without adding source
   signals. The report cannot detect a signal missed by both accounts or
   guarantee identical processing latency. Validate collection separately.

## Retained risk study

Study C uses the same isolated research environment and paper workers
as the [rounding study](#rounding-study). Enable paper trading, copying
and decision history. Keep live trading disabled. Use one fresh pair per
trial. Run the 24 hour trial first and the 72 hour trial separately.
From `backend`, run the first command once and save the returned UUID,
keys, hash and end time. The example uses seven days. The window must
exceed the selected timeout.

```bash
python -m app.cli.retained_study start --hours 24 --balance-usd 1000 --days 7
python -m app.cli.retained_study export --study STUDY_UUID --file trial24.retained.json
python -m app.cli.retained_study report --file trial24.retained.json
```

**Start creates and enables two new paper accounts in one transaction.**
Both follow the same sources and entry policy. The control keeps following
source exits subject to normal risk controls. The experiment also attempts
a market exit after a continuous period outside the active set. The timer
starts when the risk loop first observes the inactive source. Reselection
cancels it. Missing prices, competing locks and partial fills can delay
completion.

After the window, export by UUID and stop the two paper accounts through
the dashboard. Manage remaining positions there. The cutoff bounds the
analysis only. Report verifies the export offline. Compare `protocolHash`
with the saved enrollment hash. Repeat with `--hours 72`, the new UUID
and a separate file. Compare each treatment with its own control. Market
conditions can differ between trials.

- `timeoutMinusControl.worst24h` is the primary difference in worst
  sampled rolling daily return, capped at zero for paths without a loss.
  Positive values mean less downside with the timeout. Check net return
  and peak-to-trough drawdown alongside it. Values are fractions.
- `retainedPositionHours` sums time across inactive-source positions.
  `retainedNotionalHoursUsd` weights each interval by gross marked USD
  notional. Both use the start of each sample interval. The last sample
  records remaining positions without extending their duration. Short
  changes between samples can be missed. These measures describe gross
  exposure. `overdueSamples` counts position observations at or
  beyond the deadline, including outstanding partial exits.
- `forcedExecutions` counts individual fills and `forcedCompletions`
  counts final closes. `forcedExitCostUsd` sums fees and signed shortfall
  from the observed mid at execution. Price improvement reduces this cost.
  Net equity already includes it. `maxExitDelaySeconds` measures the
  longest delay from a deadline to a recorded fill.
- Inspect `issues` before using the paired result. It is unavailable
  without a recorded timeout fill or overdue sample, sufficient history,
  consistent source activity, complete timing and reconciled accounts.
  Time-limit executions are experimental outcomes and stay outside the
  common source-input comparison. A zero count of exits alone cannot
  establish that waiting or closing was preferable.

## Paper attribution

The account performance endpoint includes `attribution` after the first
recorded point. It reports the latest sample in the current balance epoch.
Realized change plus unrealized change minus fees plus signed funding must
equal the equity change. A nonzero residual deserves investigation. Fills
already include execution shortfall. Subtracting it again double counts it.

- Gross exposure is absolute marked notional. Net is long minus short.
  Concentration uses gross shares by direction, source, market and the
  ticker after any DEX prefix. A shared ticker is a proxy for common
  underlying exposure. Check instrument specifications before combining it.
- Carried exposure has an opening policy different from the current policy.
  Retained exposure belongs to sources already marked as retained.
  Incomplete baseline or terminal pricing suppresses policy returns.
  Worst rolling loss compares to the last continuous observation at or
  before the 24 hour boundary. Underwater time sums observed intervals
  starting below the sampled peak. Gaps over twice the interval break
  continuity. An unmarked portfolio never supplies a zero observation.
- Turnover sums executed notional in USD. Positive shortfall is adverse
  signed price movement times actual size. The arrival and execution
  components use the observed price between the source and execution.
  This decomposition cannot identify how much drift was caused by latency.
  Legacy rows without an execution event stay outside execution coverage.

### Investigate a missed opening

Use a private isolated research deployment. Enable decision history for
book capture before the test period. A post-commit public read records
the next observed book for skipped entries. This adds request load. There
is no historical depth backfill. From `backend`, export the current epoch
through its last sampled portfolio, then use an ID printed by the export.

```bash
python -m app.cli.paper_attribution export --account ACCOUNT --file run.attribution.json
python -m app.cli.paper_attribution replay --file run.attribution.json --miss OPENING_ID
```

Export reads a repeatable, read-only snapshot. Keep the file private.
Replay verifies its digest and recorded policy offline. It constructs a
separate account from the preceding sample. The alternative attempts the
original requested size against the following book at the configured IOC
limit. It applies observed depth depletion, fees, subsequent adds, partial
exits, hourly funding, market conflicts, exposure caps and sampled loss
pauses across the portfolio. It compares terminal marked equity with the
recorded account, including displaced trades. A missing size, unsafe time
gap, policy change, absent book, missing funding or required mark makes
the difference unknown.

This is a fixed-request sensitivity test for the standard single-owner
account. Subsequent requests stay at recorded sizes. The model blocks an
order that no longer fits, holds unrelated skipped openings fixed and
cannot reconstruct exchange priority, intrainterval liquidations or
alternative decisions the production engine never recorded. It cannot
validate a wider limit, a different experiment rule or live profitability.

## Research data quality

Starting capital identifies the account's current balance period. Net trading
return divides the reconciled equity change less external cash movements by
the first matched positive equity. A residual over the ledger tolerance
suppresses the return. Costs and posted funding already affect equity.
Price shortfall is informational. Review the matched dates, partial windows,
unresolved or disabled funding, and account settings before comparing amounts.
The quality panel flags missing valuations (including stale marks) and
valuations without a matching equity snapshot even after the account
recovers. Counts cover recorded non-boundary samples in this balance period
and window. They cannot detect samples that were never written. Gaps make
the return provisional and can hide intraperiod drawdowns.

Execution groups show median visible opposite-side USD depth for actual
increases with a timestamped book received by decision time. Sum all
recorded ask levels for buys or bids for sells before price limits and paper
consumption. This does not guarantee executable size. Empty sides contribute
zero. Missing books, invalid levels and inconsistent clocks contribute only
to the increase denominator. These selected executions cannot establish
liquidity for unselected sources.

Open **Forskning > Data quality** or follow **Quality** on a paper account.
Select two accounts and a rolling 24-hour, 7-day or 30-day window. Refresh
to take a new snapshot. The report defaults to seven days and lists
experiments first. The summary describes observed records and cannot
detect signals that never reached the database.

- Decisions use source time in the current balance period. Each part of a
  flip counts once. Unique signals use the source and external fill ID.
  Manual, forced, reconciled, time-limit and synthetic retry records stay
  outside the source decision denominator. Full closes include those paths
  and exclude partial reductions. Close days and source counts describe
  sample concentration. Correlated closes can share the same source or day.
- Technical failures include missing inputs, valuation failures, missed
  deadlines and ledger blocks. Unfilled IOC and price drift count as market
  constraints. Minimum orders, copy or risk rules, and no-action skips
  are separate. The share without a known technical problem divides known
  nontechnical outcomes by all parts. Unknown reasons remain visible.
- Realtime P95 uses nearest rank on valid receipt-to-decision intervals.
  Recovery, retries, negative intervals and incomplete timestamps do not
  contribute. The count next to P95 shows timing coverage.
- Funding coverage divides settled payments by settled, captured and
  pending exposures in the window. Disabled rows are flagged separately.
  A missing denominator has no percentage. The quality view includes
  recent unsettled hours while the operations warning allows a minute.
- Return uses the first and last available equity snapshots. Drawdown uses
  the largest percentage decline from a sampled peak. At least two distinct
  times and a positive initial value are required. Check the actual dates
  before comparing accounts with different starts or gaps.
- **Change in marked equity** covers the first and last samples with
  matching equity, timestamp and attribution state in this balance epoch.
  The view gives their actual dates and flags a shorter period when the
  return series extends further. Expand the reconciliation for realized
  PnL plus the change in unrealized PnL, less fees, plus signed funding,
  external flows and adjustments. Investigate residuals above one cent.
  This measures posted amounts. Unresolved funding is still outstanding.
- Positions held at the first mark contribute their change in unrealized
  PnL and subsequent booked results. New positions include round trips
  between samples. A liquidation is a realized close. Each reopening is a
  different position even on the same market. The split uses position
  IDs and includes all execution paths, independent of the decision cap
  or changes in policy. A late funding payment uses its posting time.
  Older samples use the market timestamp when no cash cutoff is available.
  Unlinked movements remain unassigned. Conflicting movement totals or
  missing inventory suppress the split.
- **Gross exposure** uses absolute marked notional at the latest sample.
  Outside selection means the account's allocation was inactive at that
  sample. Older inventory can still show gross exposure and concentration
  with all membership marked unknown. A flat account or unknown
  membership has no outside percentage. The largest source and market
  shares use total gross notional. Exit-only status and pending manual
  requests and retry rows are current at report time.
- Time outside selection counts account hours with any such position.
  Multiply the outside notional at the start of each covered interval by
  its hours to get USD·h. For example, $600 outside for 90 minutes adds
  1.5 hours and 900 USD·h. Both endpoints need matching marks and known
  membership, no more than twice the configured interval apart. No time
  is inferred after the last sample. Check coverage before comparing
  accounts. An uncovered window has no duration or notional-hours estimate.
- **Execution by engine and path** groups the same bounded sample by
  engine and recorded path, adding IOC retry rows only to this view.
  Percentiles use nearest rank over nonnegative intervals with two
  timezone-aware clocks. Time to flat runs from a full source exit or
  flip to its simulated full close. Pending, partial, manual and forced
  exits cannot establish that duration. Retry rows keep the source time.
  Price shortfall sums signed filled size times execution minus source
  price. Positive values are costs. The displayed counts show pricing
  and requested-size coverage separately.
- The source check records what execution knew. A reconstructed late
  increase means a unique same-side source trade covering the source
  timestamp closed before the decision. Missing or ambiguous matches
  remain unknown. A late observation alone cannot establish that a
  close was visible in the decision transaction.
- **Funding by opening engine and path** uses the position's unique
  opening within the epoch, including openings before the window.
  Unknown origins stay separate. Each enabled position-hour counts once.
  The number of affected hourly boundaries can overlap across groups.
  The System view separately covers the last 15 minutes within the
  newest 1,000 execution events and shows outstanding funding at least
  one minute old across all hours. Neither view sends notifications.
- Matching requires the same source, fill and sequence, agreeing market,
  side, source price, size and time, and the same known engine. Versions
  come from diagnostics or the recorded policy. Conflicting versions are
  unknown. Different outcomes compare actions, reasons and copied sizes.
  Earlier turns require the same processing batch and valid account turns.
  The engine table groups decisions by version, including noncontiguous
  periods. Differences can reflect settings, capital or market conditions.
  Use controlled trials for conclusions about strategies.
- **Shared market** compares an account with recorded `share_cross_market`
  policy to a standard account that skipped a matched part because its
  market was reserved. It counts increases, opposite sides and isolated
  margin conflicts. For actual sharing, the new fill records combined
  gross value at the decision mark and total market margin after the
  increase. Peaks use only recorded measurements. An older fill, or a
  candidate with no coexisting position, cannot supply a combined value.
  Compare one pair at a time to avoid counting the same fill repeatedly.

## Research copy timing

The private `GET /research/timing?days=7` endpoint reads a single database
snapshot. It accepts 1 through 30 days. It makes no writes or exchange
requests and needs neither study registration nor decision history. Only
aggregates leave the API. Scoring and the copy engine do not use this report.

- Use the currently enabled, unarchived watchlist. Include reconstructed
  trades only when the source sync revision matches the wallet fill revision.
  This checks processing of received data. It cannot detect missing feeds
  or reconstruct past eligibility. Use source close time in the half-open
  window ending at the report time, with a warning above 10,000 closures.
  Open positions and ignored source fills have no completed duration here.
- Valid durations equal close minus open and are nonnegative. Cumulative
  thresholds include equality. Profit share divides positive realized
  source PnL after trade fees in the threshold by all such gains among valid
  durations. Funding and paper results are excluded. Without gains the share
  is unavailable. Each position counts once, with no equal-wallet weighting.
- Match realtime paper opening parts by source, market, side and exact
  opening millisecond across accounts. Include skips and flip openings.
  Exclude ambiguous lifecycles and multiple distinct fill parts. An order
  book counts once when any matched account recorded depth. Later additions
  and recovery cannot substitute for the original realtime opening.
- Require agreeing exchange and first receipt times and ordered, timezone-aware
  clocks through the report time on every matching row. Use the earliest
  decision, even if it skipped. Report nearest-rank percentiles separately
  for opening to receipt, receipt to decision and opening to decision.
  A close must strictly precede a timestamp to count as already closed.
  Among timed openings, any matching paper execution counts as an entry.
  An entry after a later account's delay can still follow an early skip.
  Use Data quality for per-account execution evidence.

The watchlist, measurement coverage and engine versions can vary. This
retrospective sample cannot establish what was known at selection, prove
the close was visible in a decision transaction or justify a scoring rule.

## Paper funding audit

Forskning and the operations warning report payments pending for at least
one minute across all paper accounts. Affected hours count distinct UTC
boundaries. Missing rates and missing oracles count payments and may overlap.
A pending payment can also have both inputs while waiting for settlement.
Check the trading worker's `paper-funding-observer` status and per-DEX logs
for sample counts, request failures and latency. Multiple samples can
cover the same market. A failed sample alone does not imply a missed hour.

The one-minute warning coincides with eligibility for the first history
lookup. Inspect the next completed risk pass. The stored `checked_at`
uses the start of that pass. The worker logs one `Funding history`
result per successful market request with queue time, request duration,
receipt and whether the requested hour was published. `Funding settlement`
reports actual commit completion and new payments per boundary and DEX,
including zero for requested groups without a new payment. Rate batch,
other market input and risk transaction durations are shared across
groups on the same pass. Count each pass once for latency. A rate with
no eligible oracle leaves the payment pending.

Run the following from the backend directory with a configured database.
The first invocation lists overdue payments grouped by market and boundary.
The second runs against a separate, restored archive from the same
deployment after switching the local database configuration to that copy.
Use UTF-8 for the report. Both commands use read-only transactions.

```sh
python -m app.cli.funding_audit > funding-gaps.json
python -m app.cli.funding_audit --check-archive funding-gaps.json
```

Only missing oracles are compared. An archive candidate requires an exact
market and UTC hour, a finite positive oracle and a stored observation in
the preceding 30 seconds up to the boundary. Verify the archive's origin,
network and capture policy independently. The stored hour does not preserve
the original request and receipt timestamps. A match is evidence for review,
never automatic permission to book a payment. A snapshot taken after an
observation was missed may contain the same gap. Neither command changes
balances or reconstructs a price from a mark, candle or later quote.

## Paper decision diagnostics

New paper decisions store a small `diagnostics` object in
`paper_copy_fills.raw_payload`, including when decision history is disabled.
No migration or backfill is required. Older rows lack this field. A missing
field means unknown, including on retries of legacy synthetic IDs.

- `engineVersion` records the copy engine independently of the app release.
  Manual, reconciled and liquidation records also carry this version.
- `signalId` hashes the lower-case wallet and external fill ID as a canonical
  JSON pair. Both sides of a flip share the ID. Use `sequence_index` to
  separate parts. Partial close retries inherit the ID from the previous
  row, even when the new IOC has a synthetic external ID. Existing retry
  replacement and deduplication rules still apply. Synthetic position
  closures without a source trade do not have a signal ID.
- `batch.id` groups one processing attempt. Count shared timings once per
  batch. `batch.startedAt` uses UTC. Realtime inbox deliveries include
  `batch.attempt` and `trace.claimedAt` for the current claim. Original
  receipts and admission survive retries. The paper batch debug log
  records completion and commit duration after the write succeeds.
  `batch.stagesMs` covers allocation, parallel inputs, fees, open
  market lookup, quote loading, books and locks, and account preparation.
  Source state and pricing durations overlap inside parallel inputs.
- `accountScopeMs` is shared across parts for an account and fill.
  `batchElapsedAtPartMs` includes preparation and earlier work in the batch.
  `partMs` contains monotonic durations for reached stages only, ending at
  payload construction before commit. Recording includes work after the
  simulated fill or skip. Use the existing `trace` for exchange, receipt,
  queue, pricing, decision and simulation times. Missing stages are unknown
  or unreached. Never sum the offsets and durations as independent costs.
- For `paper_valuation_unavailable`, `valuation` identifies the first
  blocking market, check stage, reason, UTC check time, effective quote age
  and configured age limit in milliseconds. Age uses the earlier of successful
  HTTP dispatch and source time (dispatch alone when source time is absent).
  Budget wait and previous attempts are measured separately. A missing quote has
  null age. Reasons cover missing quotes, missing marks, missing maintenance
  tiers, invalid timestamps, stale marks, collateral mismatch and incomplete
  equity or source valuation. The blocking market may differ from the trade.

To follow one signal across experiments, bind its ID in a read-only query.
Restrict the time range with exchange timestamps, including the original
trade time for retries. Each row represents a stored decision.

```sql
SELECT account_key, sequence_index, action, skipped_reason,
       raw_payload->'diagnostics' AS diagnostics
FROM paper_copy_fills
WHERE filled_at >= :start_at AND filled_at < :end_at
  AND raw_payload->'diagnostics'->>'signalId' = :signal_id
ORDER BY sequence_index, account_key, created_at;
```

## Changing Copy Behavior

Paper trading measures the live strategy, so its results must stay comparable
over time and must predict live:

- Put a rule that paper and live share in
  `backend/app/services/copy_decision.py` and call it from both engines.
- Bump `COPY_ENGINE_VERSION` in `backend/app/services/copy_policy.py` to the
  date of the change whenever code changes what paper or live copies, how
  paper simulates it, or how a wallet is scored: the score picks the sources
  and sizes their allocations. A second change on the same day appends `.2`, a
  third `.3` and so on. Compare the date and numeric revision together so
  `.10` follows `.9`. A bare date is revision one. Paper fills carry the version in
  their policy fingerprint, so results before and after the change stay apart.
  A changed setting needs no bump: settings named `trading_copy_*`,
  `paper_copy_*` or `scoring_*`, and those in `EXTRA_POLICY_SETTINGS`, are
  part of the fingerprint already. A new setting with one of these prefixes
  that changes no decision, such as how often a job runs, goes into
  `NON_POLICY_SETTINGS`.
- Compare the change with live. List every rule paper applies that live does
  not, or the other way round, in `PARITY_GAPS` in
  `backend/app/services/copy_parity.py`, and remove an entry in the change
  that brings live in line. Then set `PARITY_REVIEWED_ENGINE_VERSION` to the new
  engine version; `test_live_parity_was_reviewed_against_the_running_copy_engine`
  fails until you do. Every listed difference makes the dashboard warn that
  live is not in sync with paper, and a live start must accept it.

### Comparing paper and live decisions

Run `python -m pytest tests/integration/test_copy_control.py -q` in the
backend test environment. The harness uses PostgreSQL, identical source
events and a recorder at the live submission boundary. It has no signer
or exchange client. Compare the requested size and limit before comparing
the actual fill. A partial book fill can be smaller than a valid request.
Keep unresolved-order differences paired with a registry key. The live
safety and lifecycle suites cover dispatch recovery and reconciliation.

### Paper Experiments

An experiment account changes named copy rules on purpose, so a variant runs
next to the live rules against the same sources. Its rules live in
`backend/app/services/paper_experiments.py`, fixed when the account is created,
and are stored in `paper_trading_accounts.experiment_rules`; SQL NULL keeps an
account on the live rules.

- An experiment rule is no parity gap and goes into no `PARITY_GAPS` entry:
  live never applies it, and the registry compares live with the accounts on
  the live rules only. The dashboard instead marks every experiment account
  as one whose results never predict live.
- Adding or changing an experiment rule needs no `COPY_ENGINE_VERSION` bump
  as long as the accounts on the live rules copy as before. Every experiment
  rule is part of its account's policy fingerprint under an `experiment.`
  prefix, so experiment fills never share a policy with live-rule fills.
  Code that changes what the live-rule accounts do still bumps the version.
- Replay a new rule on stored history first when the
  [strategy replay](#strategy-replay) can express it.
- Pass a rule to the shared rules in `copy_decision.py` as an explicit
  argument that defaults to the live behavior, so live keeps calling them
  unchanged, and tag every fill the rule makes with its name in the fill
  payload's `paper.experimentRule`.

## Git Workflow

| Branch | Purpose | Changed by |
|---|---|---|
| `development` | Finished work that is not published yet | Pull requests from task branches |
| `main` | Production, deployed to the VPS by the timer | Pull requests from `development` |

1. Start a task branch from the latest `development`:
   `git switch -c feature/<name> origin/development`.
2. Open a pull request into `development` and merge it when CI passes. Nothing
   reaches the VPS yet.
3. To publish, open a pull request from `development` into `main` and merge it
   when CI passes. The VPS deploys the merge commit after its own CI run. See
   [Automatic Deployment](deployment.md#automatic-deployment), also for
   configuration changes, which wait for a manual deployment.

Merge commits are the only merge method GitHub allows on both branches. A
squash or rebase into `main` would copy the commits, and the next release would
show them again or conflict.

An urgent fix takes the same route. When `development` holds work that is not
ready to publish, start the fix from `origin/main`, open the pull request into
`main`, and merge `main` into `development` afterwards through a pull request.

The `Protected branches` ruleset (Settings > Rules > Rulesets) covers both
branches and has no bypass list, so it applies to the owner too. It blocks
deletion, force-pushes and direct pushes, and requires a pull request with
passing `backend-quality`, `backend-tests` and `frontend` checks. It requires no
approving review, since the repository has one maintainer. Rename a CI job and
the required check in the same change, or no pull request can merge.

## Test Suites

The root test configuration registers `tests.integration_fixtures` so mixed
unit and integration file lists resolve the same fixtures in any order.
Only tests requesting the integration database or Redis fixture connect to
the disposable services. Both fixtures release the cached application engine.

Install the backend development tools once:

```powershell
cd backend
..\.venv\Scripts\python.exe -m pip install -c constraints.txt -e ".[dev]"
```

Run the regular backend and frontend suites without external test services:

```powershell
.venv\Scripts\python.exe -m pytest backend\tests -q
cd frontend
npm run test:run
```

Run the same quality checks as CI from `backend`:

```powershell
..\.venv\Scripts\python.exe -m ruff check app tests
..\.venv\Scripts\python.exe -m ruff format --check app tests
..\.venv\Scripts\python.exe -m mypy
..\.venv\Scripts\python.exe -m pip_audit --skip-editable
..\.venv\Scripts\python.exe -m pytest tests -q --cov=app --cov-report=term
```

In exchange cache tests, await the refresh completion event before checking
the next order. The factory call count advances before the background thread
publishes the new client or records a retry deadline.

For chart hover tests, sample the center and both sides of each hit boundary.
Moving the pointer over every pixel rerenders the chart hundreds of times
and can exhaust the CI timeout under coverage.

Run the frontend checks from `frontend`:

```powershell
npm run lint
npm run typecheck
npm run test:coverage
npm audit --omit=dev --audit-level=high
```

mypy checks `backend/app` with the settings in `backend/pyproject.toml`. It
always type checks for Linux, the production platform, so results match on
Windows. Property-based tests use Hypothesis. Set `HYPOTHESIS_PROFILE=thorough`
to run 2000 examples per property instead of the default 100.

Run the real Postgres, Redis, Alembic, and FastAPI integration suite on Windows:

```powershell
powershell -ExecutionPolicy Bypass -File infra\run-integration-tests.ps1
```

The integration runner starts the disposable services from
`docker-compose.test.yml`, migrates an empty Postgres database to Alembic head,
runs tests marked `integration`, and removes the test volumes afterward. Use
`-KeepServices` only when the disposable database and Redis instance are needed
for debugging. The same unit, integration, frontend, lint, format, type,
dependency audit, coverage, compile, and build checks run in
`.github/workflows/ci.yml`.

One repository setting is recommended on GitHub but is not enabled by the code:
Settings > Code security, enable Dependabot alerts and Dependabot security
updates. `.github/dependabot.yml` covers routine version updates, which target
`development`.

## Copy operation regression checks

Use the opt-in BTC entry matrix from the repository root on Windows.

```powershell
powershell -ExecutionPolicy Bypass -File infra/run-integration-tests.ps1 -PaperBurst
```

The runner uses disposable Postgres and Redis. One delivery contains 10,
44, 100 or 500 ordered BTC fills sharing a receipt time and one source.
Each case uses 1, 3, 6 or 7 identical accounts and a 20-second decision
deadline. Market, source state, fees and
depth are local fixtures. The measured path starts at the paper processor.
Network and inbox delay, independent concurrent senders and production
latency are outside this benchmark.

Compare total processing time, SQL statements, receipt-to-decision p50, p95 and p99,
first-turn counts, p95 within-signal decision spread, outcome differences
and rejection reasons. A fast run with many stale valuations does less
work. The suite checks cardinality, opening counts, rotation, page counts
and budgets for SQL statements and market reads. Wall time varies by host. The regular integration suite
also checks seven-account inbox delivery and replay, changes in held
markets while pricing and failed refreshes without relaxing risk checks.

The matrix prints statement counts and elapsed cursor time by operation
and first table. Compare the digest of account, source fill, action,
skip reason, size and fee on the same fixtures. Correlate any differences
with the recorded decisions before interpreting a speedup. This fixture
uses synthetic source events and zero fees. Keep the tests with persisted
inbox events, paid entries, exhausted depth and rolling limit boundaries
in the regular integration suite. `test_copy_burst_requests.py` there runs the
real input readers and counts the exchange requests of a burst.

The same runner tests a separate burst of 44 BTC reductions on seven
existing positions, starting before ingestion and including the durable
claim. It checks SQL volume, executed size, zero residual debt and flat
inventory after commit. Exit delays start at the fixture receipt before
ingestion. The reported duration includes local database work.

The mixed cases ingest one paid ETH opening and either 44 or 440 BTC
reductions in pages of 44 from an independent source. Both use seven
identical accounts with 10,000 each and 55 BTC per account at a fixture
price of 100. Every reduction exceeds the minimum and the initial inventory
fits the exposure limit. The durable worker starts with no local wakeups.
Check the three latency groups separately. The test verifies all decisions,
flat BTC, one ETH position per account and reconciled fees and cash.
The regular suite also interrupts a worker after commit before acknowledgment,
replays the claim and checks that an HTTP 429 on marks cannot hold exits
from an independent source. A failed fetch is shared among concurrent
waiters on that DEX. A subsequent call can retry immediately.

Use the isolated Compose test database and Redis described above. Run
`python -m pytest -s tests/integration/test_copy_operations.py` from the backend
with the same test-only environment. The Compose test server preloads
`pg_stat_statements`. The test samples lookup deltas without resetting counters
and asserts query counts with an engine listener even without the extension.
Elapsed time is diagnostic only. Run `bash infra/test-operations.sh` from the
repository root to exercise the documentation path filter and archive publication
with local command doubles.
