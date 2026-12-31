# Features

This document lists the current product features and the intended near-term
features that are already represented in the architecture.

## Implemented

### Health Check

Endpoint: `GET /health`

Shows service status, environment, current mode, Hyperliquid network, and dependency
status for Postgres and Redis.

Behavior:

- Returns `status: "ok"` only when required dependencies are healthy.
- Returns `status: "degraded"` with HTTP 503 when Postgres or Redis is unavailable.
- `GET /ready` returns the same readiness payload.

### Dashboard API Auth

Backend routes are protected by Basic Auth by default.

Behavior:

- `GET /health` and `GET /ready` remain unauthenticated for uptime checks.
- All other backend routes require `DASHBOARD_AUTH_USERNAME` and
  `DASHBOARD_AUTH_PASSWORD`.
- Production startup fails if auth is disabled, the username is empty, or the
  password is still `change-me` or shorter than 8 characters. A longer unique
  password remains recommended.
- The Next.js dashboard uses the same Basic Auth settings before serving
  dashboard pages, `/api/backend` proxy routes, or any other route except
  static build assets.
- With `APP_ENV=production`, the dashboard applies the same credential rules as
  the backend and never falls back to the development defaults. Unsafe
  settings make it answer every request with HTTP 503 and log the reason.
- Failed dashboard logins are throttled per client IP. Reaching the configured
  number of failures within the window locks that IP out with HTTP 429 and a
  `Retry-After` header for the lockout period, even for correct credentials. A
  successful login clears the counter. The client IP comes from the
  `X-Real-IP` header set by Caddy.
- Credentials are compared as UTF-8 through fixed-length digests, so non-ASCII
  passwords work and comparison time does not depend on the input.
- The Next.js image optimization endpoint is disabled because the dashboard
  serves no images.
- The Next.js dashboard proxies browser API calls through `/api/backend` and adds
  backend auth on the server side.
- Server-side dashboard data fetches also add backend auth from environment
  variables.
- Browser mutations must be same-origin at the frontend proxy. Behind Caddy,
  same-origin uses the trusted forwarded public host and protocol rather than
  the internal frontend container address. The backend also rejects
  authenticated mutation requests whose `Origin` is neither same-origin nor in
  the configured CORS allowlist.
- These paired origin checks provide CSRF protection for browser mutations.
- Non-browser clients without an `Origin` header remain supported through Basic
  Auth.

Config:

- Backend auth enablement: `dashboard_auth_enabled` in
  `backend/config/app.json`
- Frontend auth enablement: `dashboardAuthEnabled` in
  `frontend/config/app.json`
- Login throttle: `dashboardAuthMaxFailedAttempts` (default 10),
  `dashboardAuthFailureWindowSeconds` (default 900), and
  `dashboardAuthLockoutSeconds` (default 900) in `frontend/config/app.json`
- Credentials: `DASHBOARD_AUTH_USERNAME` and `DASHBOARD_AUTH_PASSWORD` in `.env`
- Frontend production mode: `APP_ENV=production`, set for the frontend service
  in `docker-compose.vps.yml`

### Dashboard Interface

The Next.js dashboard is a dense internal operations tool. It is built to answer
"what is the system doing right now" on every page without hiding data.

Behavior:

- Seven pages in three navigation groups: Monitor (Overview, Trading,
  Activity), Research (Wallets, Discovery, Analytics), and Infrastructure
  (System). Desktop uses a fixed sidebar; narrow screens open the same
  navigation from a menu button.
- A status bar on every page shows the execution mode (PAPER, LIVE, or
  MONITOR), the Hyperliquid network, API, Postgres, and Redis health, realtime
  wallet slots, and every running background job with its progress and how
  long it has been running. It polls `/health` and `/operations/status` every
  10 seconds, every 3 seconds while a job runs, and only reports the backend
  as unreachable after two failed polls in a row.
- Every page starts with a plain-language sentence about what it shows. Metric
  labels with a dotted underline explain themselves on hover.
- Light and dark themes share one set of color tokens. The theme follows the
  operating system by default and can be pinned to light or dark from the
  sidebar; the choice is stored in the browser.
- Color carries meaning only: green for gains and healthy state, red for losses
  and failures, amber for warnings, and blue for work in progress. Buttons and
  selections are neutral.
- Type is IBM Plex Sans with IBM Plex Mono for addresses and identifiers,
  self-hosted from npm packages so builds need no font download. Tables and
  body text are 14px, secondary lines and table headers 13px, and the smallest
  labels 12px. Tables use tabular figures and right-aligned numbers.
- A text size setting in the sidebar scales the whole interface, text and
  spacing together, to Normal, Large (about 9% bigger), or Larger (about 19%
  bigger). The choice is stored in the browser and applied before the first
  paint. Wide tables scroll sideways at the larger sizes instead of hiding
  columns.
- The bottom of the sidebar shows the running version, the commit date (UTC)
  and short hash, for example `2026.11.27-ae25439`. `infra/deploy-vps.sh`
  passes it to the image builds as `APP_VERSION`; the frontend bakes it in
  as `NEXT_PUBLIC_APP_VERSION`, and the backend reports the same value in
  `/health` and on the System page. Builds outside the deploy script show
  `dev`.
- Numbers use en-US formatting: `$1,234.56`, a real minus sign for negative
  values, compact `$601.2M` for large totals, `12.3%`, and `2.5×`. Times show as
  short dates (`Oct 10, 23:51`) or relative times (`4m ago`) with the full
  timestamp on hover.
- Destructive actions ask for confirmation in a dialog that explains the
  consequence; Cancel has the focus so Enter does not confirm by accident.
- Lists use sortable or paginated tables instead of card grids. Wide tables
  scroll horizontally on small screens without hiding columns.
- Consistent loading, empty, not-found, offline, and recoverable error states.
- Discovery import, pool reimport, and wallet scoring jobs show stage text, a
  progress bar, the result of the last run, and Run or Cancel actions on the
  Overview and System pages. A running job shows a timer that counts up every
  second from its start, and a finished, failed, or canceled job shows how long
  its last run took. All timers on a page share one clock, so they show the
  same second, and they only start in the browser, so a slow page never shows
  a stale time. Cancellation is cooperative and database-backed, so jobs stop
  at a safe source, wallet, batch, or persistence checkpoint instead of
  terminating in the middle of a database write. A canceled job is shown as
  canceled, never as still stopping.

Pages:

- `/`: Overview. Accounts with equity and PnL, the wallet pipeline from
  discovered candidates to wallets followed live, a list of everything that
  needs attention (failing services, stale workers, full disks, missing
  backups, failed jobs, exit-only accounts, paused live accounts), background
  jobs, the top ranked wallets, and recent events.
- `/trading` manages live accounts, exchange reconciliation, positions,
  sources and history. `/accounts` redirects here.
- `/research` (Forskning) compares paper accounts and experiments and
  opens the selected account's controls and detailed results.
  `/paper-trading` and old Trading links to known paper accounts redirect here.
- `/research/trials` starts, tracks and reviews [controlled trials](controlled-trials.md).
  The opt-in dashboard uses `GET /research/trials`, `POST /research/trials`
  and `POST /research/trials/{id}/cancel`. The start request requires a
  UUID requestId, a supported kind, a lossBudgetUsd and confirmed=true.
  Retrying the same enrollment with the same ID returns the existing trial.
- `/research/studies` displays the local JSON reports for studies A through E.
- `/activity`: the live event stream. `/live-feed` redirects here.
- `/wallets` and `/wallets/[address]`: the wallet pool, archived wallets, and
  wallet details.
- `/discovery`: discovery runs, the per-source funnel, rejection reasons, and
  candidates.
- `/analytics`: paper copying of one account in one period, and pool,
  scoring, source, and coin analytics.
- `/system`: Health, Database, and Maintenance tabs. `/ops` and `/database`
  redirect here.

### Ops Health Monitoring

Endpoint: `GET /ops/health`

Dashboard page:

- `/system` (Health tab)

What it does:

- Shows overall VPS and service health without exposing database maintenance
  actions.
- Checks Postgres and Redis dependency status.
- Shows disk usage, memory usage, load average, and configured service mode.
- Reads the latest Postgres backup dump from the read-only mounted backup
  directory when backup status monitoring is enabled.
- Backup status monitoring is enabled by default. Docker Compose runs the
  `postgres-backup` service, which writes a Postgres dump every 24 hours by
  default.
- Shows worker instance identity, capabilities, heartbeat freshness, per-loop
  status, restart counts, last progress, last error, and realtime queue health.
- Shows the Hyperliquid request weight of every process against the 1,200 per
  minute limit Hyperliquid applies per IP address: the API process measures
  itself, and each worker reports with its heartbeat. Per process it lists the
  budget, the weight of the last complete minute, the 15 minute average split
  into copy execution and background work, the heaviest minute of the last
  hour, how long requests waited for budget, how many requests Hyperliquid
  answered with 429 in the last hour, and the request types that cost the most
  weight. Any 429 response raises a warning and a note.
- Shows whether each process draws from the shared Hyperliquid budget in Redis
  and how often it could not reach Redis in the last hour. A process that uses
  its own local budget while the shared budget is enabled raises a warning and
  a note.
- Shows recent long-running operation statuses for discovery, pool reimport,
  scoring, and pruning.
- Shows each configured discovery source's last run, last success, wallets
  fetched, and consecutive failures. Several sources are unofficial endpoints
  that can change without notice; a failing or empty source raises a warning
  and a note, but never degrades overall health.
- Shows the Live Signing Key for every live account: whether the configured
  Hyperliquid key is a verified API wallet for that account, the signer and
  account addresses, and when it was checked. With live trading enabled, an
  enabled or exit-only account without a verified API wallet raises a warning
  and a note.
- Refreshes the page data automatically every 15 seconds while the browser tab
  is visible.

Config:

- Worker, lease, supervisor, realtime inbox, disk, and backup status values:
  `backend/config/app.json`
- Automated backup interval and retention: `backend/config/backup.env`

### Analytics

Endpoints:

- `GET /analytics?account=<key>&period=<period>`
- `GET /analytics/discovery-sources`

Dashboard page:

- `/analytics`

What it does:

- Describes one paper account in one period. The page opens on the account last
  selected in Forskning and the period since its last reset, and a link
  can name both with `account` and `period`. The periods are since the last
  reset (`reset`), since the current copy policy started (`policy`), the last 7
  or 30 days (`7d`, `30d`), and all history (`all`). Every period but all
  history starts at the last reset at the earliest, so results from before a
  reset never mix with results after it.
- Sorts every source fill paper saw into an entry or an exit, and each into
  copied, missed, blocked by rules, or nothing to copy. Missed means the rules
  let the fill through but paper did not take it: too late, without data, or
  unfilled. Blocked means a copy rule decided against it, such as a risk stop,
  an exposure cap, a retained source, or a position the source held before it
  was followed. Nothing to copy means the fill asked for nothing, such as a
  close of a position paper never held. Recovery and manual closes are counted
  apart.
- Shows the missed-entry rate as the headline: missed entries out of the
  entries the rules let through. Blocked entries and fills with nothing to copy
  do not count against it. A skip reason this version does not know counts as
  missed and is marked unclassified.
- Shows the capture rate, also per source: of the source trades opened in the
  period while their source was followed, the share paper opened too. A trade
  whose opening fill paper never saw is not counted.
- Shows how much the result rests on single sources: closed net PnL with and
  without the best source, the median result per source, the profitable
  sources, the long and short results, and the profit factor and worst trade,
  both for closed trades and with open positions counted at the current mark
  before the closing fee.
- Lists paper copying by source and the skip reasons grouped by outcome, each
  marked as a skipped entry or exit.
- Aggregates wallet pool coverage, scoring coverage, and average score, and
  shows score distribution buckets, current drawdown data buckets, and average
  score components for profitability, consistency, risk, copyability, and
  recency.
- Lists opportunity wallets using enabled, positive-score, drawdown-ok wallets
  with enough reconstructed trade history.
- Lists risk watchlist wallets using current drawdown, margin stress, historical
  drawdown, and unavailable live drawdown state. The drawdown level shows how
  scoring treats the current drawdown: low, penalized from
  `scoring_current_drawdown_penalty_start_ratio`, or score capped from
  `scoring_current_drawdown_score_cap_start_ratio`.
- Shows 30D source-wallet performance from reconstructed closed source trades,
  including net PnL, ROI, win rate, and average hold time.
- Shows 30D coin performance so copied markets can be compared by trade count,
  net PnL, ROI, and win rate.
- Shows wallet data freshness: the latest stored fill, the latest wallet poll,
  the enabled wallets not polled within three poll rounds, the enabled wallets
  without a fill in 24 hours, and the wallets without current drawdown data. A
  quiet wallet is not a failed poll.
- The discovery funnel by source is on the Discovery and Overview pages, which
  read it from `GET /analytics/discovery-sources`. The Discovery page lists the
  sources in use first, by the wallets that lasted: admitted wallets that stayed
  in the pool for at least 7 days, also as a share of the candidates checked.
  Wallets admitted more recently and still in the pool are shown as too new. Most
  wallets that leave the pool do so within days, so admissions alone say little
  about a source.
- Refreshes automatically every 30 seconds while the browser tab is visible.

### Wallet Pool Management

Endpoints:

- `GET /wallets`
- `GET /wallets/overview`
- `POST /wallets`
- `GET /wallets/{address}`
- `PATCH /wallets/{address}`
- `DELETE /wallets/{address}`

Dashboard page:

- `/wallets`

What it does:

- Adds watched Hyperliquid wallets from a dialog.
- Loads the selected list only. The overview endpoint supplies pool and
  archive totals, enabled and scored pool counts, monitored wallets and
  the target count. The stored fill estimate and polling counters follow
  the System database report. Polling counters include archived wallets.
- Enables or disables wallets, forces a six hour cooldown, imports recent
  fills, and deletes wallets from each row's action menu.
- Stores labels and notes. Notes show on hover in the list and in full on the
  wallet page.
- A label belongs to one wallet. `POST /wallets` and `PATCH /wallets/{address}`
  answer 409 when another wallet, archived ones included, already has the
  label. Labels are trimmed, a blank label is stored as no label, and any
  number of wallets can be without one. The unique index
  `ux_watched_wallets_label` enforces the rule in the database.
- Filters the pool by copied, enabled, disabled, cooldown, and unscored
  wallets, searches name, address, and notes, and sorts by rank, score, 30 day
  return, drawdown, win rate, profit factor, trades, realized PnL, or last
  trade.
- Shows each wallet's score components as five small bars, with the values on
  hover.
- Shows last seen fill time.
- Shows each wallet's current `poolRank`, based on the latest score ordering.
- The Wallet Pool scoring coverage compares scored enabled wallets with all
  enabled wallets. Disabled wallets do not make the coverage look incomplete.
- Wallet detail pages also show that wallet's current pool rank.
- Archived wallets are hidden from the pool list and shown on a separate
  Archived tab (`/wallets?view=archived`). `GET /wallets?archived=true` lists
  them with their archive time and reason, and the Readmit action enables an
  archived wallet, which returns it to the pool.
- Deleting a wallet removes every wallet-owned research and materialization row
  defined by the shared dependency policy. Discovery records and completed
  execution history remain available.
- Deletion returns `409` without mutating data while the source has active copy
  state, an active paper allocation, an open source, paper, or live position, a
  legacy open copy trade, or a non-terminal trading order.

### Discovery Sources

Endpoints:

- `GET /discovery/sources`
- `POST /discovery/import`
- `GET /discovery/candidates`
- `GET /discovery/runs`
- `POST /discovery/prefilter`
- `POST /discovery/backfill`
- `POST /discovery/promote`

What it does:

- Collects wallet candidates before quality-controlled pool admission.
- Skips wallet addresses that already exist in discovery candidates or in the
  wallet pool, so previously processed wallets are not reprocessed by new imports.
- A rejection expires. When a source lists a wallet whose candidate rows are
  all rejections older than `import.retry_rejected_after_days` (14 by
  default), the old rows are removed and the wallet is evaluated again from
  scratch. Rejections rest on conditions that change, such as too few closed
  trades or a negative month. Each run's metadata reports the count as
  `retriedRejected`. Set the interval to 0 to keep rejections permanent.
- Tags every candidate with the source that found it, source rank, cohort/label,
  `source_account_value_usd`, `source_pnl_usd`, `source_roi_pct`, copy score
  when available, and account role.
- Stores discovery import runs so source quality can be measured over time.
- A source that fails, for example on a rate limit, is stored as a failed run
  with its error. The import continues with the remaining sources, and the
  failed source is read again on the next run.
- Supports Hyperliquid 1D, 7D, 30D, and all-time leaderboard sources.
- `hyperliquid_leaderboard_screen` reads every row of the same leaderboard
  download instead of the top rows by PnL, which are mostly accounts far too
  large to copy at our size. A row passes the screen in
  `sources.hyperliquid.screen` when its account value is 5,000 to 2,000,000
  USD, its month PnL is at least 1,000 USD with a month ROI of 5% to 150%, its
  week PnL is positive, its month volume is 3 to 300 times its account value,
  and its all-time PnL is at least 0.9 times its month PnL. The last rule lets a
  wallet in whose good month is its whole history, but not one whose month only
  earned back an earlier loss. The screen uses only
  the download, so it spends no Hyperliquid request budget. Matches are ranked
  by month ROI. The source returns all of them and the import takes at most
  its limit of new candidates per run (150 by default), reported as
  `over_new_candidate_limit` for the rest, so later runs work through the
  list. It does not expand subaccounts.
- `hyperliquid_builder_fills` finds users of wallet apps such as Phantom and
  MetaMask, most of whom are too small or too new for the leaderboard.
  Hyperliquid publishes each app's routed fills as one file per day, a day or
  more afterwards. The source reads the newest 30 published days of the apps in
  `sources.hyperliquid.builder_fills.builders` and keeps users with fills on at
  least 8 days, at least 20 closing fills, and at least 1,000 USD of realized
  PnL after the app's fee and an estimated exchange fee. It counts perps only,
  and only what went through those apps. Users whose profit is large compared
  with their average trade come first, since a profit smaller than one trade is
  mostly a large leveraged bet. Like the screen it returns every match and the
  import takes at most its limit of new ones per run (300 by default). The files
  come from Hyperliquid's statistics site and spend no request budget. Each run's
  metadata reports `filesByApp`: an app with 0 files has a wrong address or has
  closed.
- `import.source_min_interval_hours` sets the least time between two scheduled
  reads of a source. The wallet app files are about 310 MB and change once a day,
  so they are read again after 20 hours. A failed read is tried again in the next
  import, and an import started for named sources always reads them.
- `import.source_limits` overrides `import.limit` per source. The defaults
  read 300 rows from each Hyperdash profitable cohort, which page 100 rows at
  a time. A limit passed to the import endpoint applies to every source.
- Defaults to the leaderboard screen, the wallet apps, Hyperliquid 7D and 30D
  vault leaders, and the configured Hyperdash groups and cohorts.
- The 1D, 7D, 30D, and all-time leaderboards and the HyperTracker sources can be
  imported by hand but are off by default. Until December 2026 the three windowed
  leaderboards and HyperTracker took 45% of all candidate checks and gave 10 of
  the 223 wallets that stayed in the pool for 7 days.
- The windowed leaderboard sources also import the subaccounts of their wallets.
- The leaderboard windows share one leaderboard download per discovery run, and
  both vault sources share one vault list. Each master's subaccounts are looked
  up once per run, even when several windows list it. A master whose
  subaccounts an earlier run listed within `import.subaccounts.recheck_hours`
  (24 by default) is not looked up again, because existing candidates are
  skipped anyway. Set it to 0 to look up every master in every run. Each run's
  metadata reports `subaccountLookups` and `subaccountLookupsSkipped` per
  leaderboard source.
- A subaccount without perp value is valued from the spot balances its lookup
  already returns. Only when it holds spot USDC does discovery read its account
  mode, a request of weight 20, to decide whether that USDC is its account
  value.
- Imports Hyperliquid vault discovery candidates as both the vault address
  (`account_role = vault`) and the vault leader address
  (`account_role = vault_leader`), so vault trading and manager trading can be
  backfilled and scored separately.
- Filters vault discovery to open `normal` vaults, excluding HLP parent/child
  protocol vaults from copy candidate intake.
- Skips vaults below the discovery `min_account_value_usd` threshold before the
  source limit is filled, then ranks remaining vaults by each vault source
  window's ROI first, 7D or 30D, and TVL second.
- Includes configurable Hyperdash source adapters, but they require stable
  `discovery_hyperdash_*_url` config values before use.
- Imports Hyperdash profitable, very profitable, and extremely profitable
  cohorts by default.
- Can import public HyperTracker segment wallet snapshots for Money Printer,
  Smart Money, Grinder, and Humble Earner from the configured
  `discovery_hypertracker_static_base_url`.
- Can import the public HyperTracker avg daily perp PnL leaderboard from the same
  static base URL.
- Runs a configurable source-metadata prefilter after import by default.
- Keeps discovery tunables in organized `backend/config/discovery.json` sections:
  discovery sources, discovery import, prefilter, candidate backfill, quality,
  and promotion.
- Keeps pool reimport and shared fill import tunables in
  `backend/config/pool_fill_import.json`.
- Marks candidates as `accepted` or `rejected` and stores a machine-readable
  `fail_reason` such as `account_value_too_large`, `source_pnl_not_positive`,
  or `source_roi_below_min`.
- Keeps prefilter rules in `backend/config/discovery.json`.
- Candidate backfill imports configured perp fills, reconstructs source trades,
  stores fill/trade metrics on the candidate, and applies trade-quality rules.
- Hyperliquid 429 responses are retried with backoff; if rate limits persist, the
  current backfill batch stops cleanly instead of failing the full API request.
- Any other error while backfilling a candidate marks only that candidate as
  failed, and the batch continues with the next one.
- Each candidate's equity curve is read from Hyperliquid `portfolio` before any
  fill is fetched. The curve costs one request of weight 20, while fills cost
  extra weight for every 20 rows returned, so a full history of 10,000 fills
  costs about 600. An equity drawdown above 40% rejects the candidate with
  `max_drawdown_too_high`, and with `quality.require_positive_equity_return`
  (on by default) a curve without a positive return rejects it with
  `equity_return_not_positive`, both without fetching fills. Without readable
  equity history these checks are skipped and the trade checks decide.
- A source that gives no account value, such as the wallet apps, leaves the
  prefilter nothing to judge. The candidate's latest total account value, spot
  included, is then read from the same curve, stored on the candidate, and held
  to the prefilter's limits (`account_value_too_small` below 1,000 USD). This
  holds also when the history is too short for the drawdown and return checks.
- The trade checks measure a candidate the way the score does: on the trades of
  the scoring window (`window.days` in `scoring.json`, 60 days), although the
  backfill fetches 90 days. The longer history gives a trade that was opened
  before the window its entry. The fill count, trade count, PnL, and trade size
  stored on the candidate cover the same window.
- Quality checks require at least 20 closed trades. The curve read before the
  fills is stored for scoring when the candidate passes the trade checks.
- A candidate the score would cap for its copies is rejected instead of admitted.
  Both limits come from `copyability` in `scoring.json`, so admission and score
  cannot drift apart:
  - `copy_size_too_small`: fewer than half of its trades reach the 10 USD
    minimum order at our per-source allocation (`small_copy_cap.min_ratio`).
    Without readable equity history the size is unknown and is not checked.
  - `copy_cost_not_covered`: its gross realized PnL is below 1.5 times the taker
    fees and slippage of copying the same trades
    (`cost_coverage_cap.min_ratio`).
- Fill imports keep the newest fills when a wallet has more than the page
  limit allows; see Historical Fill Import below.
- Candidates that pass backfill quality checks are inserted directly into the
  wallet pool and marked as `promoted`.
- A promoted wallet is named after its source label, or the source and its
  rank there. Ranks repeat between runs, so when another wallet already has
  the name, the new wallet gets the last four characters of its address
  appended, `Hyperdash profitable #51 (12f2)`, and a longer tail if that name
  is taken as well.
- A promoted wallet's backfill counts as its first pool poll: `last_polled_at`
  is set to the end of the fetched fill window and `last_seen_fill_at` to its
  latest stored fill, so pool reimport continues from there instead of
  downloading the same 90 days again. This applies only while the candidate
  backfill window, page limit, and fill target are at least the pool import's.
- Each discovery run also finishes what an interrupted earlier run left behind,
  for example after a deploy, a worker restart, or a rate-limit pause: imported
  candidates that were never prefiltered are evaluated, and every accepted
  candidate without fills is backfilled. Later imports skip existing
  candidates, so these would otherwise never be processed. A candidate left in
  backfill status `running` counts as interrupted after an hour.
- A restarted worker does not read every source again. With
  `import.run_on_worker_start` it reads at once only the default sources that no
  import has tried within `import.interval_seconds` (6 hours), finishes what an
  interrupted run left behind, and runs the next full import at its regular time.
  A source that failed recently waits for that import too.
- An archived wallet that appears in a discovery source is skipped with
  `archived_cooldown` for 30 days after archiving. After that it is evaluated
  again from scratch and readmitted to the pool if it passes. If it is rejected
  it stays archived, and sources skip it with `archived_recently_checked` for
  `promotion.readmit_recheck_hours` (24 by default, 0 evaluates it on every
  import). A failed backfill gives no verdict, so the next import tries again.
- Equity reject reasons are `max_drawdown_too_high` and
  `equity_return_not_positive`.
- Trade-quality reject reasons include `no_perp_fills`, `too_few_closed_trades`,
  `net_pnl_not_positive`, `profit_factor_below_min`,
  `max_drawdown_too_high`, `avg_trade_notional_too_small`,
  `avg_trade_notional_too_large`, `copy_size_too_small`, and
  `copy_cost_not_covered`.

### Historical Fill Import

Endpoint:

- `POST /wallets/{address}/fills/import`
- `POST /wallets/fills/import-pool`

What it does:

- Pulls historical fills from Hyperliquid `userFillsByTime` and `userFills`.
- Stores them in Postgres.
- Defaults to storing only perp fills, based on Hyperliquid fill direction such as
  `Open Long`, `Close Short`, or flip directions.
- Hyperliquid returns the oldest 2,000 fills of a time range per request, and
  busy wallets have far more than 10,000 fills in 90 days. The first page
  covers most wallets on its own. When it is full, the import reads the newest
  2,000 fills with `userFills` and then walks back from them in time windows
  sized by the wallet's fill rate, until it meets the first page or the page or
  `targetFills` limit is reached. A limit therefore cuts the oldest history,
  never the newest, and only a contiguous run of the newest fills is stored, so
  no gap is left inside it. The response reports `historyComplete` and the
  stored span as `historyStartMs` and `historyEndMs`.
- An import with a fixed end time has no newest page to anchor on, so it reads
  forward and reports where it stopped; the wallet's next poll continues there.
- A full page that ends inside a burst of fills sharing one millisecond is
  continued from that millisecond, and fills already read are skipped, so no
  fill at a page boundary is lost.
- Deduplicates fills by wallet and external fill ID.
- Stores only configured raw payload fields, default `dir`, `liquidation`, `startPosition`, and `twapId`.
- Updates wallet last poll and last seen fill timestamps.
- Returns fetched, inserted, and duplicate counts.
- Returns raw fetched and page counts so spot-heavy wallets are visible during import.
- The pool importer works through all enabled wallets in configured batches.
- First-time wallets get the full configured backfill window, 90 days by
  default. Already-polled wallets refresh incrementally.
- Manual pool reimport uses `force=true` by default, so it refreshes the full
  enabled pool regardless of `last_polled_at`.
- Worker pool maintenance runs 60 minutes after the previous run finished, by
  default, and uses the same batch settings as manual reimport. Wallets polled
  within `min_wallet_interval_seconds` (30 minutes) are skipped, so a worker
  restart does not fetch a just-polled wallet again.
- After maintenance worker pool reimport, wallet scoring runs only when new fills
  were persisted. Configured prune rules then run only after that scoring run
  succeeds.
- Fill imports stop early when the database is near its configured storage limit.
- Pool import uses a database-backed job lock and row-level `SKIP LOCKED`
  selection to avoid duplicate refresh work across API and worker processes.
  Long-running job locks renew their TTL while the owning job is still active.
  Renewal runs at least every 30 seconds. Locks without a renewal for 90 seconds
  are treated as stale, so a killed or replaced container cannot freeze an
  operation until the original multi-hour TTL expires.

Config:

- `backend/config/pool_fill_import.json`

### Database Maintenance

Endpoints:

- `GET /database/stats`
- `POST /database/fills/compact-raw-json`
- `POST /database/fills/retention-cleanup`
- `POST /database/fills/ignored-cleanup`

Dashboard page:

- `/system?tab=database` for statistics
- `/system?tab=maintenance` for the cleanup tools

What it does:

- Shows table storage and per-index storage, scan counts, tuples read, tuples
  fetched, and primary or unique flags.
- Uses a fast fill summary by default so the dashboard does not scan all
  `wallet_fills` rows on every navigation. Add `exact_fill_stats=true` to
  `GET /database/stats` when exact fill counts and snapshot/realtime split are
  needed.
- Compacts old `wallet_fills.raw_json` payloads to the current configured field
  set used by new imports.
- Runs manual fill retention cleanup with dry-run by default.
- Retention cleanup deletes old unprotected `wallet_fills`,
  `source_trades`, and `source_trade_ignored_fills` rows in batches.
- Ignored-fill cleanup deletes raw close-only and pre-existing-position fills
  that are not needed to rebuild reconstructed source trades. It keeps
  unmatched close fills that may have closed a materialized source trade.
- Retention cleanup uses the shared wallet protection policy. It protects active
  and realtime-slot wallets, copy-enabled wallets, active paper allocations,
  open source, paper, or live positions, non-terminal trading orders, legacy
  open copy trades, and the configured number of top scored wallets.
- `live_copy_source_states` is audit state, not wallet-cleanup-owned research
  data. Its lifecycle foreign keys use `RESTRICT`, so cleanup cannot remove the
  source state or its fill-state history as part of wallet deletion.
- Deleting old source-trade materialization clears sync state for affected
  wallets, so the next scoring or wallet detail refresh rebuilds source trades
  from the retained fills.
- Cleanup does not run automatically from the worker.

Config:

- `backend/config/database.json`

### Manual Wallet Pruning

Endpoint:

- `POST /wallets/prune-all`

What it does:

- Runs all active cleanup rules in one operation.
- Every wallet rule archives instead of deleting. An archived wallet is
  disabled and leaves the pool, scoring, polling, and copy allocation, but keeps
  its reconstructed trades, score snapshots, and equity history, so it remains
  available for score backtests. Its raw fills age out through fill retention.
- Orphan-fill cleanup deletes stored fill data for addresses that are no longer
  present in the wallet pool.
- Zero-fill cleanup archives polled wallets with exactly zero stored fills.
- Stale-fill cleanup archives polled wallets that have stored fills, but whose
  latest fill is older than the configured inactivity window. Default is 30 days.
- Minimum closed-trades cleanup archives polled, scored wallets below 20
  reconstructed closed trades.
- Drawdown cleanup archives polled, scored wallets whose equity-curve drawdown
  is at or above the configured threshold, 50% by default.
- Low-score cleanup archives polled wallets whose reconstructed closed trade
  count is at least the configured minimum and whose final score matches the
  configured cutoff in `backend/config/prune.json`.
- Excludes every source covered by the shared protection policy, including
  copy-enabled, active, exit-only, active-allocation, open-position, and
  non-terminal-order sources. Orphan-fill cleanup applies the same protection
  even when the `watched_wallets` root row is already missing.
- Rechecks protection immediately before archiving. A newly protected source
  is skipped.
- Discovery treats an archived wallet as new again after 30 days
  (`promotion.readmit_archived_after_days`) and readmits it to the pool when it
  passes the quality checks. A wallet that fails them is checked again at most
  once per `promotion.readmit_recheck_hours`. Pruning no longer adds wallets to the discovery
  ignore list.
- Runs as a dry run by default and supports `dry_run=false` to archive.
- Returns totals, including archived wallets and deleted orphan fills, and
  per-rule results for review on the System page Maintenance tab.
- Shows backend proxy and validation error details in the dashboard if the
  manual prune request cannot run.
- Uses `SERVER_API_BASE_URL` as the only dashboard backend proxy upstream in
  production containers. Local development can fall back to the configured
  local backend URL.
- Applies `frontend/config/app.json` server API timeout to server-rendered
  dashboard backend fetches so slow endpoints fail quickly instead of blocking
  page navigation.
- Uses a shared `wallet_prune` job lock, so manual pruning and scheduled maintenance worker
  pruning cannot run concurrently.

Purpose:

- Keep the research pool focused on perp traders.
- Avoid managing several overlapping cleanup buttons for the same pruning pass.

### Stale-Fill Wallet Cleanup

Individual endpoint:

- `POST /wallets/prune-stale-fills`

Normal manual pruning runs this through `POST /wallets/prune-all`.

What it does:

- Archives polled wallets with at least one stored fill when
  `last_seen_fill_at` is at least the configured number of days old.
- Requires `last_polled_at` to confirm the inactivity window has elapsed after
  the latest known fill, so old unpolled wallets are not archived as stale.
- Default inactivity window is 30 days.
- Excludes copy-enabled, active, exit-only, never-polled, zero-fill, and every
  source protected by open exposure, active allocation, or in-flight execution.
- Runs as a dry run by default and supports `dry_run=false` to archive.

Config:

- `backend/config/prune.json`
- `wallet_prune_stale_fill_days`

Purpose:

- Keep the pool focused on currently active wallets.
- Reduce stored fill volume from wallets that stopped trading recently.

### Current Drawdown Wallet Cleanup

Individual endpoint:

- `POST /wallets/prune-current-drawdown`

Normal manual pruning does not run this rule. Current drawdown is handled by
wallet scoring and paper allocation filters in the regular workflow.

What it does:

- Fetches live Hyperliquid `clearinghouseState` for enabled pool wallets across
  default perp and known perp dex prefixes from stored fills, then checks
  `userAbstraction`.
- Archives wallets whose total open perp unrealized loss is at least the
  configured share of account value. Unified wallets use unified USDC from
  `spotClearinghouseState`; standard wallets use perps account value. Default
  threshold is `0.80`, meaning unrealized PnL is `<= -80%` of account value.
- Excludes copy-enabled, active, and exit-only wallets from cleanup candidates.
- Runs as a dry run by default and supports `dry_run=false` to archive.
- Reports Hyperliquid fetch errors per wallet and never archives wallets whose
  current state could not be fetched.

Config:

- `wallet_prune_unrealized_loss_ratio`
- `wallet_prune_current_state_concurrency`

Purpose:

- Remove wallets carrying severe current open-position losses.
- Avoid promoting leaderboard accounts whose recent ranking is driven by realized
  history while their live account state is currently distressed.

### Drawdown Cleanup

Normal manual pruning runs this through `POST /wallets/prune-all`.

What it does:

- Uses stored `wallet_scores.max_drawdown_pct`, the peak-to-trough drawdown of
  the wallet's 30 day equity curve including unrealized PnL.
- Archives polled, scored wallets whose equity drawdown is at least the
  configured threshold. Default is `0.50`, meaning `>= 50%`. Wallets without
  equity history are not matched.
- Excludes copy-enabled, active, exit-only, never-polled, and unscored wallets.
- Runs as a dry run by default and supports `dry_run=false` to archive.

Config:

- `backend/config/prune.json` (`rules.max_drawdown.max_equity_drawdown_pct`)
- `wallet_prune_max_drawdown_pct`

Purpose:

- Remove wallets whose equity curve shows unacceptable drawdown, including
  losses they are still sitting on.

### Low-Score Cleanup

Individual endpoint:

- `POST /wallets/prune-low-score`

Normal manual pruning runs this through `POST /wallets/prune-all`.

What it does:

- Finds polled wallets with a stored final score and a reconstructed closed
  trade count at or above the configured minimum.
- Compares final score with the configured threshold using `lt`, `lte`, `gt`,
  or `gte`. The default is `lt`, so the default rule prunes wallets with at
  least 40 closed trades and score below 55. The cutoff sits just above the
  copy minimum of 50: pruning clears the bottom of the pool and the copy
  ranking picks the top. A cutoff near the top of the reachable score range
  archives almost every wallet once it has enough trades to be judged.
- Excludes copy-enabled, active, exit-only, and never-polled wallets.
- Runs as a dry run by default and supports `dry_run=false` to archive.

Config:

- `backend/config/prune.json`
- `wallet_prune_low_score_min_closed_trades`
- `wallet_prune_low_score_threshold`
- `wallet_prune_low_score_operator`

Purpose:

- Remove evaluated wallets that still score below the configured cutoff after
  enough reconstructed closed trades.
- Keep unpolled wallets in the pool until they have been evaluated.

### Source Trade Reconstruction

Endpoint:

- `GET /wallets/{address}/source-trades`

What it does:

- Reconstructs source perp trades from imported fills.
- Shows closed and currently open reconstructed source trades.
- Defaults to all materialized history for the wallet. Callers can pass `days`
  to inspect a bounded window.
- Wallet score values on the same page remain score-window metrics, while the
  source-trade table and summary default to all available wallet history.
- Score-window realized PnL and Profitability include realized partial closes
  from still-open source trades. Win rate and closed-trade count still only
  count fully closed reconstructed trades.
- Displays entry price, exit price, size, notional, realized PnL, fees, net PnL,
  duration, and entry/close fill counts.
- Reports ignored close-only fills and adds to positions that already existed before the observed window.

Purpose:

- Inspect the actual trades behind a wallet score.
- Separate copyable trades from historical close-only PnL.

### Wallet Current State

Endpoint:

- `GET /wallets/{address}/stats`

What it does:

- Queries Hyperliquid `perpDexs`, then fetches `clearinghouseState` for default
  perp plus each known perp dex so wallets with HIP-3 positions are shown
  correctly.
- Aggregates perp equity, margin, open positions, reconstructed position open
  times when available, and unrealized PnL across those venues. Spot balances
  are shown separately. If `userAbstraction` reports a unified wallet, account
  value uses unified USDC from `spotClearinghouseState` while perp equity
  remains the raw perps-only value.
- Open perp position rows are enriched from open reconstructed source trades
  with realized PnL, net PnL, add fill count, reduce fill count, and
  liquidation fill count when available.
- Shows current unrealized drawdown as the current open perp loss divided by
  account value. This is separate from realized score drawdown.
- For isolated HIP-3 positions, Hyperliquid `marginSummary.accountValue` can be
  isolated position equity and move together with `totalMarginUsed`. It is not
  a stable wallet cash balance.
- Fetches `spotClearinghouseState` for spot token balances and entry notional exposure.
- Syncs open perp positions into `wallet_positions` only when every requested
  perp state fetch succeeds.
- Stores Hyperliquid open position value in `wallet_positions.position_value_usd`.
- Keeps current state separate from historical realized PnL based on fills.

### Fill Browsing

Endpoint:

- `GET /wallets/{address}/fills`
- `GET /wallets/{address}/stats`
- `GET /wallets/{address}/copy-trades`

Dashboard page:

- `/wallets/[address]`

What it does:

- Shows wallet-level statistics.
- Shows the wallet's current rank in the scored wallet pool, a link to the
  Hyperliquid explorer, and whether the wallet is copied right now.
- Explains the score: each component with what it measures, active penalty
  sources, sample and drawdown caps, and risk signals. A dialog lists every
  scoring input with its value, weight, and contribution.
- Shows total fills, notional, PnL, fees, win rate, latency, and realtime/snapshot split.
- Shows 24h, 7d, 30d, 60D score-window, and all-time performance windows from
  reconstructed source trades. Close-only and pre-existing-position fills are
  excluded from these performance windows.
- Shows top traded coins.
- Shows reconstructed source trades for the wallet, 30 per page.
- Shows copy trades associated with the source wallet when paper/live trades exist.
- Shows recent imported fills for a specific wallet.
- Displays time, coin, side, price, size, PnL, and fee.

### Realtime Fill Monitor

Worker:

- Runs automatically inside the backend when `worker_run_in_api_process` is `true`.
- Can run as `python -m app.workers.monitor_worker` when the in-API worker is disabled.
- Docker Compose runs separate `trading-worker` and `maintenance-worker`
  services and disables the in-API worker through `WORKER_RUN_IN_API_PROCESS=false`.
- `WORKER_ROLE=trading` starts realtime monitoring, copy execution, copy
  recovery, and live reconciliation.
- `WORKER_ROLE=maintenance` starts discovery, pool reimport, scoring, and pruning only.
- Acquires renewable `trading` and `maintenance` capability leases in Postgres.
  A duplicate runtime cannot start the same capability. Renewal attempts have a
  deadline shorter than the TTL. A timeout or lost lease sets the shared runtime
  stop signal before canceling the owner task.
- Supervises every named long-running loop and restarts unexpected exits after
  `worker_loop_restart_delay_seconds`.
- Trading-worker startup recovery runs in the background and prioritizes live
  copy before paper copy so realtime subscriptions can start promptly.
- Each worker writes its instance id, capabilities, loop status, restart count,
  last progress, and realtime queue health to Postgres. `/ops` distinguishes a
  fresh process from a healthy set of loops.

What it does:

- Opens a Hyperliquid WebSocket connection.
- Subscribes to `userFills` for up to `max_realtime_wallets`.
- Uses paper allocation refresh as the source of truth for realtime
  subscriptions, for paper and live alike. The copy candidates get the slots
  first and retained sources with open paper or live copies take the rest.
  Retained sources without a slot are followed by the exit watcher instead.
- Persists the desired wallets and the subset confirmed by Hyperliquid
  `subscriptionResponse` messages. Records accumulated monitored time in
  `wallet_monitoring_stats` only for the confirmed subset, with capped snapshot
  gaps to avoid overcounting worker downtime.
- Checks the desired realtime subscription list every
  `realtime_subscription_refresh_seconds`. A changed list is applied on the open
  connection with `unsubscribe` and `subscribe` messages, so the wallets that
  stay keep their subscription and lose no fills. The worker reconnects only
  when a requested wallet was not acknowledged within one refresh interval, and
  logs WebSocket `error` channel messages as warnings.
- Processes initial snapshot messages safely.
- Catches up on fills missed while the worker was stopped or disconnected.
  A `userFills` snapshot holds only the wallet's newest fills, so before
  snapshot recovery runs, the worker compares the snapshot's oldest fill with
  the wallet's `last_polled_at`, the time until which its stored history is
  complete. When the snapshot reaches back past it, nothing is missing and
  `last_polled_at` moves to the snapshot time without a request. Otherwise
  the missing stretch, from `last_polled_at` minus
  `pool_fill_import_overlap_seconds`, is imported through `userFillsByTime`
  with the pool import's page budget and background request priority. Exits
  and reductions made during the downtime are then replayed by recovery, while
  entries older than the entry age window are still skipped. A failed request
  returns the snapshot to the durable inbox for retry. When the page budget
  cannot reach the oldest missed fill, a `fill_catch_up` warning names the
  wallet and `python -m app.cli.repair_fill_gaps` fetches the rest. Never
  polled wallets are left to their first pool import.
- Realtime fills update `last_seen_fill_at` but never `last_polled_at`, because
  a WebSocket stream cannot prove that no fill is missing. Only a complete
  REST read or a snapshot that overlaps the stored history moves it.
- Stores realtime fills in Postgres with the same dedupe logic as historical import.
- Commits each realtime fill batch and a matching execution payload to
  `realtime_execution_inbox` in one transaction. The bounded in-process queue is
  a wakeup accelerator, not the source of truth.
- Keeps every valid non-snapshot WebSocket fill in the paper execution payload
  even when polling inserted the same wallet fill first. Presentation events
  still publish only newly inserted rows. The same transaction also inserts one
  unique `live_copy_work` row for live execution.
- Claims paper inbox rows in stable creation order and live work in canonical
  per-source order. Failed work returns to pending with bounded backoff, stale
  claims are recoverable after a worker crash, and successful rows are deleted.
- Claims fresh live entry parts only in the normal execution pass. The
  pre-barrier pass claims only entries that are already stale and need a
  terminal no-order decision, so fresh work cannot defer itself as
  `processing` before execution starts.
- Stops WebSocket intake before the execution consumer exits. The consumer
  drains currently claimable inbox work for `worker_shutdown_drain_seconds` and
  returns interrupted claims to pending state.
- Publishes system and fill events to a capped Redis Stream through a best-effort
  boundary after the corresponding durable execution path. Redis failure or
  latency cannot make an entry stale before execution or block the next durable
  item without bound.
- Runs scoring and prune after pool import only when new fills were persisted,
  and runs prune only when the dependent scoring run succeeded.
- Sends a WebSocket ping after 30 seconds of silence and reconnects when
  nothing arrives within 10 seconds after the ping, so a half-open connection
  cannot silently stop fill intake.

Execution latency:

- Both execution consumers share one pooled, execution-priority Hyperliquid
  info client and one live trading client per trading worker.
- Execution reuses the allocation snapshot from the latest realtime refresh
  while it is younger than two subscription refreshes.
- Live-copy work skips lane synchronization while the active source set and the
  account lifecycle signature are unchanged.
- Pure entries on coins the source already holds reuse source account state
  younger than `trading_copy_source_state_cache_max_age_seconds` (15 seconds).
  Exits, flips, and new coins always read fresh state. The account mode and
  the market metadata are shared for the same time. The
  `source-state-warmup` loop refreshes active sources with open positions every
  `trading_copy_source_state_refresh_seconds` (5 seconds) at background
  priority. Setting the cache age to 0 disables the cache and the warm-up loop.
- The live trading client reuses the SDK exchange per account and skips
  leverage updates that match the last applied value from the past 10 minutes.
  A market missing from cached metadata reloads it once before rejecting.
- A weight-based info rate limiter follows Hyperliquid's documented request
  weights. The API process and both workers share one budget of 1,100 per
  minute in Redis, so maintenance work can use what copy execution does not
  need. Background work such as recovery, reconciliation, warm-up, and imports
  must leave 60 for copy execution, which always goes first. Without Redis each
  process falls back to its own 550 per minute.

Purpose:

- Active wallet monitoring.
- Realtime paper copy.
- Live copy when explicit live execution flags are enabled.
- Open position management through recovery and reconciliation.

### Paper Copytrading

Endpoint:

- `GET /paper-trading`
- `GET /paper-trading/accounts/{account_key}/performance`
- `POST /paper-trading/accounts`
- `POST /paper-trading/accounts/{account_key}/start`
- `POST /paper-trading/accounts/{account_key}/stop`
- `POST /paper-trading/accounts/{account_key}/close-all-and-stop`
- `POST /paper-trading/accounts/{account_key}/reset`
- `POST /paper-trading/positions/{position_id}/close`
- `POST /paper-trading/sources/{source_wallet}/close`

Query parameters of `GET /paper-trading`:

- `view` defaults to `full`, with history for every account. `overview`
  keeps account valuations, policy, recovery and subscription status. It
  returns empty allocations, positions, wallet performance and fill lists.
  `research` keeps all balances, positions and allocations and limits
  executions and wallet performance to one account.
- `account` selects the detail account in `research`. Missing or unknown
  keys fall back to the first non-archived account by key. The response
  identifies it with `detailAccountKey`, which is null for other views
  and when there are no accounts.
- `recent_fill_limit`, default 100, max 1000, applied per paper account
- `include_market_prices`, default true
- `refresh_allocations`, default false

Query parameters of the performance endpoint:

- `closed_trade_limit`, default 200, max 1000: how many of the newest round
  trips are listed. The statistics always cover every round trip since the
  last balance reset.

Dashboard page:

- `/research` (Forskning)

What it does:

- Stores paper accounts in Postgres. New dashboard-created paper accounts start
  with trading disabled and must be started manually.
- Keeps shared copy policy in `backend/config/trading.json`, including source
  ranking, allocation, min-order, price drift, and live mid-price cache settings.
- Keeps `backend/config/paper_trading.json` focused on paper-only simulation
  settings. It no longer seeds default accounts.
- Builds allocations from the top `trading_copy_top_wallet_count` positive wallet
  scores in the enabled wallet pool, 10 by default.
- When current drawdown scoring is enabled, allocation only uses wallets whose
  latest score has `current_drawdown_status = "ok"`.
- With the same check on, a wallet whose account mode cannot be copied, such as
  portfolio margin, is no copy source either, so it takes no place from a wallet
  that can. Scoring reads the mode again after
  `risk.current_drawdown.user_abstraction_refresh_hours`, 24 by default, so a wallet
  that changes its mode comes back by itself. A mode that has not been read yet does
  not shut a wallet out: the entry check below decides. A retained source with such a
  mode shows the reason `source_account_mode_unsupported`, and its exits are followed.
- Wallets scoring below `trading_copy_min_source_score` are never copy sources.
  A retained source below it shows the reason `score_below_copy_minimum`.
- A wallet that is an active copy source keeps its place while it ranks within
  the best `trading_copy_source_retain_rank` eligible wallets. The places it
  leaves go to the best ranked other wallets, which always come from the top
  `trading_copy_top_wallet_count`.
- Verifies the source account mode and the market's collateral on every
  entry batch, from a read at most 15 seconds old. Standard accounts use per-DEX perp equity. Unified accounts
  use a verified USDC balance. Unknown modes, portfolio margin, non-USDC
  markets and missing balances block increases. Exits can still proceed.
- Prices a coin on a builder dex only from that dex, never from a main dex
  market with the same symbol.
- Copies a source liquidation or auto-deleveraging fill as a close.
- Gives the realtime slots to the copy candidates first, for paper and live
  alike. Retained sources, which only hold open paper or live copies or
  unresolved live exits, take the slots that remain, best pool rank first. A
  retained source keeps its copies reduce only until they are closed, even if
  it falls out of the top 10.
- Follows a retained source without a slot with the exit watcher: about every
  5 seconds (`trading_copy_exit_watch_seconds`) it reads the source positions
  behind the copied markets. When one shrinks, closes, or flips, the worker imports the
  source's fills over REST and runs paper and live copy recovery for it, so the
  copies follow the exit within seconds instead of at the next pool import.
  If the fill behind a reduced position is not out yet, the watcher fetches
  again on the next passes, up to three times, before it logs a warning and
  leaves the fill to the pool import. If the realtime slots are overdue,
  because the realtime loop is stalled, the watcher follows every source with
  open copies instead of pausing, and says so in the log and the event feed.
  The watcher uses at most a quarter of the info request budget
  (`trading_copy_exit_watch_max_budget_share`): with the default budget that
  covers 11 source and dex pairs every 5 seconds, and with more pairs every
  pass waits longer, for example about 17 seconds for 40 pairs.
  These sources show the monitor status Exit watch, and the Copy Sources
  header counts them.
- Top candidates without a slot are marked as waiting and cannot open new copy
  positions until a realtime slot is available. Since candidates come first,
  this only happens when there are more candidates than slots.
- Splits the allocation budget (`trading_copy_max_total_allocation_pct`, 100% by
  default) equally between the copied sources, so ten sources get 10% each. The
  budget may exceed 100% because the exposure caps, not the allocations, bound
  the total size; it may not exceed `trading_copy_max_total_exposure_multiple`.
- Converts new non-snapshot realtime source fills into simulated paper fills.
- Applies the same entry and exit rules as live copy through the shared
  `copy_decision` module, so a paper result shows what the live rules would
  have done with the same fill. Where live still differs, the parity registry
  says so (see Live-Ready Trading Foundation).
- Tags every paper fill and paper account with the app version and the copy
  policy that decided it. The policy is a 12 character fingerprint of
  `COPY_ENGINE_VERSION` and the settings that change a copy decision
  (`copy_policy.COPY_POLICY_SETTING_NAMES`). The scoring rules are part of
  it, since the score picks the sources and sizes their allocations; how
  often and how fast scoring runs is not. A changed scoring rule starts a new
  policy at once, while the scores follow at the next scoring run. The trading
  worker records each policy it runs in `copy_policies` with
  its settings and the first app version that ran it, and moves an account's
  `policy_started_at` only when the fingerprint changes, so a new deploy with
  the same rules keeps the policy.
- Splits the performance since the balance reset by policy: the performance
  endpoint returns `policySegments` with fills, copied fills, net realized PnL,
  the app versions, and the settings that differ from the current policy
  (`engine_version` for a code change, `new_settings` once for all settings
  the earlier policy did not record yet), and
  sets `policyMixed` when earlier policies contributed. The account page then
  warns that the results mix copy policies, and Account details shows the
  current policy, when it started, the app version, and the results by policy.
  A balance reset starts a clean measurement.
- Runs paper experiments. A paper account created on the dashboard can change
  named copy rules on purpose (`experiment` in `POST /paper-trading/accounts`),
  so a variant runs next to the live rules against the same sources. The rules
  are fixed for the account's lifetime and stored in
  `paper_trading_accounts.experiment_rules`; an account without them follows
  the live rules. An experiment's key and label start with `experiment_` and
  Experiment, every account list badges it, and the account page and the
  Analytics page open with a warning that its results are no forecast for
  live. The rules:
  - `share_cross_market` lets multiple sources hold the same side in cross
    margin. The earliest owner sets leverage. Every source keeps its own
    position and PnL. Enable this rule explicitly at account creation.
  - `wait_for_minimum` waits for consecutive opening fills from a flat
    source position until the proportional copy covers the buffered minimum
    and lot size. The next fill must still pass drift, age and capacity
    checks. A reduction, new direction, loss of eligibility, account stop
    or expiry ends the sequence. This cannot be combined with late joining.
    The [rounding study](development.md#rounding-study) compares the rule
    with a fresh control and reports delayed and unfilled openings,
    excess notional, net return and drawdown.
  - `join_preexisting_on_add`: an add to a position the source held before it
    was copied, which the live rules skip as `preexisting_source_position`,
    opens a copy sized by the add alone and rounded like an add. Later adds of
    that copy copy their own fill only, so the part the source held before is
    never copied. The position shows that it joined late.
  - `retained_source_max_hold_hours`, 0.25 to 720: once a source is reduce
    only, kept only to close its copies, the paper risk loop marks the
    experiment's copies and attempts a market exit when the limit has
    passed (fill id `time-limit:`, price source `time_limit_live_mid`). A
    source that is copied again clears the mark, and a close without a price
    waits for the next pass. The position shows when the limit closes it,
    closed trades carry a Time limit flag, and Analytics counts these closes
    apart from copied exits. The [retained risk study](development.md#retained-risk-study)
    measures 24 and 72 hour limits in separate pairs with fresh controls.
  - `min_source_hold_hours`, 0.1 to 168: copies open and grow only while the
    source's typical holding time (see [scoring](#scoring)) is at least
    this long. Other entries are skipped as `source_hold_below_minimum`, also
    while the time is unknown. Exits always follow. A skipped source keeps its
    place, because every account shares the same sources, so the account
    holds more cash instead of a replacement. Try a limit on stored history
    first with the [strategy replay](development.md#strategy-replay).
  - Every fill a rule makes names it in `raw_payload.paper.experimentRule`. The
    rules are part of the account's policy fingerprint as `experiment.`
    settings, so experiment fills never share a policy with the accounts on
    the live rules. They change neither the copy engine version nor the parity
    registry, which compares live with the accounts on the live rules.
  - An experiment's open copies keep their source watched like any other
    copy, so the source can stay retained, with its exit watch and its
    blocked entries recorded for the other accounts, as long as the
    experiment holds a copy of it.
- Sizes entries against a target position: allocation divided by source perp
  equity, times the source position right after the fill. The source position
  comes from the fill's `startPosition` plus its size. Orders are still placed
  at the source fill, so entry prices stay close to the source, but each entry
  only buys the gap between the target and the current copied position.
- By default a small opening rounds up to the order minimum. An add needs
  at least the configured fraction of the minimum (half by default).
  Paper and live normalize lots and prices, include the live minimum buffer
  and check capacity again. A coarse lot can exceed the nominal minimum.
  The fill's `tradeIntent.sizing` records target, submitted or simulated
  order value, filled value, excess and estimated margin share.
- Caps notional exposure, not margin, with four rooms, and the smallest room
  decides: one source may reach at most
  `trading_copy_max_source_exposure_multiple` times its allocation (3x), the
  account at most `trading_copy_max_total_exposure_multiple` times its equity
  (3x), the account's net exposure in the entry's direction, long minus short,
  at most `trading_copy_max_net_exposure_multiple` times its equity (1.5x), and
  one coin across all sources at most `trading_copy_max_coin_exposure_multiple`
  times its equity (0.5x). An entry against the account's lean lowers the net
  exposure, so the net cap gives it more room. Sources running higher leverage
  are copied with a smaller size. An opening that only partly fits is trimmed
  to the remaining room when that room still holds a minimum order. The caps
  limit entries only; exits are never capped.
- Values equity and exposure at mark, as the exchange values a live account:
  paper equity for sizing is cash plus unrealized PnL at the mark price, and
  each open position counts its size times the mark, or its stored notional
  when no mark is available.
- Exits stay proportional: when the source closes a share of its position, the
  same share of the copied position is closed in the same moment, and a final
  source close closes the copied position fully.
- Skips adds without a source `startPosition` (`source_position_unknown`)
  instead of guessing the target.
- Requires valid source perp equity for opens and adds, but not for exits. Close,
  reduce, and flip-close parts are still processed against existing paper
  positions if Hyperliquid reports zero or unavailable source equity after the
  source position is already closed.
- Stores the source perp equity snapshot for each paper fill in
  `paper_copy_fills.source_perp_equity_usd`.
- Reads standard equity from `clearinghouseState` and unified USDC from
  `spotClearinghouseState`. Only a single matching token 0 USDC total is
  accepted for unified sources.
- Fetches `clearinghouseState` per perp dex when fills use prefixed coins such
  as `dex:COIN`, so perp equity, leverage, and open positions are read from
  the matching perp venue.
- Isolated HIP-3 perp equity can equal isolated margin used. In that case an
  all-in isolated source position maps to a large target, and the source
  exposure cap limits the copied size.
- Reads source per-coin leverage from Hyperliquid `clearinghouseState` and uses
  it for paper margin accounting. Missing margin mode and missing or
  invalid leverage block increases. Existing positions can still close.
- Resolves common Hyperliquid coin aliases for live mids and leverage, including
  matching `dex:COIN` fills against `COIN` market keys when the exact key is not
  present.
- Never rounds an order up past an exposure cap. The default minimum order is
  10 USD to match Hyperliquid's live perp minimum order value. Rounded-up fills
  record the unrounded and adjusted notional as min-order adjustment markers.
- Skips new opens or adds when the durable first observation is more than
  `trading_copy_max_entry_age_seconds` after the source timestamp. This prevents
  late snapshot or recovery entries from opening exposure. A separate
  source-to-decision deadline covers queueing, retries and pricing.
  Expiry skips the opening or add. Reductions and closes bypass both gates.
  The default admission window is 20 seconds. Paper and live read the same
  first observation, the stored `wallet_fills.received_at`; paper skips a late
  entry as `source_fill_too_old` and one without a stored observation as
  `source_fill_first_observation_missing`.
  Older close and reduce fills can still be processed to catch up existing
  exposure. Live copy stores stale entries as terminal per-fill dispositions
  with separate source, observation, and decision timestamps.
- Copies a source's entries only from when the account began copying it: the
  later of the account's last start and the source's selection as an active
  copy source. The source must have traded, and the fill must have been first
  stored, at or after that moment, by the shared `entry_follows_activation`
  rule. A live account takes the moment from its lane
  (`LiveCopySourceState.activated_at`), a paper account from
  `paper_trading_accounts.copy_started_at`, set when the account is created
  and on every start, and `watched_wallets.copy_eligibility_started_at`. So a
  new account, or one started again after a stop, begins flat: recovery
  replays the stored fills of a source for every account, and without this
  rule a fill stored on time days ago would open at today's price. Earlier
  fills leave no decision and no record on the account. A copy the account
  held when the source traded is still followed through such a fill: its
  exits and same-side adds are copied, the new side of a flip is not.
- Queues each live source fill once in the durable `live_copy_work` table.
  Realtime ingestion and all recovery origins use the same unique work item,
  so periodic recovery cannot independently race realtime execution for a fresh
  entry. Claims and retries survive worker restarts.
- Commits the work claim before source-account, price, or exchange network I/O.
  Full account reconciliation runs in its dedicated loop instead of blocking
  the pre-entry critical path. Existing reconciliation completeness and
  snapshot-age gates remain authoritative.
- Shows truthful source-to-ingest, queue, preparation, processing, and total
  decision latency from explicit wall-clock timestamps. Decision age no longer
  depends on a PostgreSQL transaction timestamp.
- Charges the fee of each market on opens, closes, and liquidations. The
  configured paper fee rate (default 0.045%) is Hyperliquid's base perp taker
  fee, since paper fills model immediate taker-style execution. Validator
  perps charge it as is. A HIP-3 market charges `max(1, scale) + scale` times
  it, where the scale is the market's deployer fee scale, and a tenth of that
  in growth mode. Paper reads both per market from the `meta` of each HIP-3
  perp dex, refreshes them every hour, retries a failed read after a minute
  with the last terms kept, and charges the base rate for a HIP-3 market whose
  terms were never read, with a warning in the log. Most `xyz` markets are in
  growth mode with scale 1, so they cost 0.009%.
- Starts `paper_copy_latency_ms` immediately while source account state is
  fetched in parallel, then prices paper execution.
- Uses live Hyperliquid mids after latency when `trading_copy_use_live_mid_price`
  is enabled. This is enabled in the default shared trading config.
- Uses the trading worker's WebSocket `allMids` cache before HTTP when
  `trading_copy_market_price_cache_enabled` is enabled. The default stale window
  is 2 seconds.
- Falls back to HTTP `allMids`, then dex-specific `allMids`, then Hyperliquid
  `metaAndAssetCtxs`, for missing or stale cache prices.
- Paper uses the same IOC model for copied orders, manual exits, risk stops
  and recovery. Each simulation account spends displayed volume only once
  per side, market and exchange timestamp. Execution uses the average price
  weighted by filled size within `live_trading_limit_slippage_bps`.
  Unavailable or stale books cause `paper_book_unavailable`. No match inside
  the limit causes `paper_ioc_unfilled`. Only explicitly disabling
  `paper_copy_order_book_fills` selects fixed adverse slippage.
- A partial exit leaves inventory open. Recovery retries only the outstanding
  reduction. The opposite side of a flip stays blocked until flat. A dashboard
  close can return HTTP 409 after committing partial fills. Pending manual
  closes continue automatically and block adds. A hard stop continues through
  an equity rebound and prevents restarting the account before it is flat.
- The paper summary reports pending exits, oldest request, orders affected by
  depleted depth and cumulative milliseconds without usable books across
  account markets. Each gap runs from a failed book check until the next
  successful check. An idle market may therefore retain a warning.
- Skips paper and live entries when adverse observed price movement is more
  than `trading_copy_max_price_drift_bps` from the source fill price. The
  default limit is 30 bps. Favorable drift in the execution direction is
  allowed and recorded as 0 bps. Exits in both engines bypass the drift guard
  so adverse price movement cannot strand copied exposure.
- Copies the source's cross or isolated margin mode to the paper position.
- Uses fresh mark prices for open inventory and checks limits before
  increasing exposure and on every risk pass. Stale or missing marks and
  missing margin tiers block increases. Attention shows the reason and age.
  Equity at mark, unrealized PnL and totals requiring incomplete prices
  appear unavailable. Reductions can still execute.
- Captures hourly funding by position size at the boundary, including
  positions later reduced or closed. The worker retries delayed rates.
  An oracle from the last 30 seconds before settlement estimates the
  funding price. Missing observations leave payments pending. Attention
  shows the count, oldest hour and missing oracle count. The account shows
  posted funding next to fees. Source loss includes attributed payments.
- Compares isolated and shared cross equity to tiered maintenance at mark.
  Forced exits consume the account's remaining depth in book mode.
  Partial executions reduce the position. The next check reassesses it.
- Applies the live account loss limits to paper accounts when
  `paper_copy_loss_limits_enabled` is enabled: 10% over a rolling 24 hours, 20%
  over 7 days, and 25% drawdown from the peak, measured at each valid mark check.
  Chart retention follows `paper_copy_equity_snapshot_seconds`. A breach of the 7 day or
  drawdown limit makes the paper account exit-only until it is started again
  or reset. A breach of the 24 hour limit pauses new entries, shown as Entries
  paused, and lifts by itself on the entry gate or the next valid risk pass once the
  loss is back inside the limit. A start restarts only the limits that are
  breached. New entries from a source that has lost more than the
  per-source limit over 7 days are skipped as `source_loss_limit`.
- Shows paper net realized PnL like live: realized PnL minus fees plus funding.
  Total PnL adds current unrealized PnL.
- Shows source price, live mid, adverse drift bps, the per-fill drift limit,
  and min-order adjustment markers in Recent Fills when execution details are
  available.
- Shows entry execution delay on open paper position rows. The delay is measured
  from the source timestamp to simulated execution when recorded. Open
  live position rows show the same source-to-open delay when a matching live
  fill and source wallet fill are available.
- Shows marked equity, margin usage, gross notional headroom and pending
  manual closes. Paper API equity and allocation budgets use cash plus
  unrealized PnL at available marks. With incomplete marks the API leaves
  these values null. The dashboard can still display older cash-based
  responses that lack the `valuationBasis` field.
- The performance response includes a sampled attribution report with
  time, coverage gaps, return since policy switch, exposure, cash
  reconciliation, turnover and execution coverage. The most recent 96
  observations retain missing values. The marked report can lag live
  quotes. Its sampling time appears on the account page.
- Tracks open paper positions by account, source wallet, and coin.
- Keeps stored paper position notional and margin as simulated entry exposure.
  Adds increase stored margin by the new fill margin, and partial closes reduce
  stored margin proportionally. Current notional at the mark price is
  calculated separately, for unrealized PnL and for the exposure caps.
- Computes live mark price, current notional, unrealized PnL, and ROE for open
  paper positions in the paper summary API when Hyperliquid market data is
  available.
- Aggregates paper PnL per account and source wallet, counting only fills and
  funding after the account's last balance reset
  (`paper_trading_accounts.balance_reset_at`). Each row has gross realized
  PnL, fees, funding, and net realized PnL, so the rows of an account add up to
  its net realized PnL. The realtime feed is shared by every paper account, so
  a followed source and its follow time appear in each of them.
- Sorts wallet PnL history by net realized PnL descending, with total PnL and
  pool rank as tie-breakers.
- Returns per-account performance from
  `GET /paper-trading/accounts/{account_key}/performance`: the
  marked-to-market equity curve from `paper_account_equity_snapshots`, with
  the long and short exposure at mark and the BTC mark price of each snapshot
  (null in snapshots taken before they were recorded), the largest equity
  drawdown in those snapshots, the stored peak equity, and closed trade
  statistics. Long curves are reduced to about 600 points that
  keep the low and high of every bucket, so drops stay visible; the drawdown
  is measured on every snapshot. The dashboard refreshes it every 30 seconds
  and after account actions.
- Builds paper closed trades as round trips, like live: one row per position
  lifecycle from its `open` or `flip_open` fill, through adds and partial
  `reduce` fills, to the `close`, `flip_close`, or `liquidation` fill that
  leaves it flat. A round trip's net PnL is its realized PnL minus the fees of
  every fill plus the funding paid while it was open, and its entry and exit
  prices are size-weighted averages. Open positions and their partial closes
  count toward the account's realized PnL but not toward closed trades until
  the position is flat. Rows carry a liquidation flag when the source's closing
  fill had a Hyperliquid liquidation marker.
- Supports manual paper-position closes from the dashboard. Manual closes price
  from the current simulated market price, apply configured adverse slippage and
  fee, update the paper account, delete the open paper position, and record a
  normal `close` row in `paper_copy_fills`.
- Supports manual source-wide closes from Copy Sources. This closes all open
  paper positions for the selected source wallet across paper accounts with the
  same manual close execution model.
- Uses source `startPosition` to reduce or close paper positions proportionally.
- Splits source flip fills into a close part and an open part when the source
  payload provides enough information.
- Orders paper-copy processing for same-timestamp fills with close and
  flip-close fills first by descending source `startPosition`, so large source
  exits split across many fills reduce paper positions in a stable order.
- Persists paper accounts, positions, allocations, and copied fill IDs in
  Postgres so Docker restarts do not reset paper trading state.
- Runs paper-copy recovery on trading-worker start, WebSocket snapshots, and the
  configured periodic recovery interval. Snapshot recovery runs after the
  missed fills of the downtime are imported, so it replays them too.
  Recovery rotates through active sources, open exposure and unfinished
  pages. A source cursor survives restarts and notices late inserts and
  corrections. Pending exits keep their original position identity. Recovery
  checks the configured maximum entry age again before opening exposure.
- Journals paper fees, funding and realized movements in the transaction
  that records the execution. A cash discrepancy over one cent blocks new
  exposure on that account. The dashboard shows cash alerts, pending exits
  and replay failures. Archive keeps history and reserves the key. Reset
  starts a new accounting epoch. Both require a stopped, flat account.
- Uses a `paper_copy_recovery` job lock so startup, snapshot, and periodic
  recovery cannot run over each other.
- Serializes paper-copy mutations per source wallet with a Postgres advisory
  transaction lock, so realtime processing, recovery reconciliation, and manual
  closes cannot update the same source exposure concurrently.
- Locks paper account rows before writing copied fills, so different source
  wallets cannot concurrently update the same paper account balance.
- Reserves a coin for one source per paper account. A different source sees
  `paper_market_reserved_by_other_source`, a policy block. If an account
  already has several copies on a market, all can reduce or close and
  increases wait until a single owner remains.
- Uses the higher of the copy and live minimums for partial exits. With
  book simulation enabled, both engines use the live limit slippage to
  decide when a partial exit is large enough. The account panel displays
  the order book offset in this mode and the simulated slippage in model mode.
- Recovery can retry earlier exit skip rows caused by unavailable source state
  or unavailable execution price, so a close is not permanently blocked by a
  transient paper-copy data issue.
- Recovery also compares open paper positions with the source wallet's live perp
  state, by the same rule as live. The first pass that finds the source without
  the same coin and side marks the position (`source_flat_observed_at`); once
  the source has stayed that way for the shared 60 second grace period
  (`copy_decision.SOURCE_FLAT_CLOSE_GRACE_SECONDS`), paper closes the position
  at the current simulated market price with normal fee and slippage. A close
  fill that arrives within the grace period closes it the normal way.
- Paper summary wallet performance includes monitored seconds, monitored hours,
  and realized and total PnL per monitored hour. Trading dashboard source and
  wallet-history rows show realized PnL per monitored hour beside duration.
- Live source performance and wallet history use all source-attributed live
  fills, not the recent activity limit and not paper PnL. Realized and total PnL
  per monitored hour are calculated from the exact PnL in the live row and the
  same wallet's accumulated monitored seconds. The displayed US$/h rate uses
  realized PnL.
- Retains allocation records for source wallets with open paper positions so
  reduce, close, and flip-close fills can continue after the source falls out
  of the current top 10.
- Retained sources outside the current top 10 are reduce only, as in live: they
  can reduce or close an existing matching paper position, but cannot add to
  it or open a new one. Adds are skipped with `retained_source_add_blocked` and
  new entries with `retained_source_new_position_blocked`.
- Restores any source with open paper positions into `watched_wallets` as a
  neutral `pool` row if it was removed earlier, so pool imports and realtime
  slot retention can continue until the paper exposure is closed without
  changing the wallet's pool tier to exit-only.
- Shows allocation pocket usage as current open paper margin divided by that
  account/source wallet pocket.
- Records skip rows when a fill cannot be copied safely, such as no matching
  paper position, missing source perp equity, preexisting source position,
  `target_position_reached`, `below_min_order_notional`,
  `source_exposure_cap_reached`, `total_exposure_cap_reached`,
  `net_exposure_cap_reached`, or `coin_exposure_cap_reached`.
- Publishes `paper_copy` events to the live feed when realtime fills are simulated.
- Open Forskning to create a paper account with standard rules or use
  New experiment to choose at least one changed rule. Both start stopped.
  Compare status, rules, starting balance, equity, PnL, return and open
  position count. Choose an account name for controls and history, or use
  Analytics on that row for a detailed breakdown. Accounts can have
  different periods and policies. Use paired studies for controlled tests.
- Study reports opens JSON output from the ranking, rounding and retained
  study report commands. Files stay in the current browser tab. Review
  differences in percentage points, coverage and rejection flags. A missing
  comparison stays unavailable. Collection and paired runs use the CLI.
- Trading offers live accounts only. Each page keeps a separate selected
  account and creation draft. An explicit `?account=<key>` takes precedence.
  An unavailable key never opens another account's controls. The visible
  page polls every four seconds. Forskning requests marks immediately
  when it opens with positions and loads details when the selection
  changes. It requests up to 250 recent executions for that account and
  polls its performance every 30 seconds. A slow read skips the next
  scheduled poll of the same kind. Switching accounts cancels old reads.
- Headline figures use the same PnL semantics for paper and live: net realized
  PnL is realized PnL minus fees plus signed funding, and total PnL adds current
  unrealized PnL. The strip shows equity, total PnL with return, net realized
  PnL with fees and funding, unrealized PnL, gross exposure with its share of
  equity and the net long or short lean, margin in use, win rate, and profit factor for paper accounts or the
  exchange sync state with a reconcile button for live accounts. Paper win
  rate and profit factor cover every round trip since the last balance reset. Paper return
  is measured on the starting balance; live return is the time-weighted return
  from the first verified baseline.
- Notices under the account header explain why an account does not take new
  entries: an exit-only loss limit, the 24 hour loss pause, an incomplete, failed, or stale exchange
  snapshot, live trading turned off on the server, or missing market prices.
- The performance panel of a paper account draws marked-to-market PnL or the
  drawdown from the equity peak over the last day, 7 days, 30 days, or all
  snapshots since the last reset, ending at the current live mark, and the net
  PnL per round trip for the last 25, 50, 100, or all listed trades. It shows
  closed net PnL, gross profit and loss, profit factor, expectancy, maximum
  and current equity drawdown in dollars and percent, the recovery factor
  (total PnL including open positions divided by the maximum drawdown),
  average win and loss, payoff ratio, best and worst trade, and the current
  streak. Snapshots are kept for 35 days, so the curve of an older account
  starts 35 days back.
- The PnL view of a paper account explains its curve. The curve is green
  above zero and red below it. A stepped line shows the net PnL of closed
  trades next to it, and the header splits the inspected moment into closed
  trades plus open positions, where open positions is equity PnL minus
  closed trades: the unrealized PnL of the positions open then, with the
  fees and funding they paid and the closed part of a partially closed
  position. The API lists the newest 200 closed trades, so for an account
  with more the stepped line starts at the oldest listed one, lifted by the
  net PnL of the trades before it. A dashed line follows the equity peak
  and the area between it and the curve is shaded while equity is below it.
  A dashed vertical line marks each move to another copy policy since the
  reset: an earlier policy at its first fill, the current one at its
  recorded start. A legend under the chart names the lines.
- The time based charts (PnL, drawdown, exposure) label the time axis with
  dates, or with the time of day over a range shorter than about a day,
  each with a faint grid line. A box at the pointer repeats the inspected
  values: the time, equity PnL, closed trades, open positions and the
  distance from the peak, or the drawdown in dollars and percent. The header
  shows the same values, so the arrow keys read them without a pointer.
- The Exposure view of a paper account draws the net exposure, long minus
  short as a share of equity, over the same time ranges, with BTC's price
  change since the first sample of the range in a panel below on the same
  time axis. A pointer or the arrow keys read both panels at one moment: the
  lean, the long and short notional, and the BTC price and change. The view
  starts at the first snapshot that recorded exposure.
- The performance panel of a live account draws the cumulative or per trade
  net PnL of the loaded closed trades. Its maximum drawdown and recovery
  factor come from the cumulative closed trade PnL. Every chart can be
  inspected with a pointer or the arrow keys.
- The risk panel shows long and short notional, gross exposure, exposure of
  equity, net exposure of equity (the lean, long or short), margin in use,
  average leverage, open PnL, and the largest markets.
  Account details, the paper copy rules, and the live safety limits are in a
  collapsible section at the bottom together with capital balances by scope.
- Open position rows show the market, side, leverage, source wallet, size,
  entry and mark price, value and margin, unrealized PnL with its percent,
  realized PnL with signed Hyperliquid funding, add and close fill counts, the
  opening time, and the copy delay. Live open position realized PnL is summed
  from the same close, reduce, and flip-close fills used by the position fill
  counts. Add counts include actual `add` fills only, not the initial open or
  the opening leg of a flip. Each row has a Close action: paper closes price
  from the current simulated market price, and live closes submit a reduce-only
  order and reconcile the account immediately. Paper positions without a market
  price cannot be closed by hand.
- Open positions sort by opening time ascending with deterministic identity
  tie-breakers. Mark-price and reconciliation updates do not reorder them.
- Copy source rows show the copy rank, pool rank and score, the realtime feed
  state, the source state with a one-sentence explanation, allocation used out
  of the source's share, open positions, realized PnL with open PnL, realized
  PnL per followed hour, total followed time, copied and skipped fills, and the
  last activity. Paper source PnL is net of fees and funding and counts only
  the selected account since its last balance reset; live source PnL is gross
  realized PnL. Paper sources have a Close all action that closes that
  source's positions in every paper account.
- The history panel has tabs for closed trades, executions, live copy
  decisions, source history, and live deposits and withdrawals. Lists show 25
  rows per page. Closed trades show size, average entry and exit price, value,
  the fees of every fill, funding, and net PnL with gross PnL below. When a
  paper account has more round trips than are listed, the tab counts all of
  them and the table says how many it shows.
- Paper source history shows net realized PnL with gross PnL, fees, and
  funding below, for the selected account since its last balance reset. Live
  source history shows gross realized PnL.
- Executions show every copied fill and every skipped source trade with the
  result, price, value, fee, realized PnL, and the reason in plain words, such
  as an adverse price drift or a raise to the minimum order. Live executions
  combine exchange fills with rejected and skipped orders.
- Live copy decisions are listed separately from executions. They distinguish
  decision-only and pre-submit skips from exchange rejects, status-unknown
  attempts, accepted orders, partial fills, and fills. The view labels
  prerequisite retries separately from exchange submissions and status lookups.
  Stale no-order decisions show the processing origin, source time, first
  observed time, ingest lag, total source-to-decision age, and processing lag when
  available. This timing makes ingest delay distinguishable from processing
  delay, and the no-order state confirms that no `TradingOrder` exists.
- Closed live trade history includes copied source trades and manual exchange
  position closes. If only an exchange close fill is available locally, the
  backend shows a close-only row and estimates the entry price from Hyperliquid
  realized PnL. Account reconciliation attributes unmatched exchange closes to
  a source wallet only when a unique open source position or the durable fill
  inventory proves the owner and covers the close size. It also repairs older
  unattributed rows from that inventory. Ambiguous rows stay labeled as
  unattributed exchange closes.
- Live recent fills and reconstructed closed trades include `isLiquidation`
  only from Hyperliquid's raw `liquidation` marker. The page renders a red
  Liquidated marker, a forced exchange liquidation result, and the source wallet
  link when attribution is proven.
- Copy source selection is shared across paper and live execution, but live
  accounts reserve realtime capacity only for open live exposure and current
  eligible candidates. Paper-only retained sources are excluded from live copy
  sources and continue through historical fill import and paper recovery.
  Live-only historical sources remain visible in the source history tab.
- The live deposits and withdrawals tab lists every automatically reconciled
  external deposit, withdrawal, and account-to-account transfer with signed
  amount, fee, timestamp, ledger identifier, inflow and outflow totals, and net
  external flow. It reloads whenever reconciliation advances
  `lastReconciledAt`. The live exchange sync figure includes a reconcile button
  that posts to `POST /trading/accounts/{account_key}/reconcile`. Operators can
  pass `lookback_minutes` to that endpoint to backfill older live fills when a
  previous reconciliation window missed exchange history.
- Forskning creates paper accounts and Trading creates live accounts. Paper accounts choose
  a USD starting balance. Live accounts choose a name, optional wallet address,
  and optional vault address. Empty wallet address fields use and save
  `HYPERLIQUID_WALLET_ADDRESS`. The internal live account key is generated from
  the wallet route, so changing the display name cannot create a duplicate
  account for the same route. New accounts start disabled and immediately
  reconcile the exchange wallet snapshot. Repeating live account creation for an
  existing wallet route returns the existing local account instead of creating a
  duplicate. The in-progress form is kept in browser session storage until it
  is submitted or cancelled. `/research?create=paper` opens the paper dialog.
- The account header can start, stop, or close all and stop trading for the
  selected account. Start trading enables new entries again; starting a live
  account asks for confirmation and is disabled while live trading is off on
  the server. A paper account that a loss limit made exit-only shows Resume
  trading next to Stop trading, and so does one inside the 24 hour loss pause:
  after a confirmation it takes new entries again and measures each breached
  limit from that moment. The exit-only notice names the
  rule in words, such as the loss limit over a rolling 24 hours. Stop trading
  disables new entries and adds for that account, but
  still lets reduce and exit fills manage existing positions. Close all and stop
  moves the account to exit-only, submits reduce-only closes, and disables the
  account only after reconciliation confirms no exchange positions remain.
  Exit-only live accounts offer Verify flat and disable. Other accounts are not
  disabled or closed. Paper close-all closes each position on its own, so one
  position without a price no longer keeps the others open; the error names
  the positions left open. When a live close-all returns before the exchange
  account is flat, the dashboard says how many positions are still open and
  that the worker keeps retrying.
- The Open positions panel has a Close all button that runs the same close all
  and stop action. On a running account it reads Close all and stop.
- The account menu can reset a paper balance, reconcile a live account, and
  delete or archive the account. Reset restores the starting balance and clears
  account-level realized PnL and fees without deleting copied fills. It
  requires a stopped account without open positions, records the reset time,
  and starts the account's statistics, source PnL, and closed trades from
  there. Fills before the reset stay stored but no longer count. Paper account deletion removes local
  positions, fills, allocations, and account history. Live accounts are
  archived with their history retained, only after they are disabled, and
  archiving does not close exchange positions.
- The summary API attaches wallet labels to paper allocation, position,
  wallet-history, and recent-fill rows, and the performance API to closed
  trades. The UI shows the label
  when available and falls back to the short address, with the full address on
  hover.
- Source rows show a realtime feed state and a source state. The feed state is
  Live only when Hyperliquid has acknowledged that wallet's active `userFills`
  subscription. Assigned sources are Connecting before confirmation and Offline
  when no current worker connection exists. Retained sources without a slot
  that the exit watcher follows show Exit watch; other sources without an
  assigned slot show No slot. `hasRealtimeSlot` remains allocation intent and
  `isRealtimeMonitored` is confirmed runtime truth. The source state is Trading,
  Reduce only, Entries paused, Ready, Waiting for slot, or Not copied.
- Live copy sources start from the worker's authoritative desired and confirmed
  realtime wallet sets. Those wallets remain visible even when no live account
  currently accepts entries. Allocation and open-position sources supplement
  that runtime set.
- A source with open exposure is Trading only while it has both a current
  realtime slot and permission to open new positions. Existing exposure without
  both conditions is `retained` internally and displayed as Reduce only. A
  slotted source without exposure is Entries paused when no account accepts
  entries and Ready when it is entry-ready.
- A source without a slot and without exposure on the shown account is Waiting
  for slot only while it is a copy candidate (`waiting_for_realtime_slot`). A
  source that is listed because another account still holds its positions is
  Not copied, with the reason it is not a copy source.
- Source rows display the pool rank from the wallet score, not the realtime
  monitor slot or retained-source order. Retained rows also explain the
  blocking reason, such as no longer in the top ranked wallets, a current
  drawdown, a stopped paper account, a cooldown, or a missing score.
- Copy sources sort by allocation-used percentage descending, followed by used
  USD, realized PnL, source state, pool rank, and wallet address for
  deterministic ties. Source history sorts by realized PnL descending, net of
  fees and funding when known, followed by total PnL, pool rank, and wallet
  address.
- The copy sources header derives its trading, live feed, connecting, offline,
  and waiting-for-slot counts from the same source rows the table shows.
  Historical monitoring duration and exchange-only display positions do not
  affect these counts.
- Source history rows show Followed now only while the source has a confirmed
  realtime subscription and Past source otherwise.
- Monitoring duration snapshots are persisted in the same transaction as each
  acknowledged realtime subscription-state transition. Wallets that are
  connecting or waiting for a slot do not accrue monitored time.

Config:

- `backend/config/trading.json`
- `trading_copy_top_wallet_count`, defaults to 10 sources
- `trading_copy_source_retain_rank`, the rank a copied source keeps its place
  to, defaults to 12 and must be at least the source count
- `trading_copy_min_source_score`, defaults to 50; 0 disables the floor
- `trading_copy_max_total_allocation_pct`, the budget split equally between the
  sources, defaults to 100 percent (10 percent per source)
- `trading_copy_max_source_exposure_multiple`, defaults to 3x the source allocation
- `trading_copy_max_total_exposure_multiple`, defaults to 3x account equity
- `trading_copy_max_net_exposure_multiple`, defaults to 1.5x account equity in
  the entry's direction
- `trading_copy_max_coin_exposure_multiple`, defaults to 0.5x account equity per
  coin
- `trading_copy_min_order_notional_usd`, defaults to 10 USD
- `trading_copy_min_order_round_up_ratio`, defaults to 0.5 (round to nearest)
- `trading_copy_max_entry_age_seconds`, defaults to 20 seconds
- `trading_copy_max_decision_age_seconds`, configured as 20 seconds in
  `trading.json`. Zero disables the additional deadline.
- `trading_copy_exit_watch_seconds` (`exit_watch_seconds` in
  `trading.json`), defaults to 5 seconds; 0 turns the exit watcher off
- `trading_copy_exit_watch_max_budget_share` (`exit_watch_max_budget_share` in
  `trading.json`), defaults to 0.25: the largest share of the info request
  budget the exit watcher may use before its passes slow down
- `trading_copy_max_price_drift_bps`, defaults to 30 bps
- `trading_copy_use_live_mid_price`
- `trading_copy_market_price_cache_enabled`
- `trading_copy_market_price_cache_stale_seconds`
- `trading_copy_market_price_cache_refresh_seconds`
- `trading_copy_market_price_cache_dexes`
- `backend/config/paper_trading.json`
- `paper_copy_enabled`
- `paper_copy_fee_rate`, the base taker rate that each HIP-3 market scales
- `paper_copy_slippage_bps`
- `paper_copy_latency_ms`
- `paper_copy_recovery_interval_seconds`
- `paper_copy_order_book_fills`, defaults to true
- `paper_copy_funding_enabled`, defaults to true
- `paper_copy_liquidation_enabled`, defaults to true
- `paper_copy_loss_limits_enabled`, defaults to true
- `paper_copy_risk_check_seconds`, defaults to 15 seconds
- `paper_copy_equity_snapshot_seconds`, defaults to 300 seconds

Current limitations:

- Live trading can place Hyperliquid orders only when
  `LIVE_TRADING_ENABLED=true`, credentials are configured, and the account
  lifecycle permits the requested action. The same switch controls automatic
  live copy. Repository defaults use mainnet market data with live trading
  disabled. There is no coin allowlist or blocklist, so every market supported by
  the Hyperliquid adapter is eligible. Paper execution remains the default
  simulation layer.
- The order book fill uses the book at execution time and does not model the
  book moving during the configured latency, queue position, or market impact
  on later fills. Funding is charged about a minute after each hour from
  Hyperliquid's settled hourly rates, using the position's size and mark price
  at that time, so a position closed in between misses that hour's payment.
- Paper accounts are not backfilled from historical fills. They start recording
  only from new non-snapshot realtime fills after they exist.
- Editing `starting_balance_usd` does not reset existing account state by
  itself. Use the Reset balance action in Forskning to apply
  configured starting capital to an existing paper account.

### Live-Ready Trading Foundation

API:

- `GET /trading/accounts`

What it does:

- Adds generic trading tables for paper and live account state:
  `trading_accounts`, `trading_positions`, `trading_orders`,
  `trading_order_dispatches`, `trading_close_all_operations`,
  `trading_close_all_items`, `trading_reconciliation_runs`, and
  `trading_fills`.
- Mirrors existing paper accounts into `trading_accounts` and lists live
  accounts from the same endpoint. Trading filters out paper mirrors.
- Includes live positions and recent live fills in the same response so generic
  Trading dashboards do not need to infer live activity from account rows.
- Uses account `status` values of `enabled`, `exit_only`, and `disabled`.
  Disabled paper accounts are mirrored as `exit_only` because source exits and
  reductions remain allowed after Stop trading.
- Adds guarded account transitions. Create starts disabled. Start performs a
  complete fresh reconciliation and validates that live trading is enabled. In
  production, Start also requires the signing key to be a verified Hyperliquid
  API wallet for the account.
- Reports in `copyParity` where live still differs from the paper simulation,
  from the registry `copy_parity.PARITY_GAPS`. While any difference exists,
  every live account starts with the warning "Live trading is not in sync with
  paper trading": paper results do not predict live results, so live should
  not be used yet. Start requires the request to acknowledge every current
  difference by key and otherwise answers 409 before any exchange call. The
  start dialog lists the differences, and the `live_account.start` audit entry
  records the accepted keys and the copy engine version. A copy engine version
  that was never compared with live is a difference of its own.
  Stop becomes exit-only. Disable requires complete flat reconciliation and no
  pending work. Delete archives the account and retains financial and audit
  history.
- Tracks account lifecycle version, status time, status reason, and archive time.
  Active live routes are unique by network, wallet address, and optional vault.
- Requires a Hyperliquid API wallet in production. Reconciliation checks the
  signing key with Hyperliquid `userRole` at most hourly and on every Start and
  stores the result in `trading_accounts.config_payload.liveSigner`. The entry
  gate refuses production entries until the key is a verified API wallet: a
  main wallet key, another full wallet key, or an API wallet of another account
  trips the account to exit-only as `live_signer_not_api_wallet`, while an
  unverified key only blocks entries as `live_signer_unverified`. Exits are
  never blocked.
- Adds a shared `TradeIntent` contract for copied orders. Successful paper
  fills now store the planned intent in `raw_payload.tradeIntent`.
- Adds deterministic Hyperliquid client order ids from account, source wallet,
  source fill id, sequence index, and action.
- Adds a Hyperliquid live trading adapter that can submit IOC limit orders
  through the official Python SDK.
- Normalizes live order size and limit price to Hyperliquid tick and lot
  precision before SDK submission. Entry orders round up to the next valid lot
  when lot rounding would otherwise put the order below the configured minimum
  notional; copy sizing already meets the minimum. Live entries also add the
  configured minimum-notional buffer before wire rounding so orders near the
  exchange minimum do not fall back under the limit after tick and lot
  normalization.
- Commits each live order intent and its transactional outbox row before
  submission. It commits `submitting` before the network request, classifies a
  lost response as `uncertain`, and checks Hyperliquid `orderStatus` by
  deterministic cloid before any retry decision.
- Serializes order submission, account reconciliation, and margin-setting
  synchronization through the renewable `live_execution:{account_key}` fence
  without holding account or order row locks over Hyperliquid network calls. A
  busy fence is transient coordination, not evidence of another visible fill.
  A fully validated entry that cannot submit because the fence is busy is
  persisted as `skip:live_execution_busy` with its complete pre-dispatch intent.
  Retry retains the original logical order ID, size, notional, leverage,
  margin mode, limit price, and `created_at` without requiring a fresh source
  leverage read, then rechecks current price drift and the normal account,
  lifecycle, reconciliation, risk, and capacity gates. The original TTL is
  never renewed; expiry terminalizes as `live_entry_intent_expired`.
  Expiry messages distinguish an intent that never reached submission from a
  retry window that ended after an earlier exchange attempt or rejection.
  Generic leverage-missing skips are not reusable intents. The trading worker
  recovers durable outbox rows after restart.
- Persists close-all as a resumable operation with per-position progress. The
  account remains `exit_only` until reconciliation confirms it is flat, then it
  becomes `disabled`. The worker resumes unfinished close-all operations after
  restart.
- Reconciles default perps and each HIP-3 dex as separate authoritative scopes.
  Missing positions are deleted only when the matching scope returned a
  complete snapshot. Failed dex or catalog requests preserve the previous
  exchange and source-position state.
- Tracks independent completeness for order statuses, fill pagination, funding
  pagination, the perp
  catalog, every perp dex, spot balances, account abstraction, and positions.
  Every attempt is stored in `trading_reconciliation_runs`, with automatic
  retention cleanup after 30 days.
- Preserves last known capital for failed components and marks it stale instead
  of replacing it with zero. The account's last complete timestamp advances
  only after every required component succeeds.
- Recomputes gross account realized PnL and fees from the idempotent live fill
  ledger after reconciliation. Live reconciliation separately imports
  Hyperliquid `userFunding` entries into an idempotent signed funding ledger.
  Dashboard net realized PnL is `closedPnl - fee + funding`; positive funding
  is received and negative funding is paid.
- Imports Hyperliquid `userNonFundingLedgerUpdates` into an idempotent external
  cash-flow ledger. Deposits, withdrawals, and transfers to or from another
  account are capital flows, including USDC `send` events classified from their
  source and destination addresses. Internal spot/perp and account-class
  transfers are excluded. The complete selected-account ledger is available at
  `GET /trading/accounts/{account_key}/cash-flows`; it is queried separately
  from the frequently refreshed account summary. A versioned all-time cash-flow
  backfill runs once per live account before reconciliation becomes incremental,
  including for accounts that were created after their initial deposit. Normal
  automatic account reconciliation owns this import. The transaction panel
  reloads after the account reconciliation timestamp advances.
- Establishes a verified performance baseline on the first complete
  reconciliation after the performance ledger is available, then requests
  Hyperliquid `allTime` account-value history and matching historical external
  cash flows. Complete history replaces the temporary zero baseline with
  chain-linked historical return snapshots. If initial deposits precede the
  first positive portfolio point, backfill anchors at zero immediately before
  the earliest deposit and skips leading zero samples so staged starting capital
  is not counted as profit. Missing or incomplete history keeps the safe
  baseline and remains eligible for retry. Later complete
  reconciliations continue the cash-flow-adjusted performance index. Partial or
  failed reconciliation does not advance performance.
- Blocks new live entries after a partial or failed reconciliation until a
  complete attempt succeeds. Reduce-only exits continue to work.
- Keeps an enabled account enabled when reconciliation becomes partial or fails.
  The degraded reconciliation state blocks entries and clears automatically
  after a complete fresh snapshot, without requiring another Start action.
- Moves a disabled account to `exit_only` when reconciliation finds external
  exposure. This lifecycle transition produces durable risk and audit records.
- Reconciles live account equity and available cash from perp state plus
  Hyperliquid spot/core USDC balances, so wallets that hold deposited USDC
  outside perp margin still show their account value.
- Reconciles default perps plus all discovered Hyperliquid perp dex accounts,
  including HIP-3 venues such as `xyz`, so balances transferred to a specific
  perp dex are included in live account equity and cash.
- Reads Hyperliquid `userAbstraction` and supports two live capital modes.
  `unified` is the default and uses unified USDC from `spotClearinghouseState`
  for live account equity, cash, Start trading validation, and live copy sizing
  across default and HIP-3 perp markets. `standard_per_dex` keeps separate
  default and HIP-3 perp balances, and live copy sizing uses tradable perp
  equity on the same perp dex as the copied market.
- Reconciles enabled and exit-only live accounts on
  `live_trading_reconciliation_interval_seconds`. Live copy also refreshes any
  stale account snapshot before sizing a new source fill, so newly deposited
  capital is picked up before order sizing when the background loop is late.
- Stores live exchange fills idempotently in `trading_fills` and syncs aggregate
  account-level live positions in `trading_positions`.
- Blocks live order submission unless `LIVE_TRADING_ENABLED=true`, credentials
  are present, the live account network matches the configured network, the live
  account is enabled or exit-only, and the intent is a live intent for that
  account.
- Routes prefixed HIP-3 live markets such as `xyz:SNDK` through the matching
  Hyperliquid SDK `perp_dexs` metadata and submits whichever SDK order coin name
  is present for that market, either `SNDK` or `xyz:SNDK`.
- Checks that a live order market exists in the Hyperliquid SDK metadata before
  submission. Missing markets are recorded as clear live order errors instead of
  raw SDK key lookup messages.
- Allows exit-only live accounts to submit reduce-only exits, but blocks new
  entries and adds.
- Runs automatic live copy when `live_trading_enabled` is true. Realtime live
  copy reuses the shared target-position sizing, exposure caps, live mid-price
  cache, price drift guard, deterministic client order ids, and live risk
  guardrails. Live sizes at the limit price and counts exposure as the larger of
  attributed source positions and the authoritative exchange positions, plus
  unfilled entry orders, for the account total, the net in the entry's
  direction, and the coin alike. The final entry gate under the account lock
  repeats every exposure cap check. Live lifecycle state is persisted separately from
  the raw fill and order ledgers, so recovery does not manufacture execution
  attempts for historical or transient conditions.
- Uses `watched_wallets.copy_eligibility_started_at` as the global source-
  selection epoch and stores one `live_copy_source_states` row for each live
  account/source pair. Normal entries require both an immutable first
  observation at or after `activated_at` and an authoritative source timestamp
  at or after activation. Baseline IDs only scope recovery candidates and never
  grant entry permission. Same-timestamp late arrivals can be candidates but
  are not automatically eligible. Start refreshes eligible baselines before
  entries are enabled, and Stop deactivates flat lanes without dropping exit
  management for nonzero positions, unresolved orders, or unresolved exit
  lifecycle rows.
- Uses `live_copy_source_states.entry_eligible` as the authoritative
  per-account entry-routing flag. Current selection sets it to true. A retained
  lane stays active with the flag false only while it owns exposure or
  unresolved work, and reselection sets it back to true after a fresh baseline.
- A fresh retained baseline can be crossed for an entry only by a narrowly
  proven same-side continuation of an already owned position. Other
  post-baseline entries still require the normal live guards.
- Stores one `live_copy_fill_states` row for each account, source fill, and
  planned part. Each row records its origin (`realtime`, `snapshot_recovery`,
  `startup_recovery`, or `periodic_recovery`), disposition, attempts, backoff,
  expected part count, plan version, and optional linked order. Every part is
  committed before sequence zero can dispatch, closing the crash window between
  flip-close and flip-open. The final gate takes the account lifecycle lock
  before source-state and fill-state row locks and commits before exchange
  submission. `WalletFill` remains the complete source audit record.
- Records unowned preexisting add, reduce, close, and flip-close history as
  `baseline_ignored`, without creating failed `TradingOrder` rows. A
  post-baseline flip-open is a fresh lifecycle and remains eligible for normal
  live copy guards.
- Defers temporary reconciliation, source state, source equity, leverage,
  margin-mode, and execution-price failures with bounded backoff. Realtime
  inbox work remains pending for retry when the event came through the inbox.
  Pre-order deferrals do not manufacture `TradingOrder` rows. Separate copy
  pipeline decisions remain operationally visible, but are not called fills or
  orders when no `tradingOrderId` exists.
- Does not filter existing live `TradingOrder` history through a hidden payload
  flag. Historical failures remain visible, while the corrected lifecycle
  avoids creating new fake attempts for transient prerequisites.
- Preserves canonical numeric source-fill order per account and coin, with close
  and flip-close parts before opens. A deferred earlier fill blocks later fills
  for the same source market across recovery and separate realtime inbox items,
  while unrelated coins continue.
- Restores a missing source-attributed position from matching aggregate exchange
  exposure only when executed fills reconstruct the current lifecycle and its
  aggregate matches the exchange side and size. Conflicting historical proof or
  unexplained manual exposure remains retryable without an order. A close from
  a source that does not own a currently reserved market is instead completed
  once as `live_exit_market_owned_by_other_source`, without an order or further
  retries. Recovery restores only the proven source size.
- Treats every pending or retryable `reduce`, `close`, and `flip_close` as owned
  recovery work. The source remains watched, retains realtime and recovery
  priority, and stays routed to the affected account even when its position or
  order row is temporarily missing.
- Repairs exchange-attributed fills from the durable order and dispatch ledger
  when exchange order id or CLOID proves the exact logical order. Periodic
  reconciliation immediately retries strict position-attribution recovery, then
  the normal reduce-only exit path closes the proven copied exposure.
- Reports orphan-attribution recovery only when a missing source-position row is
  actually created. Existing attributed positions are skipped instead of being
  counted as repaired on every reconciliation pass.
- Defers the new side of a flip until reconciliation confirms that the copied
  old side has closed.
- Marks a source lifecycle inactive after it loses both current allocation and
  copied exposure. Re-entry captures a new baseline, so fills accumulated while
  inactive cannot replay as live intent. Recovery retains nonzero owned
  positions and unresolved orders, including filled orders whose exchange fills
  are not fully materialized, so exits remain recoverable.
- Bootstraps legacy attribution and lifecycle keys only from strict current
  executed-fill proof, excluding exchange and manual-test reserved sources.
  Historical existence alone never creates attribution or an active lane.
- Converts entries observed too late for `trading_copy_max_entry_age_seconds`
  into one terminal stale decision. Recovery excludes completed dispositions before its
  fill limit and includes owned-position overlap so older exits remain
  recoverable without a fixed historical prefix starving new fills. It also
  excludes later non-stale fills behind an unfinished same-market predecessor
  before the limit. Only stale entries bypass that query barrier, and only so
  they can become terminal no-order decisions. Stale decision payloads retain
  the processing origin, source timestamp, observation timestamps, and decision
  update time. The dashboard uses these fields to show ingest lag,
  source-to-decision age, and processing lag, which separates delayed ingest from processing delay.
  Stale decisions do not create a `TradingOrder`.
- Builds the 30-second live entry-intent TTL from local intent construction
  time. Existing retryable orders retain their original creation time so a retry
  cannot renew an expired exchange-submission window.
- Bounds pre-order entry preparation by the same TTL from the first durable
  processing claim. Entries that cannot resolve attribution or another
  prerequisite in that window become `live_entry_preparation_expired` without
  creating an order. Existing orders continue through their own original intent
  TTL, and exits remain retryable.
- Prices live entry IOC-limit orders with `live_trading_limit_slippage_bps`,
  which defaults to 20 bps. `live_trading_max_slippage_bps` remains the hard
  guard against overly aggressive prices. If the execution value is too tight,
  Hyperliquid can reject the IOC order because it cannot immediately match
  resting liquidity.
- Skips partial live reduce and close copy orders below the configured minimum
  notional with `live_close_below_min_order_notional`. Later partial closes
  aggregate earlier below-min skips for the same live account, source, coin, and
  side until the combined reduce can be submitted. When current source state
  shows the source is flat or on the opposite side, live copy treats the close
  fill as final and closes the full remaining copied source position. If that
  final close is below the configured minimum, the backend submits a reduce-only
  dust close with wire size adjusted up to the minimum notional.
- Adjusts reduce-only dust closes independently from the small-entry adjustment
  toggle because exits must be able to clear residual exposure.
- Retries older local `live_close_below_min_order_notional` skip rows during
  recovery so existing dust positions are not left open after the final-close
  check is available.
- Never claims orphan exchange exposure from historical existence alone. A
  missing attribution row is recovered only from a complete current-lifecycle
  proof, including fills repaired from exact dispatch identity. Ambiguous manual
  or competing ownership cannot submit a close.
- Reserves one source per live account and market while exposure or a
  nonterminal entry order exists.
  Another source opening the same market is skipped until the market is free,
  even if it is the same side, because Hyperliquid nets exchange position and
  margin settings at account level. This prevents leverage or cross/isolated
  settings from different sources overwriting each other. Different coins can
  independently use different margin modes. Matching exits and adds from the
  reserved source remain allowed. The reservation conflict is terminalized
  before attribution recovery, so it cannot create an indefinite ambiguous
  entry retry.
- Enforces live entry guardrails for reconciliation freshness, entry intent TTL,
  rolling 24 hour loss, rolling 7 day loss, drawdown from peak, and max orders
  per minute.
  Stale or incomplete reconciliation blocks only the entry without changing the
  enabled account lifecycle. Transitions into partial or failed reconciliation
  health record warning risk and audit entries without repeating them on every
  worker pass. A complete fresh snapshot resumes entry eligibility automatically.
  A breached 7 day loss, drawdown, or order-rate limit moves the account to
  `exit_only`, cancels unsent entries, and records a critical risk event. Exits
  are still copied so exit prices stay equivalent, and no position is force
  closed unless the hard stop is set. The account stays exit-only until it is
  started again manually. A breached 24 hour loss limit leaves the account
  enabled and rejects entries as `live_daily_loss_limit` until the loss is
  back inside the limit; the pause is stored in the account payload as
  `dailyLossPause`, returned as `entryPauseReason`, recorded once as a warning
  `live_entries_paused` risk event, and refreshed at the entry gate and after
  each reconciliation. Starting an account restarts only the limits that are
  breached, in `daily_loss_reset_at`, `weekly_loss_reset_at`, and
  `drawdown_reset_at` of `trading_accounts`; the start audit entry records the
  restarted rules.
- Closes every position and stops the account when drawdown from the peak
  reaches `live_trading_hard_stop_drawdown_pct`. The check runs after each
  reconciliation, starts the durable close-all operation, and records one
  critical `live_hard_stop` risk event. Paper accounts apply the same level on
  the paper risk pass. It is off while the setting is 0.
- Closes a copied position that its source no longer holds. Recovery reads the
  source's account for every open copied position; when the source has held no
  position on that side for 60 seconds and no close order is pending, a
  reduce-only close is sent and a `live_source_flat_close` risk event is
  recorded. Unknown source state never closes a position.
- Keeps every performance snapshot for 8 days, the span of the loss limit
  windows, and thins older hours to their last and their highest snapshot, so
  the index history and the drawdown peak stay exact.
  Expired intents and invalid exchange leverage or slippage values are rejected
  before submission.
- Calculates account losses from the time-weighted performance index that each
  reconciliation records. The index includes unrealized PnL and funding through
  account equity and excludes deposits and withdrawals, so cash flows never look
  like trading losses. The 24 hour and 7 day losses compare the current index
  with the latest snapshot at or before the window start, or the baseline
  snapshot for younger accounts. Drawdown compares it with the highest index.
- Blocks new entries from a single source (`live_source_loss_limit`) when its
  realized net loss over the last 7 days plus the current unrealized loss of its
  open positions reaches `live_trading_max_source_loss_pct` of account equity.
  Exits from that source are still copied, and the source resumes automatically
  once the rolling loss falls below the limit.
- Requires positive whole-number leverage for non-reduce-only entries, copies
  source leverage as the exchange setting, and copies source cross or isolated
  mode, so margin use and isolated liquidation prices follow the source. Risk is
  limited by the notional exposure caps instead of the exchange leverage
  setting. Hyperliquid's leverage update is sent with the matching `isCross` value
  before order submission and must return `ok`. Missing source leverage or
  margin mode skips the entry instead of guessing. Generic leverage-missing
  rows do not become reusable persisted intents. A fully validated busy-fence
  intent can retry from its captured leverage and margin mode without requiring
  current source leverage. Hyperliquid enforces each market's supported
  leverage. Reduce-only orders do not change exchange margin settings.
- Rechecks leverage and margin mode for every open source-attributed position
  during live copy recovery. A source change without a fill is applied to the
  target through the account execution fence and persisted in the audit trail.
  Periodic margin sync first compares local exchange and source-attributed rows;
  when both already match, it updates local metadata without taking the fence or
  calling the exchange. Actual exchange changes acquire and revalidate under
  the fence.
- Exposes margin mode together with leverage on live positions and orders in the
  dashboard.
- Reconciles matched live fills back into source-attributed live positions so
  exit-only accounts can continue to reduce or close copied exposure.
- Exposes live open-position entry execution delay by matching live open fills
  back to the copied source wallet fill timestamp. Exchange aggregate position
  rows reuse the matching source-position delay when available and label it as
  source-to-exchange in the dashboard. Realtime live-copy execution runs before
  paper-copy simulation so live orders do not wait for paper latency or
  paper-only bookkeeping.
- Anchors reconciled exchange position open time to the earliest matching copied
  source position. This keeps fill counts and realized PnL scoped to the actual
  current position lifecycle even when an exchange aggregate row is recreated.
- Adds testnet-only manual order submission through `POST /trading/testnet/orders`
  so lifecycle and reconciliation can be tested before mainnet.

Config:

- `backend/config/live_trading.json`
- `live_trading_enabled`
- `live_trading_capital_mode`
- `live_trading_limit_slippage_bps`
- `live_trading_max_slippage_bps`
- `live_trading_order_expires_after_ms`
- `live_trading_entry_intent_ttl_seconds`
- `live_trading_reconciliation_enabled`
- `live_trading_reconciliation_interval_seconds`
- `live_trading_reconciliation_lookback_minutes`
- `live_trading_reconciliation_max_snapshot_age_seconds`
- `live_trading_min_order_notional_usd`
- `live_trading_min_order_notional_buffer_usd`
- `live_trading_max_daily_loss_pct`, rolling 24 hours, defaults to 10%
- `live_trading_max_weekly_loss_pct`, rolling 7 days, defaults to 20%
- `live_trading_max_drawdown_pct`, from the peak performance index, defaults to 25%
- `live_trading_hard_stop_drawdown_pct`, closes every position and stops the
  account at this drawdown, defaults to 0 (off) and must otherwise be at least
  the drawdown limit
- `live_trading_max_source_loss_pct`, per source over 7 days, defaults to 5%
- `live_trading_max_orders_per_minute`
- `live_trading_reduce_only_when_stopped`
- `hyperliquid_private_key`
- `hyperliquid_wallet_address`

Live trading API:

- `GET /trading/accounts`
- `POST /trading/accounts/live`
- `PATCH /trading/accounts/{account_key}/status`
  Enabling takes `acknowledgedParityGaps` like Start.
- `POST /trading/accounts/{account_key}/start`
  Body: `{"acknowledgedParityGaps": [...]}` with the key of every current
  difference in `copyParity.gaps`; an empty or missing list starts only while
  live is in sync with paper.
- `POST /trading/accounts/{account_key}/stop`
- `POST /trading/accounts/{account_key}/disable`
- `DELETE /trading/accounts/{account_key}`, archives retained history
- `POST /trading/accounts/{account_key}/close-all-and-stop`
- `POST /trading/accounts/{account_key}/reconcile`
  Optional query parameter: `lookback_minutes`.
  The response includes `runId`, `status`, `incompleteComponents`, and
  `componentErrors`.
- `POST /trading/positions/{position_id}/close`
- `POST /trading/testnet/orders`

### Activity Feed

Endpoints:

- `GET /events/recent`
- `GET /events`

Dashboard page:

- `/activity`

What it does:

- Shows recent events from the workers: source trades, copies, jobs, risk
  checks, and system messages.
- Filters events by category, searches messages and payloads, expands a row to
  show its raw payload, and links wallet events to the wallet page.
- Can pause the list to read it; new events are counted and appear on resume.
- Uses Server-Sent Events with Redis stream ids and `Last-Event-ID` replay when
  available.
- Falls back to polling recent events.
- Reads from Redis, not directly from Postgres.
- If SSE fails after connection, the dashboard polls `/events/recent` while the
  browser reconnects EventSource with its `Last-Event-ID` cursor. Polling stops
  after the stream reopens.
- The stream blocks on Redis for at most four seconds per read and then sends a
  keepalive. redis-py 8 times out socket reads after five seconds by default, so
  a longer block closed the stream every few seconds and forced reconnects.

### Redis Runtime Event Store

What it does:

- Stores versioned events in the capped `events:stream:v1` Redis Stream.
- Publishes compatibility notifications to channels such as `events:all`,
  `events:fills`, and `events:system`.
- Reads the legacy `events:recent` list only when the stream is empty.
- Acts as best-effort presentation infrastructure. It is not a trading command
  queue, durable financial ledger, or prerequisite for copy execution.

### Config Separation

Files:

- `backend/config/app.json`
- `backend/config/backup.env`
- `backend/config/database.json`
- `backend/config/discovery.json`
- `backend/config/live_trading.json`
- `backend/config/paper_trading.json`
- `backend/config/pool_fill_import.json`
- `backend/config/prune.json`
- `backend/config/scoring.json`
- `backend/config/trading.json`
- `frontend/config/app.json`
- `.env`

What it does:

- Keeps tweakable non-secret settings in backend and frontend config files.
- Keeps secrets, connection strings, deployment identity, and the single live
  trading activation switch in `.env`.
- Uses `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` as the local
  Compose Postgres source settings.
- Builds app container `DATABASE_URL` and `DATABASE_URL_DIRECT` from local
  Postgres settings in Docker Compose.
- Makes common system tuning possible without editing environment variables.
- Limits Compose environment injection to fixed process wiring, credentials,
  connection strings, and deployment identity. Normal tuning stays in config
  files.
- `backend/config/app.json` owns non-secret runtime defaults such as worker
  mode, capability lease TTL, loop restart delay, shutdown drain, realtime queue
  size, durable claim timeout, retry backoff, the per-process Hyperliquid info
  weight budget, Ops and backup status monitoring, dashboard auth enablement,
  wallet pool page limit, network, and shared infrastructure settings.
- `backend/config/backup.env` owns automated Postgres backup interval and
  retention.
- `backend/config/discovery.json` owns source discovery, candidate filtering,
  backfill quality checks, and promotion.
- `backend/config/database.json` owns manual database maintenance defaults such
  as fill retention days, batch size, max rows, and protected top scored wallets.
- `backend/config/live_trading.json` owns entry TTL, reconciliation freshness,
  reduce-only behavior, execution guardrails, and the daily, weekly, drawdown,
  and per-source loss limits.
- `backend/config/trading.json` owns copy policy shared by paper and live copy:
  source count, equal-weight allocation budget, exposure caps, minimum copy
  notional and rounding, price drift guard, live mid-price cache settings, and
  the source account state cache age and warm-up interval.
- `backend/config/paper_trading.json` owns paper-only simulation settings:
  paper copy enablement, simulated fees, simulated slippage, simulated latency,
  recovery cadence, order book fills, funding, liquidation, paper loss limits,
  and the paper risk loop cadence.
- `backend/config/pool_fill_import.json` owns scheduled pool reimport and shared
  fill import storage and market-filter settings.
- `backend/config/prune.json` owns wallet prune rules, scheduled prune behavior,
  and worker execution defaults.
- `backend/config/scoring.json` owns scoring schedule, score windows, weights,
  ratio spans, thresholds, and penalties.

### Job Locking

Table:

- `job_locks`

What it does:

- Prevents duplicate discovery imports, discovery backfills, discovery promotion,
  pool imports, scoring runs, and wallet pruning.
- Provides exclusive renewable `trading` and `maintenance` capability leases for
  worker runtimes.
- Uses TTL-based Postgres rows so a crashed worker does not block the job forever.
- Returns HTTP 409 for manual API triggers when the same job is already running.

### Deployment Hardening

What it does:

- Runs backend and frontend images as non-root users.
- Uses read-only application container filesystems with explicit `tmpfs` mounts.
- Applies `no-new-privileges` and drops all Linux capabilities from backend,
  frontend, and worker containers.
- Keeps Redis out of the startup dependencies: Redis only carries presentation
  events, so the backend and workers start and run without it.
- Rotates every container's Docker logs at 10 MB with five files.
- Pins the Postgres, Redis, and Caddy images to exact versions, updated monthly
  by Dependabot without Postgres major upgrades.
- Publishes local development ports on `127.0.0.1` only.
- Rejects cross-origin browser mutations in both the frontend proxy and backend
  middleware while preserving authenticated non-browser API access.
- Adds HSTS on the VPS plus content-type, frame, referrer, and permissions
  headers through Caddy.
- Applies Alembic migrations through the one-off `migrate` Compose service.
  The backend and both workers start only after it completes successfully, so
  they never run against an older schema. `infra/deploy-vps.sh` backs up the
  database, stops the application services, and verifies the head after the
  migration. The current head is listed in `docs/deployment.md`.
- Requires an operator to restart backend and workers after changing
  `LIVE_TRADING_ENABLED`.
- Worker container handover waits for an unexpired capability lease instead of
  crashing and restarting. Normal copy-recovery and per-account reconciliation
  lock contention is deferred without error stacktraces.

### Backend Dependency Constraints

File:

- `backend/constraints.txt`

What it does:

- Pins top-level backend package versions for Docker builds.
- Keeps local `pyproject.toml` readable while preventing silent dependency drift
  in container builds.

### Frontend Linting

Command:

- `npm run lint`

What it does:

- Runs ESLint through `eslint .`.
- Uses the Next.js flat ESLint config in `frontend/eslint.config.mjs`.

## Partially Implemented Foundations

### Database Schema

The schema already includes tables for:

- wallet fills
- wallet positions
- wallet scores
- wallet score snapshots
- active copy wallets
- copy signals
- copy trades
- source trade links
- source trades
- source trade ignored fills
- source trade sync states
- risk events
- settings
- job locks
- live entry safety control
- generic trading accounts, positions, orders, dispatches, reconciliation runs,
  and fills
- paper trading accounts
- paper copy allocations
- paper positions
- paper copy fills
- audit logs

Not all tables are fully used yet.

### Active Copy Set Shape

The database supports active and exit-only wallet states, realtime-slot tracking,
rank, score, and blocked promotion state.

The full rotation logic is not implemented yet.

## Planned

### Periodic Fill Polling

Purpose:

- Poll all enabled wallets over time.
- Import recent historical fills without requiring manual clicks.
- Feed scoring for the full wallet pool.

This is separate from realtime monitoring.

### Scoring

Endpoints:

- `GET /scores`
- `POST /scores/recalculate`
- `POST /scores/recalculate/start`

Purpose:

- Calculate wallet score, profitability score, copyability score, risk score,
  consistency score, recency score, and penalties.
- Rank candidate wallets by their own history. Copies are sized from the
  source's equity, so the score looks at the wallet's return and drawdown on its
  own equity and at whether its trades are large enough to copy at our size.
- Dashboard-triggered scoring uses `POST /scores/recalculate/start` so the HTTP
  request returns immediately and progress is tracked through operation status.
  `POST /scores/recalculate` remains available for synchronous API calls.
- A stale `running` status does not permanently disable manual scoring. The
  start route checks the durable `wallet_scoring` job lock and starts a new
  background run when no active lock exists.
- Operation status polling also compares stale `running` and `Stopping` state
  with the durable job lock, then records `interrupted` or `canceled` when no
  worker still owns the operation.


Phase A behavior:

- Uses imported fills from the configured scoring window, default 60 days. This
  remains shorter than the 90 day import and backfill window so wallets can
  improve or deteriorate without old history dominating the score.
- Stores the latest score in `wallet_scores`.
- Deletes stale `wallet_scores` rows for wallets that no longer exist in the
  watched wallet pool.
- Scores wallets with no fills as 0 so they are visible but not rankable.
- Reconstructs source perp trades from `raw_json.dir`, materializes them in
  `source_trades`, and refreshes a wallet's materialized trades only when its
  database-maintained `fill_revision` changes. Statement-level insert and delete
  triggers update this revision transactionally, so concurrent imports cannot
  be marked synchronized before their fills are reconstructed.
- Rebuilds each changed wallet through a server-side stream with a 5,000-row
  fetch batch. It checks progress and cancellation every 25,000 relevant fills
  and commits materialized source trades plus sync state after each wallet.
  Completed wallet checkpoints survive a later cancellation or failure, while
  the current incomplete wallet is rolled back.
- Uses raw `wallet_fills` only for exact score-window fill count, first fill,
  latest non-liquidation activity, and liquidation event grouping. Trade PnL,
  ROI, notional concentration, activity windows, and realized drawdown come from
  materialized `source_trades`, avoiding repeated global sorts across the raw
  fill history.
- Reports separate progress stages for fill summary, changed source-trade
  refresh, live risk, and score persistence. Source-trade refresh includes the
  current wallet and processed-fill count.
- Stores ignored source fills with timestamp and reason in
  `source_trade_ignored_fills` for diagnostics. Ignored fills do not reduce the
  wallet score because they usually mean the imported window missed the entry.
- Counts only trades where the opening fill was observed before the close.
- Ignores close-only PnL from positions opened before the imported window.
- Uses reconstructed trade PnL, fees, notional, active days, recency, realized
  drawdown, current drawdown, margin stress, loss ratio, losing trade rate,
  result repeatability, trade-size copyability, and execution simplicity.
- Recency is based on the latest non-liquidation trading fill in the scoring
  window, so opens, adds, reduces, closes, and flips all count as activity.
  Liquidation fills do not refresh recency.
- Keeps scoring tunables in organized `backend/config/scoring.json` sections:
  schedule, window, equity, component weights, profitability, consistency, risk,
  copyability, recency, penalties, shrinkage, and window scores.
- Reads each wallet's equity curve from the Hyperliquid `portfolio` endpoint
  (`perpMonth` plus the finer `perpWeek` points, or total account history for
  unified accounts) and stores the 30 day time-weighted return, peak-to-trough
  drawdown, and average account value in `wallet_equity_metrics`. Deposits and
  withdrawals do not count as returns. Curves refresh at most every 6 hours for
  up to 60 wallets per run, highest score first; failed reads retry after an
  hour.
- Profitability combines the 30 day equity return (50%, full score at 30%),
  capped average trade ROI (20%), and median trade ROI (30%), the two ROI
  inputs reaching full score at 2% per trade. Return on traded
  notional and absolute dollar PnL are reference data only. Without equity
  history the equity return input scores zero.
- Full-score points sit near the 90th percentile of the wallet pool, so an
  input separates good wallets from average ones. A point most wallets pass
  saturates and a point none reach caps the score: on the pool of 2026-10-12,
  61% of wallets were above the earlier 10% equity return and the 90th
  percentile of median trade ROI was 2.1% against an earlier target of 4%.
  Profit distribution reaches full score at a ratio of 0.5 for the same
  reason.
- Consistency score measures repeatability and evenness, not profitability or
  win rate. It combines profit distribution, largest-win dependency, closed-trade
  ROI stability, downside ROI stability, active-day regularity, and max inactive
  gap. Win rate and profit factor remain reference stats outside the consistency
  component.
- Copyability measures whether trades can be copied at our size. Each closed
  trade is scaled by our per-source allocation, the copy capital divided over
  the copied sources, against the wallet's equity. The capital is the live
  account equity when live trading is enabled, otherwise
  `copyability.reference_equity_usd` (1000 USD). Inputs are the share of trades
  that reach the 10 USD minimum order at our scale (40%), the median (20%) and
  25th percentile (15%) copied trade size relative to the minimum order,
  execution simplicity (10%), and forced-exit fill ratio (15%).
- When fewer than half of a wallet's trades reach the minimum order at our
  scale, the final score is capped proportionally from 45 down to 0. Rounding
  those trades up to the minimum would make the copy far riskier than the
  wallet, which is how a large wallet scaling into a losing position can put a
  small account into a deep drawdown.
- When the wallet's realized edge does not clearly cover what copying its
  trades costs, the final score is capped as well. Cost coverage is the gross
  realized PnL, before the wallet's own fees, divided by the cost of copying
  the same trades: every dollar entered and closed pays the taker fee paper
  and live pay on that market (`paper_copy_fee_rate`, scaled by each HIP-3
  market's fee terms) plus `copyability.cost_coverage_cap.slippage_bps`
  (5 bps) of slippage. Below `copyability.cost_coverage_cap.min_ratio` (1.5x)
  the score is capped proportionally from
  `copyability.cost_coverage_cap.max_score` (45) down to 0, so the wallet stays
  below the copy floor of 50. A wallet that loses money before costs is
  capped at 0. A wallet that is already copied is capped only below
  `copyability.cost_coverage_cap.retain_ratio` (1.2x) and must reach 1.5x
  again once it has been dropped, so a coverage that hovers around 1.5x does
  not drop and re-add the source with every scoring run. The ratio uses gross PnL because a copy pays its own fees: a
  taker wallet that earns 0.20% gross and pays 0.09% keeps 0.11%, but its copy
  earns the full 0.20% before its own cost. PnL and cost both scale with the
  traded notional, so the ratio holds at any copy size. It describes the
  wallet's trading, not the copy's results. It counts realized trades only,
  the closed trades and the closed part of open ones. The wallet page shows it
  as Edge over copy cost.
- `wallet_scores.max_drawdown_pct` is the equity-curve drawdown, including
  unrealized losses. `realized_drawdown_pct` keeps the closed-trade drawdown
  relative to gross profit, which risk uses only when equity history is
  missing. `equity_return_pct`, `copy_size_ratio`, `underwater_add_ratio`, and
  `cost_coverage_ratio` are stored as well.
- `wallet_scores.typical_hold_hours` is the median holding time of the
  wallet's trades in the scoring window, weighted by entry notional. A closed
  trade counts its duration and an open one its age so far. It is no score
  input: it changes no score and no selection. The wallet page shows it as
  Typical holding time, and paper experiments can filter entries by it.
- Risk penalizes adds into losing positions: the share of closed-trade entry
  notional added while the position was at a loss. Up to 20% costs nothing,
  because scaling into an entry is normal, and the penalty reaches 35 points
  at 60%. Equity drawdown costs nothing up to 5% and the full 35 points at 40%.
- Loss ratio costs up to 25 points and losing trade rate up to 10. Together
  they weigh less than averaging down, because a wallet that never closes a
  loser shows a near-zero loss ratio and losing rate while it carries the
  largest hidden risk.
- When `scoring_current_drawdown_enabled` is true, scoring fetches live perp state
  from Hyperliquid for default perp and any perp dexes already observed in stored
  wallet fills, then checks `userAbstraction` and stores `current_drawdown_pct`
  and `current_drawdown_status` on `wallet_scores`. Current drawdown is open
  unrealized perp loss divided by account value. Unified wallets use unified
  USDC from `spotClearinghouseState`; standard wallets use perps account value.
- The account mode from `userAbstraction` costs weight 20 per wallet, ten times
  a perp state read, and rarely changes. Scoring stores it on
  `watched_wallets.user_abstraction` and reuses it for
  `risk.current_drawdown.user_abstraction_refresh_hours` (24 by default). A
  wallet whose account value comes out as zero with the stored mode is read
  again, since that is what a mode change looks like, and a failed read falls
  back to the stored mode. Set the interval to 0 to read the mode in every run.
- Live current-drawdown enrichment is bounded by
  `scoring_current_drawdown_run_timeout_seconds`, default 300 seconds. It
  evaluates the strongest history-based candidates first and reports batch
  progress. Scorable wallets not completed inside the budget are persisted
  with `current_drawdown_status = "unavailable"`, the configured missing-state
  penalty, and otherwise current history-based metrics. This lets the score run
  complete and allows score-dependent prune to continue.
- It also stores `open_position_stress_pct`, a normalized live margin stress
  metric from unrealized loss, margin usage, and notional exposure. By default,
  notional exposure reaches full stress at 10x account value.
- Current drawdown and margin stress reduce the risk component. Current drawdown
  has no penalty until the configured start ratio, then scales linearly to the
  configured max penalty. By default, current drawdown penalty starts at 5
  percent drawdown and reaches 100 points at 75 percent drawdown. Margin stress
  can scale up to the configured stress penalty at full stress. The larger of
  those two live-state penalties is used so the same open risk is not
  double-counted.
- Severe current drawdown also caps final score after weighted components and
  penalties. By default, the cap starts above 25 percent current drawdown and
  reaches zero at 100 percent current drawdown. This catches wallets that show a
  high realized win rate by leaving large losing positions open.
- Risk loss-ratio, realized-drawdown, current-drawdown, margin-stress, and
  losing-rate penalty multipliers, caps, and live drawdown score-cap thresholds
  are configurable.
- `GET /scores/{address}/detail` returns component-level explanations for the
  wallet detail scoring modal. The response includes gross score, penalty,
  final score before caps, any live risk score cap, sample cap, small-copy
  cap, and cost coverage cap, the cost coverage, sample credibility, equity
  inputs, component weights, weighted scores,
  and the input-level subscores used inside profitability, consistency, risk,
  copyability, recency, and penalty calculations. Profitability, risk, and
  copyability scores are computed from the same items the modal shows.
- If current state cannot be fetched completely or account value is zero, the
  wallet keeps a history-only risk component and receives the configured
  `scoring_current_drawdown_missing_penalty`.
- Pulls profitability, consistency, and risk scores toward the neutral score
  50 until the wallet has 40 closed trades (`shrinkage`), so a short lucky
  streak cannot look like an established edge. This replaces the earlier
  confidence penalty.
- Writes one `wallet_score_snapshots` row per wallet and day with the score,
  component scores, trade count, equity inputs, account value, copy-size
  ratio, and cost coverage. The daily row is a diagnostic summary.
- Groups liquidation fills into account-level liquidation events for diagnostics.
- Scores forced exits through the normal components instead of a separate
  final-score penalty. Risk includes forced-exit severity, based on
  liquidation-tagged close notional as a share of reconstructed entry notional.
  Copyability includes forced-exit fill ratio, based on liquidation-tagged
  reconstructed close fills as a share of all reconstructed close fills.
  Profitable forced exits are still counted as risk and copyability signals
  because they are hard to copy exactly, but they are no longer treated as
  direct final-score penalties.
- Reconstructed source trades store liquidation flags, liquidation fill count,
  and liquidation notional. Wallet source trade history and paper closed trade
  history show a liquidation tag on affected closed trades.
- Caps scores for wallets below the minimum of 20 closed trades so tiny
  samples cannot rank high. The sample-cap max score is configurable.
- Runs after maintenance worker pool reimport only when that import persisted
  new fills.
- A scoring therefore starts after `pool_fill_import_interval_seconds`, one hour
  by default, plus the time the import takes. If pool maintenance is disabled, the
  standalone scoring loop uses `scoring_interval_seconds` instead. The studies judge
  the age of a score by whichever of the two is in use.
- Can be triggered manually with Score wallets on the Wallets page or from the
  background jobs on the Overview and System pages. Wallet detail pages explain
  each component and open a dialog with every scoring input, its weight, and
  its contribution.

Score history and evaluation

- Optional append-only generations record which scores informed allocation
  decisions. [Decision studies](development.md#decision-studies) follow the
  same selected and sampled wallets even after removal from the pool.
- The [ranking study](development.md#ranking-study) compares the frozen
  top ten with ranks 11-20 and 1,000 seeded portfolios on the same
  delayed observations. Its offline report includes paired weekly returns
  after modeled costs, drawdown, exclusions and active selection differences.
- The [diversification study](development.md#diversification-study) uses
  the same top ten and price observations. Compare equal shares with
  capped groups of similar traders. Inspect hours on each side of shared
  markets, paired correlations, cash, stress losses and each source's
  contribution to portfolio returns.
- The [selection study](development.md#selection-study) compares the
  score ranking, a low-cost screen and copied net returns adjusted for
  short histories. Inspect weekly differences, capital sensitivity,
  costs, turnover and exposure concentration before changing selection.
- The [strategy replay](development.md#strategy-replay) replays all stored
  source fills under changed selection, holding time and exit rules, next to
  the live rules and random portfolios, within a minute.
- The [ranking test](development.md#ranking-test) compares the score with a
  frozen candidate ranking by what copying the wallets earned afterwards, with
  and without BTC's own move. It counts only days after the candidate was
  chosen and changes no score.
- `python -m app.cli.score_backtest` compares the previous UTC day's top
  scores with later outcomes. Both `auto` and `snapshots` require that day's
  row. Explicit `--source recompute` uses assumed base fees and is limited
  by fill retention. Both modes are diagnostics.
- The report shows observed coverage. The JSON file includes missing cutoffs,
  censored wallets and missing top picks. Older snapshots without separate
  current account value cannot provide returns. No current equity lookup
  or lower-ranked replacement fills those gaps.
- Options include `--horizon-days`, `--step-days`, `--top`, `--samples`,
  `--seed`, `--start`, `--end`, `--source` and `--json PATH`.

Important limitation:

- Current scoring ranks observed source-wallet history and feeds the initial
  paper allocation set. Validate it with the score backtest and paper copy
  performance, including latency, slippage, exits, and account-level risk
  controls, before relying on it for live allocation.

### Active Copy Set Rotation

Purpose:

- Promote the best wallets into the active realtime set.
- Apply hysteresis to avoid churn.
- Keep exit-only wallets in realtime until copied positions are closed.

### Position Classification

Purpose:

- Convert fills into actions:
  - open
  - add
  - reduce
  - close
  - flip

Shared paper and live planning now classifies fills into ordered open, add,
reduce, close, and flip parts through the common trading core.

## Completed Phase 6 Risk and Account Lifecycle

### Risk Engine

What it does:

- Enforces a weekly account-loss percentage, order rate, and price safety.
- Requires a complete fresh reconciliation and an unexpired entry intent.
- Trips breached latching account limits to `exit_only`, cancels unsent entries,
  and writes risk and audit records. The rolling 24 hour loss limit and static
  order constraints reject entries without changing the account status.
- Keeps reduce-only exits available for `exit_only` accounts when the configured
  stopped-mode policy allows them and live trading is enabled globally.

### Settings and Accounts Panel

What it does:

- Exposes the `LIVE_TRADING_ENABLED` state and effective risk limits in Accounts.
- Shows account lifecycle state and supports guarded start, stop, disable,
  close-all, reconciliation, and archive workflows.
- Shows enabled accounts with degraded reconciliation as `entries paused`,
  including the exact failed components and errors. Exit-only and disabled
  accounts show their persisted lifecycle reason and change time.

### Live Small Mode

Current activation model:

- `LIVE_TRADING_ENABLED=true` is the only global switch for live execution and
  automatic live copy.
- Account lifecycle, reconciliation freshness, idempotency, and configured risk
  limits continue to protect execution correctness and exposure.
- No acknowledgement, arming, global database gate, coin allowlist, or coin
  blocklist is used. The repository default remains `false`, so paper remains the
  default execution layer.
