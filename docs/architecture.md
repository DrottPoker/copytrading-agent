# Architecture

The system is split into a FastAPI backend, reusable Python worker loops, a
Next.js dashboard, local Postgres as source of truth, and Redis for runtime
events/cache.

```mermaid
flowchart TD
  HL["Hyperliquid API and WebSocket"] --> TradingWorker["Trading worker"]
  HL --> MaintenanceWorker["Maintenance worker"]
  HL --> Backend["FastAPI backend"]

  TradingWorker --> Postgres["Local Postgres"]
  TradingWorker --> Redis["Redis runtime events"]
  MaintenanceWorker --> Postgres
  MaintenanceWorker --> Redis

  Backend --> Postgres
  Backend --> Redis

  Frontend["Next.js dashboard"] --> Proxy["Next API proxy"]
  Proxy --> Backend
  Redis --> Backend
  Backend --> Frontend
```

## Root Structure

```text
copytrading-agent/
  backend/
    app/
      api/
      core/
      db/
      integrations/
      schemas/
      services/
      workers/
    config/
      app.json
      discovery.json
      live_trading.json
      paper_trading.json
      pool_fill_import.json
      prune.json
      scoring.json
      trading.json
  frontend/
    src/
      app/
      components/
      lib/
      types/
    config/
      app.json
  docs/
  infra/
  docker-compose.yml
  .env
```

## Backend

The backend exposes the API used by the dashboard and workers.

Current responsibilities:

- Health checks.
- Wallet CRUD.
- Manual discovery import trigger.
- Historical fill import.
- Fill listing.
- Paper trading summary.
- Live-ready generic trading account registry.
- Realtime event streaming through Server-Sent Events.
- Redis and Postgres integration.
- Dashboard Basic Auth for every route except `/health` and `/ready`.
- Database-backed job locks for discovery, pool import, scoring, and pruning.

Important folders:

- `backend/app/api`: FastAPI routes.
- `backend/app/services`: business logic.
- `backend/app/integrations`: external clients for Hyperliquid and Redis.
- `backend/app/db`: SQLAlchemy models, sessions, and Alembic migrations.
- `backend/config/app.json`: non-secret app/runtime settings.
- `backend/config/discovery.json`: discovery source, filter, backfill, and promotion settings.
- `backend/config/live_trading.json`: live trading enablement and guardrails.
- `backend/config/trading.json`: shared paper and live copy policy.
- `backend/config/paper_trading.json`: paper copy simulation settings.
- `backend/config/pool_fill_import.json`: pool reimport and shared fill import settings.
- `backend/config/prune.json`: wallet cleanup and pruning thresholds.
- `backend/config/scoring.json`: scoring windows, weights, and penalty settings.

## Worker

The monitor worker supports explicit roles through `WORKER_ROLE`:

- `all`: starts both trading and maintenance loops in one process.
- `trading`: starts realtime subscriptions, copy execution, copy recovery, and
  live reconciliation.
- `maintenance`: starts discovery, pool reimport, scoring, and pruning only.

Docker Compose runs `trading-worker` and `maintenance-worker` as separate
services and sets `WORKER_RUN_IN_API_PROCESS=false` on the backend container.
Before starting loops, each runtime acquires renewable capability leases in
`job_locks`. The keys are `worker_runtime:trading` and
`worker_runtime:maintenance`; an `all` worker must own both. Lease renewal is
fail-closed. Renewal calls have a deadline shorter than the TTL. A renewal
timeout or lost owner sets the shared stop signal before canceling the runtime,
so intake, heartbeat, and all supervised loops stop before lease release.
After a container replacement, the new process waits and retries in-process when
the previous lease has not expired yet. This avoids restart loops and stacktraces
during normal handover. Compose gives worker containers a 40 second stop grace
period so the configured 30 second drain can release leases and durable claims
before forced termination.

Every long-running loop is registered with a named supervisor. Unexpected loop
exit updates runtime state, records the error, waits for the configured restart
delay, and restarts it. Workers update heartbeat rows in `settings` with a stable
process instance id, owned capabilities, per-loop state, restart counts, latest
progress, and realtime queue depth, capacity, and drop count. Ops derives worker
health from both heartbeat freshness and the actual loop payload.

Long-running maintenance jobs still take job-specific rows in `job_locks`, so
manual API triggers and workers do not run the same operation concurrently.
Active jobs renew their TTL at least every 30 seconds. A job lock whose
`updated_at` has not advanced for 90 seconds is stale and can be taken over
without waiting for its longer safety TTL. A failed scoring stage reports
failure to its caller, and score-dependent prune does not run after that
failure.
Long-running operation status is also stored in `settings`. Status writes use a
short transaction with an advisory lock and row-level locking so progress
updates do not overwrite each other when API and worker activity overlap.
Manual scoring start checks the durable `wallet_scoring` lock instead of trusting
a stored `running` flag indefinitely. A recently queued run gets a short race
grace, while an older running status without an active lock can be replaced by a
new background run.

Operation status reads use the same durable lock as a watchdog. An older
`running` or cancellation-requested status without an active owner is
transitioned to `interrupted` or `canceled`, so the dashboard cannot remain
stuck after a process exit.


Trading worker responsibilities:

- Refresh paper allocations and select up to `max_realtime_wallets` wallets from
  that same allocation result, for paper and live alike
  (`select_realtime_slot_sources`). The copy candidates get the slots first;
  retained sources, which only hold copied exposure (open paper or live
  positions, or unresolved live exit lifecycle rows), take the slots that
  remain. A retained source keeps its copies reduce only, with or without a
  slot. Without copy processing the worker monitors open-position sources
  first, then wallets by polling tier.
- Follow the exits of retained sources without a slot with the exit watcher
  (`copy-exit-watch`, every `trading_copy_exit_watch_seconds`, default 5).
  Every pass reads the source's `clearinghouseState` for each dex behind its
  copied markets, at exit priority. When a watched position shrinks, closes, or flips, or
  when a source is first watched, the watcher imports the source's fills since
  its last complete poll through `userFillsByTime` and requests paper and live
  copy recovery for that source. A failed import keeps the change for the next
  pass, and so does one that stopped at its page limit. A reduced position
  counts as handled only once the import returned a fill from after the last
  unchanged observation (the `time` of that account state): the position
  changes before the fills API shows the fill, and an import can store older
  fills without it. While the fill is missing the watcher still requests
  recovery, which closes the copies of a source that went flat from the
  source state, and imports again on the next passes. After three imports
  without the fill (`MISSING_FILL_ATTEMPTS`) it logs a warning and leaves the
  fill to the pool fill import. The watcher reads which sources hold a slot
  from the allocation snapshot of the realtime loop. When that snapshot is
  overdue, older than two subscription refreshes or never stored for that
  long, the realtime loop is stalled, so the watcher follows every source
  with open copies until a fresh snapshot arrives, logs the change, and
  publishes a system event. The watcher may use at most `trading_copy_exit_watch_max_budget_share`
  (default 0.25) of the info request budget its process draws from: when a
  pass has more polls than that share covers at the configured interval, the
  next pass waits longer (`exit_watch_interval_seconds`), and the worker logs
  the interval when it changes. The watched wallets and the current interval
  are stored in `copy_exit_watch_state` and shown as `exit_watch` monitor
  status; a slowed watch counts as fresh for three of its own intervals. A
  close and a reopen to at least the old size between two passes looks
  unchanged; the pool fill import brings that close minutes later.
- Check the desired realtime subscription list every
  `realtime_subscription_refresh_seconds`; keep the current WebSocket open when
  the list is unchanged. A changed list is applied on the open connection:
  `unsubscribe` for wallets that left, then `subscribe` for wallets that
  joined, each with the exact subscription object, so wallets that stay keep
  their acknowledgement and their fills keep flowing. The loop reconnects only
  when a refresh finds wallets still unacknowledged, and closes the connection
  when no wallet is left. WebSocket `error` channel messages are logged as
  warnings.
- A desired slot and actual monitoring are separate states. `hasRealtimeSlot`
  means the allocator selected the source. `isRealtimeMonitored` and
  `monitorStatus = "monitored"` are emitted only after Hyperliquid acknowledges
  that wallet's `userFills` subscription. Assigned sources are `connecting`
  until acknowledged and `offline` when the realtime loop has no current
  connection. A top candidate without a free slot is `waiting` with
  `sourceStatus = "waiting_for_slot"`. With live trading enabled, an
  outside-top-10 source retains slot intent only for open live exposure.
- The realtime loop persists connection state on transitions and every
  subscription refresh. State older than three refresh intervals is treated as
  disconnected. If every requested wallet is not acknowledged within one
  refresh interval, the worker reconnects instead of leaving the set in an
  indefinite connecting state. The worker writes `wallet_monitoring_stats`
  snapshots in the same transaction as subscription state changes and only for
  acknowledged wallets, so waiting time and downtime do not count as monitored
  time.
- Subscribe to Hyperliquid `userFills` over WebSocket.
- Subscribe to Hyperliquid `allMids` over WebSocket and maintain a short-lived
  price cache for copy execution.
- Store snapshot and realtime fills in Postgres.
- On each snapshot, import the fills between the wallet's last complete poll
  and the snapshot before recovery runs, so a restart or dropped connection
  leaves no hole that recovery would miss.
- Persist every valid non-snapshot WebSocket fill in the durable execution
  payload even when the same wallet fill was inserted first by polling. The
  database inserted and duplicate counts stay accurate, while copy execution
  remains idempotent through the account and source-fill order key.
- Place committed paper execution payloads on a bounded realtime inbox wakeup
  queue. Place live source fills on a separate bounded wakeup queue backed by
  `live_copy_work`. If either queue is full, the durable database row remains
  claimable without Redis or the in-process wakeup.
- Both execution consumers claim durable Postgres work before an idle wait and
  poll again every five seconds when no local wakeup arrives. Local queue items
  wake the consumers immediately, while the bounded poll recovers from worker
  restarts and lost wakeups.
- Simulate paper copies for non-snapshot fills from scored allocation wallets.
- Submit live copy orders for non-snapshot fills when live trading and live copy
  execution are enabled.
- Run copy recovery on startup, snapshots, and the configured periodic recovery
  interval. Overlapping snapshot recovery attempts defer quietly while the
  account or global recovery lock is already owned.
- Live-copy recovery is lifecycle-aware. It establishes one baseline per live
  account/source pair, claims one durable state per planned source-fill part,
  and processes only due candidates that are newer than the baseline or overlap
  an owned source position. Baseline IDs and same-timestamp arrivals only scope
  recovery candidates, not entry permission. Completed dispositions are filtered
  before the query limit, so a historical prefix cannot starve new fills.
- Reconcile enabled live accounts when live trading reconciliation is enabled.
  Accounts already executing or reconciling are reported as deferred, not
  failed, and are retried by the next interval.
- Recover pending or uncertain live order outbox rows and resume unfinished
  live close-all operations before normal account reconciliation.
- Publish presentation events to Redis Streams through a best-effort boundary.
  Raw fill, result, and error events are published after the corresponding
  durable paper or live execution path. Redis failure never fails fill
  persistence or trading work, and Redis latency cannot delay an entry decision
  or block the next durable item without bound.
- Claim durable realtime execution payloads from Postgres. The local bounded
  queue only wakes the consumer and can be rebuilt after any restart.
  At most two independent sources run concurrently per trading worker.
  One slot always remains available to non-snapshot work when catch-up
  occupies the other. The oldest due message for a wallet keeps its place
  while locked or waiting for the snapshot slot. Among ready source heads,
  a non-snapshot message containing a reduction, close or flip ranks as if
  due one second earlier. This limits overtaking. The hint uses the same
  fill plan as pricing. Older payloads without it keep their original rank.
  The priority changes neither eligibility nor any trading deadline.
  Failed messages in backoff still yield to newer ready work.
  Each claim has a unique owner
  and renews every third of the timeout. Losing ownership interrupts the
  attempt. A restart can reclaim stale work and replay committed parts
  without booking them twice. Live orders retain their separate consumer.

### Execution evidence

The exchange fill time and durable first receipt are separate from queue
admission, claim, pricing, decision and simulation. The price timer wraps
the existing asynchronous pricing call, including its configured delay.
Monotonic durations measure pricing, elapsed time from pricing to decision,
paper decision to simulation and the live submission call. The live dispatch
trace records the call and successful response. Acknowledgment can precede
execution. Interrupted calls may lack a response. Absent clocks stay null.

An insert trigger copies the original paper decision to
`paper_execution_events` in the same transaction. The event survives a retry
or aggregation of the operational row. Grouping by opening ID, source, coin
and side keeps adds and reductions together. The denominator is observed
source openings from flat or flips while following was permitted. A later
fill on the same lifecycle counts once. Skip reasons count individual
events, including events outside that denominator.

`paper_attribution_points` stores account and source exposure at policy and
reset boundaries and retained risk samples, including failures. Boundary
state records pending requests, selection, inventory origin and exit policy,
cash, funding, available marks and trailing loss observations. Unknown
origins and missing marks remain unknown. Both new tables reject updates
and deletes. Storage grows with decision and sampling frequency.
[Offline analysis](development.md#paper-attribution) consumes these records.

Executed paper fills record the position UUID in `raw_payload.positionId`.
An opening assigns its UUID before the first flush. Adds, reductions,
manual closes and liquidation fills retain it, even when the position is
deleted. A reopening gets a new identity. No rule uses this diagnostic.
On retained risk passes, the worker reads allocation activity for held
account and source pairs under the account locks. A valid sample stores
aggregate `selectionExposure`, the configured sample interval and a database
clock reading (`cashThrough`) for comparing posted movements. Missing marks
stay gaps. This observation is independent of the experiment exit timer
and the optional research decision recorder.

Copy execution latency follows the existing processing order.

The realtime execution, live-copy work, and source-state warm-up loops of a
trading worker share one set of execution resources, so a source fill reaches
order submission without avoidable network round trips or repeated database
work.

- One Hyperliquid info client with execution priority and a pooled HTTP
  connection serves both execution consumers, so requests reuse warm TLS
  connections instead of opening one per fill.
- The realtime loop stores every allocation refresh in an in-process snapshot.
  Execution reuses it while it is younger than two subscription refreshes and
  refreshes inline otherwise. Copy recovery always refreshes allocations itself.
- Live-copy work synchronizes source lanes once per allocation version and
  account lifecycle signature. The allocation version changes only with the
  active source set, and the signature covers account key, status, and
  lifecycle version, which are the inputs that decide entry eligibility. Owned
  pairs only grow through entries on already eligible pairs, and the realtime
  wallet refresh still synchronizes every lane each subscription refresh, so a
  skipped repeat never admits an entry or blocks an exit.
- The source cache stores per-wallet, per-DEX clearinghouse snapshots. Only
  pure entry batches with known leverage and margin mode can reuse snapshots
  younger than `trading_copy_source_state_cache_max_age_seconds`. Each entry
  batch verifies wallet mode, market precision and collateral, and reads any
  unified balance again. Mode and spot reads are shared across DEXes within
  that batch. A change in known mode or token forces a new clearinghouse
  read. Reuse never extends the original snapshot lifetime. Exits fetch
  fresh positions.
- Since engine `2026-12-23` the same cache shares the account mode per wallet
  and the market metadata per DEX for the same maximum age, in paper and live.
  Both cost weight 20, ten times a snapshot, and every page of a fill burst
  used to read them again. The age counts from the start of the request. A
  failed or incomplete read is never shared, and a fill in a market the shared
  metadata does not list reads it again.
- The `source-state-warmup` loop refetches the state of active sources with
  open positions every `trading_copy_source_state_refresh_seconds` at
  background priority. Unified entries can reuse these positions. Sources that
  are no longer copied are dropped from the cache.
- The live trading client caches the Hyperliquid SDK exchange per account,
  because creating one loads market metadata over HTTP. After one hour a
  background thread reloads the metadata while the cached exchange keeps
  serving orders, and a failed reload is retried after a minute. An order that
  names a market the cached metadata does not know yet reloads it once
  immediately. Leverage and margin mode are sent only when they differ from the
  last applied value or that value is older than 10 minutes.
- Hyperliquid limits info requests to a weight of 1200 per minute per IP
  address, so the API process and both workers draw from one weight-based token
  bucket in Redis, `hyperliquid:info_budget:<network>`. A Lua script refills it
  by Redis time and takes weight atomically, so every process sees the same
  bucket. Requests use the documented info weights: 2 for `l2Book`, `allMids`,
  `clearinghouseState`, `orderStatus`, `spotClearinghouseState`, and
  `exchangeStatus`, 60 for `userRole`, 20 for other requests, and extra weight
  for large list responses.
- The shared bucket refills `hyperliquid_info_shared_weight_per_minute` (1100)
  and holds at most `hyperliquid_info_shared_burst_weight` (275), the same
  total the two workers had as separate 550 budgets. Background work may only
  take weight while `hyperliquid_info_execution_reserve_weight` (120) stays in
  the bucket. This covers one full `userFillsByTime` reservation. An exit or
  execution read can spend that reserve. A second request may need to wait
  for a refund or refill.
- A list response's extra weight is only known afterwards, so a request
  reserves the weight of a full 2,000-item response up front and returns the
  unused part. The burst capacity must fit both the reserve and the largest
  background reservation.
- When Redis denies an exit or execution read, the same atomic operation
  records the largest pending weight for that priority in the bucket hash.
  Across processes, execution must leave enough for a waiting exit.
  Background requests leave the maximum of the configured reserve and
  both pending weights. Lower priority reads may spend any surplus.
  The protection costs no tokens. A matching or larger grant in that tier
  clears it. Waiters renew it on denial, and it expires after two seconds
  of Redis time without renewal, including after cancellation or a crash.
  This protects one request per tier and does not order same-priority peers.
  Exit and execution waiters sleep at most 100 ms between Redis attempts
  to notice refunds. Background waiters sleep at most one second.
- Within one process, waiting exit and reconciliation reads precede entries
  in both the Redis and local paths. Execution traffic, including exit reads,
  shares the existing reserve across processes. Requests already in flight
  finish normally. Mixed pages use exit priority without reordering fills.
  Research follow-up books use background priority. Context is task-local,
  so simultaneous calls sharing a client retain their own priorities.
- When Redis cannot be reached, or does not answer within two seconds, a
  process falls back to its own local bucket of
  `hyperliquid_info_weight_per_minute` (550), the budget every process had
  before, and tries Redis again after 30 seconds. The timeout is generous
  because it also counts time the event loop spends on other work, which must
  not read as a Redis failure. Set `hyperliquid_info_shared_budget_enabled` to
  false to use the local buckets only.
- Every process measures its own info requests per minute for the last hour:
  weight by priority and request type, request count, time spent waiting for
  budget, and 429 responses. Weight includes the extra weight a response
  reveals. Workers send the summary with each heartbeat, and `GET /ops/health`
  adds the API process and returns the total as `hyperliquidBudget`. Only
  complete minutes are reported, so a running minute never reads low. Each
  process also reports whether it draws from the shared bucket and how often it
  fell back in the last hour; a process outside the shared bucket raises a
  warning.
- Every WebSocket sends a ping after 30 seconds of silence. When nothing, not
  even the pong, arrives within 10 seconds, the connection is treated as dead
  and the loop reconnects instead of waiting on a half-open socket.

Maintenance worker responsibilities:

- Run configured discovery imports every 6 hours by default. A restart keeps
  those times: `load_discovery_start_plan` finds the sources that no import has
  tried within the interval and the candidates an interrupted run left behind, and
  only those are processed at start.
- Import candidates from the Hyperliquid leaderboard screen, wallet app fills,
  vault leaders, and Hyperdash. The leaderboard screen filters every leaderboard
  row locally and takes a capped number of new candidates per run. The wallet app
  source does the same with the users in Hyperliquid's published builder fills.
  It holds one day of files in memory at a time and parses them in a thread, so
  the other jobs of the worker keep running, and
  `import.source_min_interval_hours` keeps scheduled imports from reading it more
  than about once a day. A rejected candidate that a source lists again is
  evaluated again after `import.retry_rejected_after_days`.
- Fetch each source once per run: the leaderboard windows share one
  leaderboard download and one subaccount lookup per master, both vault sources
  share one vault list, and masters checked within the subaccount recheck
  interval are skipped. `discovery_subaccount_checks` records when each
  master's subaccounts were last listed, in the same transaction as the
  candidates they produced.
- Prefilter source candidates and store discovery run history. Several
  sources are unofficial endpoints, so `GET /ops/health` reports each configured source's
  last run, last success, consecutive failures, and empty results, and warns
  when a source fails or returns no wallets. Discovery feeds the pool slowly, so
  a broken source warns but never degrades overall health.
- Backfill approved discovery candidates before they enter the pool.
- Insert candidates that pass backfill quality checks directly into the wallet
  pool, or readmit archived wallets after their cooldown.
- Backfill or incrementally refresh all enabled pool wallets in batches.
- Recalculate scores, refresh stale equity curves, and run configured prune
  rules, which archive matching wallets.

The paper allocation refresh is the source of truth for monitored wallets,
dashboard allocation state, and realtime subscription slots. Live-enabled
deployments use a live-first priority: open live source exposure first, then the
current highest scored eligible copy candidates. Paper-only open exposure stays
eligible for historical fill import and periodic paper recovery, but it does not
displace a live candidate or appear in Live Copy Sources. Paper-only deployments
retain open paper-position sources first. A new top candidate waits only when
open live exposure or higher-ranked candidates occupy every slot.

## Frontend

The dashboard is a Next.js app.

The application shell (`components/shell/AppShell.tsx`) has a sidebar with
three navigation groups: Monitor (Overview, Trading, Activity), Research
(Wallets, Discovery, Analytics), and Infrastructure (System). Narrow screens
open the same navigation from a menu button. `SystemStatusBar.tsx` sits above
every page and polls `/health` and `/operations/status`: it shows the execution
mode, network, dependency health, realtime wallet slots, and running jobs, so
the state of the system is visible from any page.

The design system is defined in `frontend/src/app/globals.css`. Colors are CSS
variables for a light and a dark theme, mapped into Tailwind CSS v4 through an
`@theme inline` block, so utilities such as `bg-surface` or `text-fg-3` follow
the active theme. There is no JavaScript Tailwind config. A small inline script
in the root layout sets `data-theme` before the first paint from the stored
preference or the operating system, and the `dark` variant is keyed to that
attribute. The type scale is in rem, with tables and body text at 14px for the
default 16px root. The text size setting sets `data-text-size` on the root
element, which raises the root size to 17.5px or 19px; every rem based size,
including spacing and fixed column widths, follows it. Fonts are IBM
Plex Sans and IBM Plex Mono from `@fontsource` packages, so builds work without
network access. `.data-table` and `.kv` are the shared table and key-value list
styles.

Shared building blocks live in `components/ui`:

- `primitives.tsx`: server-safe pieces such as `Panel`, `PageHeader`,
  `StatStrip` and `Stat`, `Badge`, `StatusDot`, `Meter`, `Pnl`, `Side`,
  `Callout`, `KeyValues`, and the `buttonClass` helper.
- `client.tsx`: interactive pieces such as `TimeAgo`, `Address` with copy,
  `Tabs`, `Segmented`, `Dialog`, the promise based `ConfirmProvider` and
  `useConfirm`, `Menu`, `RefreshControl`, and client pagination.
- `tone.ts`: the mapping from meaning to color. Green, red, amber, and blue are
  only used for gains, losses, warnings, and work in progress.

Formatting lives in `lib/format.ts` (en-US numbers, a real minus sign, compact
values, relative times, durations) and browser requests in `lib/http.ts`, which
adds readable errors with the proxy request id.

Business logic is kept out of components so it can be unit tested:

- `lib/trading`: account options and summaries, per-account views, copy source
  rows, live position attribution, live copy decisions, and performance
  statistics. Paper and live accounts use the same PnL semantics.
- `lib/attention.ts`: the list of problems shown on the Overview.
- `lib/operations.ts`: background job progress, labels, and manual job
  definitions.
- `lib/events.ts`: event categories and tones for the Activity page.
- `lib/wallets.ts`: wallet status and score component descriptions.

Current pages:

- `/`: Overview with accounts, the wallet pipeline, items that need attention,
  background jobs, top ranked wallets, and recent events.
- `/trading` manages live accounts. `/accounts` redirects here.
- `/research` (Forskning) manages paper accounts and experiments.
  `/paper-trading` redirects here. Trading redirects legacy paper creation
  and known paper account links to Forskning.
- `/research/studies` reads CLI comparison reports in the browser.
- `/research/trials` registers one controlled comparison, tracks its
  progress and displays the review after its frozen window.
- `/activity`: the realtime event stream. `/live-feed` redirects here.
- `/wallets`: the wallet pool and archived wallets.
- `/wallets/[address]`: score explanation, current account state, performance
  periods, and trade history of one wallet.
- `/discovery`: discovery runs, the per-source funnel, and candidates.
- `/analytics`: paper copying of one account in one period, and pool,
  scoring, source, and coin analytics.
- `/system`: Health, Database, and Maintenance tabs. `/ops` and `/database`
  redirect here.

Important folders:

- `frontend/src/app`: routes.
- `frontend/src/components`: page components, with `ui` for the design system
  and `shell`, `trading`, `wallets`, and `system` for page areas.
- `frontend/src/lib`: API, formatting, and view-model helpers.
- `frontend/src/types`: shared TypeScript types.
- `frontend/config/app.json`: non-secret frontend settings.

The dashboard enforces Basic Auth in Next.js middleware before serving pages,
`/api/backend` proxy routes, or any other route except static build assets. The
middleware runs on the Node.js runtime so one in-memory login throttle exists per
frontend process. The shared helpers in `frontend/src/lib/dashboard-auth.ts`
validate production credentials, parse Basic Auth headers as UTF-8, and build the
server-side backend header. Server-side dashboard requests call
`serverApiBaseUrl` with a Basic Auth header from `DASHBOARD_AUTH_USERNAME` and
`DASHBOARD_AUTH_PASSWORD`. Browser requests use `/api/backend`, a Next.js proxy
route that attaches the same backend auth on the server side and streams SSE
responses without buffering.

Server-rendered dashboard data fetches use `serverApiTimeoutMs` from
`frontend/config/app.json`, defaulting to 15000 ms, so slow backend endpoints
cannot block page navigation for minutes. Fetches slower than 2000 ms are
logged by the frontend container for diagnosis.

Overview starts `GET /paper-trading?view=overview` alongside the other
requests. React Suspense lets the navigation, wallet pipeline, jobs and
activity render while market prices arrive. The account rows and attention
checks share the same valuation request. Wallet counts come from
`GET /wallets/overview` and the ranking table requests eight rows in score
order. Wallet links in long tables do not prefetch every detail route.
Timestamps share one timer per update interval and formatted cells reuse
number and date formatters. These optimizations do not cache account data.

The Analytics page reads `GET /analytics` with an `account` and a `period`. The
endpoint returns pre-aggregated rows so the dashboard can render pool coverage,
score buckets, opportunity and risk wallet lists, 30D source and coin
performance, freshness checks, and the paper sections for that one account and
period without issuing many browser-side API requests. Without a known account
it describes the oldest paper account, the first one Forskning lists.
The dashboard sends the account last selected in Forskning or Analytics, which it
keeps in local storage and in the `copyagent_selected_account` cookie so the
server-rendered page can read it.

`backend/app/services/copy_outcomes.py` sorts every skip reason paper stores
into missed, blocked, or nothing to copy, and a test fails when paper can store
a reason it does not know. Paper fills keep the action the copy engine planned
for them in `paper_copy_fills.planned_action`, also on skipped rows, so a skip
counts as a skipped entry or exit. `paper_analytics_service.py` builds the paper
sections; its round trips come from the same reconstruction as the Trading
page, and the capture rate matches each source trade to the paper rows of its
opening fill. The Discovery and Overview pages read
`GET /analytics/discovery-sources` for exact per-source funnel counts. A wallet
counts as durable for its source when `archived_at`, or now for a wallet still in
the pool, is at least `DURABLE_WALLET_DAYS` after its candidate's
`promoted_at`. That is the moment of admission, while `last_backfilled_at` is the
end of the fetched fill window and can lie well before it. A wallet that returns
from the archive, through discovery or by hand, starts a new stay with a new
`promoted_at`, so archived time never counts.

## Data Stores

### Postgres

Postgres is the source of truth.

It stores wallets, fills, positions, scores, active copy set state, copy signals,
copy trades, risk events, settings, job locks, and audit logs.

Tables by area:

- Source wallets: `watched_wallets`, `wallet_fills`, `wallet_positions`,
  `wallet_monitoring_stats`, `source_trades`, `source_trade_links`,
  `source_trade_ignored_fills`, and `source_trade_sync_states`.
- Scoring and discovery: `wallet_scores`, `wallet_score_snapshots`,
  `wallet_equity_metrics`, `discovery_import_runs`,
  `discovery_wallet_candidates`, and `discovery_subaccount_checks`.
- Copy set and signals: `active_copy_wallets`, `copy_signals`, `copy_trades`,
  and `risk_events`.
- Live trading: `trading_accounts`, `trading_positions`, `trading_orders`,
  `trading_order_dispatches`, `trading_fills`, `trading_funding_payments`,
  `trading_account_cash_flows`, `trading_account_performance_snapshots`,
  `trading_reconciliation_runs`, `trading_close_all_operations`,
  `trading_close_all_items`, `live_copy_source_states`,
  `live_copy_fill_states`, `live_copy_work`, and `realtime_execution_inbox`.
- Paper trading: `paper_trading_accounts`, `paper_copy_allocations`,
  `paper_positions`, `paper_copy_fills`, `paper_funding_payments`, and
  `paper_account_equity_snapshots`.
- Runtime: `settings`, `job_locks`, and `audit_logs`.

Migrations live in `backend/app/db/migrations/versions`. The current head and
the upgrade procedure are in [deployment.md](deployment.md).

Trading accounts carry lifecycle version, status change time, reason, and
optional archive time. Financial and idempotency
children use account key and account type foreign keys with restricted deletion,
so archive retains the execution ledger.

`wallet_fills` is the largest table. It is optimized as an append-heavy fact
table: rows have a real UUID primary key, dedupe is enforced by wallet address
and non-null external fill ID, and timestamp indexes support wallet detail,
scoring, stats, and source trade reconstruction queries. Raw fill payload
storage is limited to configured fields needed for later signal classification.
By default, historical and realtime fill ingestion stores perp fills only.
Historical import counts `targetFills` after this filter, so a 10k target means
up to 10k stored perp fills even when raw Hyperliquid pages also contain spot
fills.
The System page Database tab also exposes per-index storage and usage stats from Postgres,
so index cost can be reviewed before changing schema. Dashboard stats use a fast
fill summary by default, based on Postgres table estimates, source trade sync
state, and materialized source trades. Use `GET /database/stats?exact_fill_stats=true`
only when an exact `wallet_fills` scan is needed for diagnostics. Manual fill
retention cleanup deletes old unprotected `wallet_fills`, old closed
`source_trades`, and old `source_trade_ignored_fills` in batches. It protects
active, realtime-slot, copy-enabled, active-allocation, open source-position,
open paper-position, open live-position, in-flight-order, and top scored
wallets. Deleted space becomes reusable after vacuum, but total database file
size may not shrink immediately on managed Postgres.
The System page Maintenance tab also has ignored-fill cleanup. It deletes raw fills that were
classified as pre-existing-position adds or close-only fills and are not needed
for reconstructed source trades. Unmatched close fills are kept when they line up
with a materialized source-trade close, so source trades can still be rebuilt
from retained raw fills.

Wallet deletion, pruning, and retention share one explicit dependency and
protection policy. Wallet-owned research and materialization rows are deleted
in dependency order. Discovery candidates and completed paper or live execution
records are classified separately and retained. Every destructive path checks
protection again immediately before mutation, and direct wallet deletion returns
`409` while a protection remains. The database also enforces copy signal, copy
trade link, and trading fill order relationships with foreign keys. Invalid
legacy references are repaired by the migration before the constraints are
created.

### Redis

Redis holds presentation runtime state and the shared Hyperliquid request
budget. It is not an execution queue or a trading source of truth.

Redis event delivery is best effort and may be delayed or unavailable, so it
cannot determine whether durable trading work is claimed or processed. Postgres
owns execution work, ordering, leases, and recovery instead.

It is used for:

- A bounded Redis Stream, `events:stream:v1`, for recent versioned events.
- Server-Sent Events replay through the Redis stream id and `Last-Event-ID`.
- Pub/sub compatibility channels for connected runtime consumers.
- The shared Hyperliquid info request budget. Without Redis each process falls
  back to its own local budget, so trading continues.

Worker publication has a timeout and catches Redis failures. Presentation events
can be delayed or omitted while Redis is unavailable, but committed fills,
execution, reconciliation, and recovery continue. The legacy `events:recent`
list is read only as a compatibility fallback when the stream is empty.
`/health` and `/ready` report Redis as degraded but remain HTTP-ready while
Postgres is healthy. Redis is therefore not a Compose startup dependency for
the backend or workers.

Redis can be rebuilt from Postgres and Hyperliquid history. The stream is capped
to recent events and is not an audit ledger.

Job locks are stored in Postgres, not Redis, so duplicate prevention survives
Redis restarts and shares the same transactional dependency as wallet data.

## Config Model

Tweakable non-secret config lives in backend and frontend config files:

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

The backend config files are grouped by operational area:

- `app.json` owns non-secret runtime defaults such as worker mode, capability
  lease TTL, supervisor restart delay, shutdown drain window, realtime wakeup
  queue size, inbox claim timeout, retry backoff, the shared and per-process
  Hyperliquid info weight budgets, Ops and backup status monitoring, dashboard auth
  enablement, wallet pool page limit, network, and shared infrastructure
  settings.
- `backup.env` owns the automated Postgres backup interval and retention.
- `discovery.json` owns source discovery, candidate filtering, backfill quality
  checks including the equity drawdown limit, promotion, and the archived-wallet
  readmission cooldown.
- `database.json` owns manual database maintenance defaults such as fill
  retention days, retention batch size, max rows, and protected top scored
  wallets.
- `live_trading.json` owns live execution guardrails, entry intent TTL,
  reconciliation freshness, min-order wire buffer, rolling daily and weekly
  loss, drawdown from peak, per-source loss, order rate, and reduce-only
  behavior.
- `trading.json` owns copy policy shared by paper and live copy, including the
  source count, equal-weight allocation budget, exposure caps, minimum copy
  notional and rounding, price drift guard, live mid-price cache settings, and
  the source account state cache age and warm-up interval.
- `paper_trading.json` owns paper-only simulation settings such as simulated
  fees, simulated slippage, simulated latency, recovery cadence, order book
  fills, funding, liquidation, paper loss limits, and the paper risk loop
  cadence. The paper loss limit thresholds are the live ones from
  `live_trading.json`.
- `pool_fill_import.json` owns scheduled pool reimport and shared fill import
  storage and market-filter settings.
- `scoring.json` owns scoring schedule, score windows, equity history refresh,
  weights, ratio spans, thresholds, copy-size inputs, sample shrinkage, and
  penalties.
- `prune.json` owns the prune rules that archive wallets.

Secrets, connection strings, deployment identity, and the single live trading
activation switch live in `.env`:

- `POSTGRES_DB`
- `POSTGRES_USER`
- `POSTGRES_PASSWORD`
- `DATABASE_URL`
- `DATABASE_URL_DIRECT`
- `REDIS_URL`
- Hyperliquid private key and wallet address
- `LIVE_TRADING_ENABLED`
- dashboard auth credentials
- VPS dashboard host value used by Caddy

Docker Compose builds `DATABASE_URL` and `DATABASE_URL_DIRECT` for app
containers from `POSTGRES_*` and the local `postgres` service. Direct database
URLs remain available for non-Compose runs and external Postgres migrations.
Docker Compose injects only process-specific wiring such as `APP_ENV`,
`WORKER_ROLE`, `SERVER_API_BASE_URL`, and database service URLs. Normal
non-secret settings belong in the config files and must not be duplicated in
`.env`.

Repository defaults use mainnet market data and keep live trading and automatic
live copy disabled. `LIVE_TRADING_ENABLED=true` is the only global execution
switch. The live adapter's market-policy function currently permits every market
supported by Hyperliquid metadata.

The Phase 6 migration chain preserves financial children, reconstructs only unambiguous
missing account parents as disabled archived placeholders, and stops for manual
review on account-type conflicts or unsafe duplicate live routes. After upgrade,
restart both worker roles and the backend. Migration `a7d3e9f1c5b2` removes the
obsolete global entry-control table.

Wallet fill timestamps and ingest latency use `BIGINT`. This allows historical
snapshot fills to retain their full source-to-ingest age without overflowing a
32-bit millisecond counter.

## Deployment Security Boundary

The browser reaches the backend through the same-origin Next.js proxy. The proxy
reconstructs the public request origin from Caddy's trusted
`X-Forwarded-Host` and `X-Forwarded-Proto` headers, rejects cross-origin
mutation requests before forwarding them, replaces client authorization with
server-side Basic Auth, and sets the upstream origin to the backend origin. The
VPS Compose file exposes only Caddy, so browsers cannot bypass this trusted
proxy boundary and reach the frontend container directly. Caddy also overwrites
`X-Real-IP` with the TCP peer address, which the login throttle uses to identify
clients. The backend
independently validates `Origin` for authenticated `POST`, `PUT`, `PATCH`, and
`DELETE` requests against same-origin and configured CORS origins. These paired
origin checks form the CSRF boundary for browser mutations. Command-line clients
without an `Origin` header still authenticate through Basic Auth.

Backend and frontend images run as non-root users. Compose applies read-only root
filesystems, explicit writable `tmpfs` mounts, `no-new-privileges`, and drops all
Linux capabilities for application containers. Redis has its own healthcheck
but does not gate backend or worker startup. Caddy applies HSTS on the VPS and
content-type, frame, referrer, and permissions headers at the edge.

Migrations run in a one-off `migrate` service that receives only database and
dashboard settings, not the Hyperliquid key. The backend and workers depend on
its successful completion. Every service rotates its Docker logs, and the
infrastructure images are pinned to exact versions.

Production live trading signs only with a Hyperliquid API wallet, which can
trade but cannot withdraw. `live_signer_service.py` derives the signer address
from the configured key, asks Hyperliquid `userRole` whether it is an agent
approved by the account's wallet address, and stores the answer without the key
in `trading_accounts.config_payload.liveSigner`. Reconciliation refreshes it at
most hourly, account start forces a check, and a failed request keeps the last
answer. Account start and the live entry gate read the stored answer, so the
order path makes no extra network call.

## Test Architecture

Fast unit tests run without external services. Tests marked `integration` use
the disposable Postgres and Redis services in `docker-compose.test.yml`. The
integration path migrates an empty database to Alembic head, checks the database
schema and revision, exercises real dependency health and wallet API requests,
and runs failure-oriented live trading and cleanup characterization tests.
Known defects assigned to later phases are strict expected failures. They must
be converted to normal regression tests when the owning implementation phase is
completed. Property-based tests with Hypothesis cover the pure order helpers:
exchange price and size rounding, minimum order adjustment, adverse slippage,
close sizing, flip planning, and client order IDs. Frontend tests use Vitest,
jsdom, and Testing Library, with the time zone pinned to UTC.

Live trading tests replace collaborators with `patch_live` from
`tests/fakes/live_modules.py`, which applies the replacement to every live
module that uses the name. A new live module must be added to its list.

GitHub Actions runs three jobs. `backend-quality` runs Ruff lint, Ruff format
check, mypy, `pip-audit`, and a compile check. `backend-tests` migrates a fresh
Postgres database and runs every backend test with coverage. `frontend` runs
ESLint, TypeScript, Vitest with coverage, `npm audit` for production
dependencies, and the production build. Every check step runs even when an
earlier one fails, so a single run reports all problems. Dependabot proposes
weekly npm and pip updates and monthly GitHub Actions and Docker image updates.

Docker Compose also runs `postgres-backup`, a lightweight Postgres container
that executes `pg_dump` immediately at startup and then every 24 hours by
default. Dumps are written to `backups/postgres`, and `GET /ops/health` reads that mounted
directory for backup freshness. `infra/prune-backups.sh` owns the retention rule for
both these dumps and the one each deployment writes: a number of days of
history plus the few newest dumps.

## Data Flows

### Historical Fill Import

```mermaid
sequenceDiagram
  participant UI as Dashboard
  participant API as FastAPI
  participant HL as Hyperliquid Info API
  participant DB as Postgres

  UI->>API: POST /wallets/{address}/fills/import
  API->>HL: userFillsByTime for the oldest page of the window
  API->>HL: userFills and earlier windows when the first page is full
  HL-->>API: historical fills
  API->>DB: insert the newest contiguous fills with dedupe
  API-->>UI: inserted and duplicate counts, stored span
```

Hyperliquid's `userFillsByTime` returns the oldest 2,000 fills of a range, and a
busy wallet can have tens of thousands of fills in 90 days. Reading forward from
the oldest fill used to stop at the page limit weeks before now, and later
polls continued from the time of that import, so the newest weeks were never
stored. The importer now reads one page forward, which covers most wallets,
and otherwise anchors on the newest page from `userFills` and reads back in
windows sized by the fill rate. A window cut short by the page budget is
dropped, so the stored fills always run without a gap from `historyStartMs` to
now. A wallet's `last_polled_at` is the end of the stored span, so the next poll
continues exactly where the stored history ends.

`python -m app.cli.repair_fill_gaps` repairs history stored by the old reader.
It finds, per wallet, the longest gaps between consecutive stored fills and
between the newest stored fill and `last_polled_at`, reads each gap again
oldest first, and stores the missing fills. A quiet period costs one light
request. Inserted fills advance `fill_revision`, so the next scoring run
rebuilds the affected trades. `--include-archived` also repairs archived
wallets, which may have been archived on incomplete history.

### Pool Fill Import

```mermaid
sequenceDiagram
  participant Worker as Monitor Worker
  participant API as FastAPI
  participant HL as Hyperliquid Info API
  participant DB as Postgres

  Worker->>DB: select enabled wallets due for refresh
  Worker->>HL: userFillsByTime full backfill or since last poll
  HL-->>Worker: historical fills
  Worker->>DB: insert fills with dedupe and update last_polled_at
  Worker->>DB: recalculate wallet scores
  Worker->>DB: run configured prune rules
  API->>DB: manual trigger via POST /wallets/fills/import-pool?force=true
```

The maintenance worker runs pool reimport 60 minutes after the previous run
finished, by default. It imports all due pool wallets across configured
batches. A wallet promoted from discovery starts with `last_polled_at` at the
end of its candidate backfill window, so its first pool import is incremental.
Scoring runs only when that import persisted new fills, and sharp pruning runs
only after successful scoring when `wallet_prune_worker_dry_run` is `false`.
Manual pool reimport forces a refresh regardless of `last_polled_at` and still
deduplicates overlapping fills.

Long-running discovery import, pool reimport, and scoring runs have a unique
operation run ID stored with their progress payload. A cancel request updates
the durable operation status instead of terminating an API process. The worker
checks that request between safe units of work, rolls back the current
uncommitted wallet, and records `canceled`. Completed source-trade wallet
checkpoints remain committed. Progress updates preserve an accepted
cancel request, while a later run gets a new ID so stale cancellation state
cannot stop it.

### Fill Retention Cleanup

```mermaid
sequenceDiagram
  participant UI as Database Page
  participant API as FastAPI
  participant DB as Postgres

  UI->>API: POST /database/fills/retention-cleanup?dry_run=true
  API->>DB: count old unprotected fills and materialized source rows
  API-->>UI: candidate counts and protected wallet count
  UI->>API: POST /database/fills/retention-cleanup?dry_run=false
  API->>DB: delete old unprotected wallet_fills in batches
  API->>DB: delete old closed source_trades and ignored fills
  API->>DB: clear source trade sync state for affected wallets
  API-->>UI: deleted counts and remaining candidates
```

Retention cleanup is manual and uses a database-backed job lock. The default
retention window is 90 days, matching the default pool import and candidate
backfill windows. The default scoring window stays 60 days. Source trade sync
state is cleared for affected wallets so the next scoring run or wallet detail
request rebuilds source trades from retained fills.
Ignored-fill cleanup is a separate manual action. It has its own job lock, runs
as dry-run by default, and only deletes raw ignored fills that are not required
for source-trade reconstruction.

### Wallet Current State

```mermaid
sequenceDiagram
  participant UI as Dashboard
  participant API as FastAPI
  participant HL as Hyperliquid Info API
  participant DB as Postgres

  UI->>API: GET /wallets/{address}/stats
  API->>DB: read known perp dex prefixes from stored fills
  API->>HL: perpDexs
  API->>HL: clearinghouseState default plus known perp dexes
  API->>HL: spotClearinghouseState
  HL-->>API: perp positions by venue and spot balances
  API->>API: aggregate perp equity and positions
  API->>DB: upsert positions if all perp state fetches succeeded
  API-->>UI: fills stats plus current state
```

Wallet detail pages show current unrealized drawdown from live perp state.
The score's equity drawdown comes from the wallet's portfolio equity curve and
includes unrealized PnL. Realized drawdown comes from reconstructed closed
trades and is only used as a fallback when equity history is unavailable.

### Wallet Scoring

```mermaid
sequenceDiagram
  participant Worker as Monitor Worker
  participant UI as Dashboard
  participant API as FastAPI
  participant HL as Hyperliquid Info API
  participant DB as Postgres

  Worker->>API: periodic scoring service call
  UI->>API: POST /scores/recalculate/start
  API->>DB: summarize fill count, recency, and liquidations
  API->>DB: compare wallet fill_revision with source trade revision
  API->>DB: stream and checkpoint source_trades for changed wallets
  API->>DB: load materialized source trade metrics
  API->>HL: portfolio for stale equity curves, highest scores first
  API->>DB: upsert wallet_equity_metrics
  API->>DB: load cached account modes
  API->>HL: fetch live perp state, and userAbstraction only when the cached mode is stale
  API->>DB: upsert wallet_scores and the daily wallet_score_snapshots row
  API-->>UI: score run summary
  UI->>API: GET /wallets
  API-->>UI: wallets ordered by score
  UI->>API: GET /scores/{address}/detail
  API-->>UI: detailed component explanations for wallet scoring modal
```

`wallet_fills` insert and delete statement triggers increment
`watched_wallets.fill_revision` in the same transaction as the mutation.
`source_trade_sync_states.fill_revision` stores the revision used for the last
successful reconstruction. A mismatch selects that wallet for refresh before
the fill table is aggregated, so unchanged wallets do not participate in the
expensive reconstruction scan. A concurrent mutation advances the watched
revision and therefore remains pending for the next pass even if it commits
during an active scoring run.

Each changed wallet is read through a server-side cursor with a 5,000-row fetch
batch. The service reports progress and checks cancellation every 25,000
relevant fills. Materialized trades and sync state are committed after each
wallet, so later failures resume from the next changed wallet. The read uses
the index on wallet address and timestamp and sorts each wallet's fills by
external fill ID. Two partial indexes that once served this read and the
latest non-liquidation activity were dropped: more than 99% of the fills met
their conditions, so each was a copy of the plain index and together they
used 1.1 GB.

Raw fill scoring work is intentionally narrow. Fill count, first fill, latest
non-liquidation activity, and liquidation event boundaries come from
`wallet_fills`. All trade-level PnL, ROI, concentration, activity-window, and
realized-drawdown metrics come from `source_trades`. This avoids redundant global
window sorts over the multi-million-row raw fill table.

Risk score combines realized reconstructed-trade risk with current open perp
drawdown and margin stress when `scoring_current_drawdown_enabled` is true.
Current drawdown is stored as `wallet_scores.current_drawdown_pct` with
`wallet_scores.current_drawdown_status`. Margin stress is stored as
`wallet_scores.open_position_stress_pct` and is calculated from live unrealized
loss, margin usage, and notional exposure. Unified wallets use unified USDC from
`spotClearinghouseState` as account value; standard wallets use perps account
value. Live current drawdown can consume the full risk component, and severe
current drawdown also caps the final score. This prevents wallets with perfect
realized win rates from ranking highly while they carry large unrealized losses.
If live state is incomplete or account value is zero, the scoring run keeps the
history-only risk component and applies the configured missing-state penalty.
The account mode is cached on `watched_wallets` for the configured refresh
interval, because `userAbstraction` weighs 20 against 2 for a perp state read.
A zero account value with the cached mode triggers a fresh read, and a failed
read falls back to the cached mode. Mode updates are written in a savepoint, so
a failed cache write never fails the scoring run.
Scoring only checks default perp plus dexes already observed in stored fills, so
full HIP-3 discovery remains limited to single-wallet current-state views.
The live-risk phase has a configured total runtime budget and processes wallets
in descending history-based score order. Completed live checks retain their
current-state metrics. Remaining scorable wallets are persisted as live-state
unavailable with the missing-state penalty, so a slow upstream cannot prevent
score persistence or the following prune stage. Batch progress refreshes the
operation status while the run is active.
By default, current drawdown risk penalty starts at 5 percent and reaches full
penalty at 75 percent. The final score cap starts at 25 percent current drawdown
and reaches zero at 100 percent.
Consistency score measures repeatability and evenness, not profitability or win
rate. It uses profit distribution, largest-win dependency, closed-trade ROI
stability, downside ROI stability, active-day regularity, and max inactive gap.
Profit distribution is calculated from winning closed trades as effective
winning trades, `1 / sum(profit_share^2)`, divided by the number of winning
trades. Win rate and profit factor remain reference stats outside the
consistency component.
The score ranks wallets by their own history. Copies are sized from the source
wallet's equity, so the wallet's return and drawdown on its own equity describe
what a proportional copy follows, while return on traded notional ignores how
much of its equity a wallet puts at risk.

Equity history comes from the Hyperliquid `portfolio` endpoint. The service
pairs account value with cumulative PnL from `perpMonth`, adds the finer
`perpWeek` points for the latest days, and builds a time-weighted return from
PnL changes divided by the preceding account value. Deposits and withdrawals
change account value but not PnL, so they never count as returns, and the curve
includes unrealized PnL. Unified accounts whose perp account value is zero fall
back to total account history. A curve needs `equity.min_points` funded points
and `equity.min_coverage_days` of coverage. Results are stored in
`wallet_equity_metrics`, refreshed at most every `equity.refresh_hours` for at
most `equity.max_wallets_per_run` wallets per run, highest stored score first,
and failed reads retry after an hour. A refresh failure never blocks scoring.

Profitability combines the 30 day equity return (50%, full score at
`profitability.equity_return.full_score_at`, 30%), capped average trade ROI
(20%), and median trade ROI (30%), both ROI inputs reaching full score at
`profitability.roi_score.full_score_at`, 2%. Return on traded notional and absolute net
PnL are shown as reference data only. Without equity history the equity return
input scores zero.
Recency score uses the latest non-liquidation trading fill in the scoring
window, not only the latest closed reconstructed source trade. Open, add,
reduce, close, and flip fills count as activity, while liquidation fills are
excluded so liquidation events do not create a positive freshness signal.
Risk subtracts the equity-curve drawdown (no penalty up to 5%, full 35 points
at 40%), falling back to the realized closed-trade drawdown only when equity
history is unavailable. It also subtracts adds into losing positions: the share
of closed-trade entry notional added while the position was at a loss, which
reveals averaging down that closed-trade statistics hide (no penalty up to
`risk.underwater_adds.penalty_start_ratio`, 20%, full 35 points at 60%).
Reconstruction records this per trade in
`source_trades.underwater_add_notional_usd`. Loss ratio costs up to 25 points
and losing rate up to 10, less than averaging down, since a wallet that never
closes a loser scores well on both. Live drawdown, margin stress, and forced
exits also subtract.

Copyability measures whether trades are practical to follow at our size. Each
closed trade's entry notional is scaled by our per-source allocation divided by
the wallet's equity. The allocation is the copy capital times the equal
source share; the capital is the live account equity when live trading is
enabled and `copyability.reference_equity_usd` otherwise. Inputs are the share
of trades that reach the live minimum order at our scale, the median and 25th
percentile copied trade size relative to the minimum order, execution
simplicity, and forced-exit fill ratio. When less than
`copyability.small_copy_cap.min_ratio` (50%) of trades reach the minimum order,
the final score is capped proportionally from 45 down to 0, because rounding
those trades up to the minimum would overweight them heavily. Very large
wallets whose trades map to cents at our size therefore cannot rank into the
copy set.

Cost coverage caps wallets whose edge is too thin to copy. Reconstruction
records the realized entry and close notional per coin
(`WalletScoreMetrics.traded_notional_by_coin`), the same trading that produced
the realized PnL. After reconstruction, scoring reads the fee terms of the
HIP-3 markets among those coins through the shared `MARKET_FEE_SCHEDULE` and
prices every traded dollar at the taker fee paper charges on that market
(`paper_fee_usd`) plus `copyability.cost_coverage_cap.slippage_bps`. Cost
coverage is the gross realized PnL, before the wallet's own fees, divided by
that cost; the copy pays its own fees, so the wallet's fees would otherwise
count twice. Below `copyability.cost_coverage_cap.min_ratio` (1.5x) the final
score is capped proportionally from `copyability.cost_coverage_cap.max_score`
(45) down to 0. The cap drops a score below the copy floor in one step, so a
wallet that is already an active copy source
(`watched_wallets.copy_eligibility_started_at`, the marker the rank margin of
the copy set uses) is capped only below
`copyability.cost_coverage_cap.retain_ratio` (1.2x), and has to reach the
minimum ratio again once it has been dropped. Scoring reads the marker as
`WalletScoreMetrics.copy_source`; a retain ratio above the minimum has no
effect. The cap is not a weighted copyability input, so it leaves the
copyability component unchanged, and the detail modal lists it as an input
with the `cap` effect. Changing it changes which wallets rank into the copy set, for
paper and live alike, so it is not a parity gap. The scoring settings are part
of the copy policy fingerprint (see `copy_policy.py`), so a changed threshold
starts a new policy.

Sample size is handled by a minimum of 20 closed trades (sample cap and
low-sample penalty below it) and by shrinkage: profitability, consistency, and
risk scores are pulled toward the neutral score 50 in proportion to missing
credibility, which reaches full credibility at 40 closed trades. Penalty caps
for low sample, stale trading, negative PnL, open-only activity, and missing
live state are configurable.

Every scoring run upserts one `wallet_score_snapshots` row per wallet and day
with the score, component scores, trade count, equity inputs, account value,
copy-size ratio, and cost coverage. These daily summaries retain only the last score.
Ignored fills are kept as diagnostic reconstruction metadata and do not reduce
wallet score.
Forced exits are scored inside Risk and Copyability, not as a separate
final-score penalty. Risk includes forced-exit severity, which compares
liquidation-tagged close notional with reconstructed entry notional. Copyability
includes forced-exit fill ratio, which compares liquidation-tagged reconstructed
close fills with total reconstructed close fills. Profitable forced exits still
count as these signals because exact liquidation behavior is difficult to copy.
Materialized `source_trades` rows store liquidation flags, liquidation fill
count, and liquidation notional so wallet source trade history can tag affected
closed trades.
Wallet detail pages use `GET /scores/{address}/detail` for the Detailed scoring
modal. The endpoint recalculates the current wallet score from the same
materialized trade metrics, then returns gross score, penalty, final score
before caps, live risk score cap, sample cap, small-copy cap, cost coverage
and its cap, sample credibility, equity inputs, component weights, weighted
scores, and input-level
explanations for each scoring part. Profitability, risk, and copyability scores
are computed from the same detail items the modal shows, so the explanation
cannot drift from the score. The modal is explanatory only and does not write
scoring data.

### Decision history and score diagnostics

With `DECISION_HISTORY_ENABLED=true`, each scoring transaction writes a
`score_runs` generation and `score_run_members` for the observed pool.
Each current score references its own generation. The run records the scoring
clock, calculation completion, policy, engine and fee inputs. Members retain
feature values, breakdowns, source sync revisions, freshness timestamps,
admission and rank. The cutoff is the scoring reference time. Inputs can
arrive during calculation. Only a later observed allocation can establish
that this generation was available. The feature snapshot cannot recover
the exact receipt time of every historical input.

`selection_frames` capture changes at allocation refresh, including ordered
eligibility, exact score links, retention, dropped sources, actual slots,
monitoring, source epochs, paper account epochs and observed live status.
The effective time is the allocation decision. Observation follows the
refresh. These are lifecycle observations at refresh boundaries. Transient
changes between refreshes may be invisible. Database triggers reject
updates and deletes on all three history tables. Manual wallet removal
preserves audit evidence, including addresses. No old rows are inferred.

The [prospective study](development.md#decision-studies) freezes the selected
wallets and a seeded sample of the remaining eligible pool. It replays
recorded executions, funding, quotes and paper decisions under an explicit
clock. It measures the source strategy for newly observed positions.
Re-simulating alternative copy policies requires additional execution data.

`python -m app.cli.strategy_replay` compares copy rules offline. Its export
streams wallets, daily score snapshots and perpetual fills of every scored
wallet with `COPY` from one read-only snapshot. The run rebuilds each source
position, mirrors it late at the last traded price and marks it daily, coin by
coin to bound memory. Gross profit and turnover stay apart, so one set of
copies serves every rule, cost and random portfolio of a run. See
[strategy replay](development.md#strategy-replay).

Its `ranking` command judges rankings on the same copies. `replay_measures.py`
computes the frozen candidate from what was known as each day began, and
`replay_ranking.py` compares it and the stored score with later results. The
market's move is taken out by subtracting what each copy would have made held in
BTC, counted from trade to trade while the copies are built. The date the candidate was chosen and the conditions it has to meet
are constants, so a run cannot pick them after seeing the outcome. See
[ranking test](development.md#ranking-test).

`python -m app.cli.score_backtest` is diagnostic. Both `auto` and `snapshots`
use only the previous completed UTC day's score, excluding late rewrites.
Explicit `recompute` uses reconstructed closes before the cutoff, available
prior snapshots, configured reference capital and assumed base fees. These
historical cohorts can mix policy generations. The diagnostic requires the
previous day's current account value and censors pre-existing positions,
unresolved trades and absent entries. The ranking is fixed before checking
coverage. Missing top outcomes suppress the top return. Incomplete pool
coverage suppresses the seeded random comparison.

The [ranking study](development.md#ranking-study) reuses the decision
frame and hash chain with a separate protocol. It freezes every eligible
rank independently of active subscriptions. One public observer collects
fills, marks, oracle prices and market funding for all groups. Offline
replay streams each week once, computes a delayed equity path per wallet
and combines synchronized paths for the two rank groups and 1,000 frozen
draws. No portfolio requires its own worker. This diagnostic never changes
production selection, sizing or trading state.

[Study D](development.md#diversification-study) optionally extends the
ranking header. During enrollment, a read-only replay of the preceding
week marks known source quantities at each receipt. It retains aligned
hourly returns and normalized signed market exposure for the newly selected
ten. The header includes prior evidence hashes, coverage, pair statistics,
connected groups, stress scenarios and starting weights. The observer
and report recompute the plan from these frozen inputs. Forward replay
computes each selected path once and combines the synchronized values
under three allocations. This adds no subscriptions or per-group workers.

[Study E](development.md#selection-study) uses the same prior-week
cutoff and receipt checks. A single pass through the tape advances
independent normalized slots at three capital levels. Each applies the
entry floor in USD. Enrollment embeds prior copy outcomes, family labels,
exclusions and three frozen selections per tier. The offline report
revalidates each selection, replays the union of picks, checks linked
week hashes and compares synchronized portfolio values. No score runs,
copy allocations or paper accounts are written by this study.

[Controlled trials](controlled-trials.md) run only on an opted-in paper API.
The API lifespan owns the research loop independently of the monitor role.
Every ten seconds it tries to lock the running trial row in a repeatable
read transaction. Concurrent workers skip a locked row. The next due time,
latest observation and chain head commit together. PostgreSQL rejects
protocol edits, concurrent active runs and updates or deletes of raw
observations. Each weekly tape starts with its frozen enrollment, followed
by numbered records. Replay verifies the chain, spools one block to a
temporary file and evaluates synchronized portfolios off the event loop.
B and C reuse the paired study enrollment, attribution and report services.
The stop path locks and verifies each enrolled paper activation before
using the ordinary account controls. No live execution service is involved.

Deeper fill history exists outside the API. Hyperliquid publishes node data in
the requester-pays S3 bucket `hl-mainnet-node-data`: `node_fills_by_block` has
every fill grouped by block with the trading wallet's address, and the older
`node_fills` uses the same fill format as the API. Reading it needs an AWS
account, and the requester pays the transfer. The system does not import it
yet; an API import keeps up to 10,000 of a wallet's newest fills per run.
Hyperliquid's `hyperliquid-archive` bucket only has order book snapshots and
asset contexts.
Wallet list and wallet detail responses expose `poolRank`, which is calculated
from the latest stored wallet score ordering and is independent of realtime
monitor slots.
The scoring job lock uses a 30 minute TTL and renews while scoring is active, so
a killed scoring process does not block future runs and a healthy long scoring
run does not expire mid-run.

### Source Trade Detail

```mermaid
sequenceDiagram
  participant UI as Wallet Detail
  participant API as FastAPI
  participant DB as Postgres

  UI->>API: GET /wallets/{address}/source-trades
  API->>DB: refresh materialized source trades when fills changed
  API->>DB: load source_trades and source_trade_ignored_fills
  API-->>UI: closed trades, open trades, ignored-fill summary
```

### Discovery Pool Admission

```mermaid
sequenceDiagram
  participant Worker as Monitor Worker
  participant Stats as Hyperliquid Stats Data
  participant HL as Hyperliquid Info API
  participant DB as Postgres
  participant Redis as Redis

  Worker->>Stats: Fetch leaderboard, builder fills, vault, and Hyperdash discovery sources
  Stats-->>Worker: source candidates
  Worker->>DB: upsert discovery candidates with dedupe
  Worker->>DB: run source-metric prefilter
  Worker->>HL: portfolio for each accepted candidate
  Worker->>DB: reject on equity drawdown, return, or unknown account size before any fill is fetched
  Worker->>HL: userFillsByTime for candidates that pass the equity checks
  HL-->>Worker: recent perp fills
  Worker->>DB: insert fills, reconstruct source trades, and run the trade checks
  Worker->>DB: reject copies too small or too costly by the score's own caps
  Worker->>DB: store the equity curve for candidates that pass
  Worker->>DB: insert approved candidates into wallet pool or readmit archived ones
  Worker->>DB: mark their backfill as the first pool poll
  Worker->>Redis: publish discovery import/backfill events
```

Admission and score share their measurements. `load_candidate_trade_metrics`
selects the trades with `wallet_trades_in_window`, which counts the same trades
as `load_materialized_wallet_trades` does for a scoring run, and
`measure_copy_fit` in `wallet_score_service` runs the score's own steps for copy
size and copy cost. A candidate is rejected when `small_copy_score_cap` or
`cost_coverage_score_cap` would cap its score, since a capped score stays below
the copy minimum. `test_admission_measures_a_candidate_exactly_as_the_score_does`
compares the two on a real database. Two inputs are known only to a scoring run:
the live positions, and the live account value that replaces a missing equity
curve.

### Wallet Pool Pruning

Rule-based pruning archives wallets instead of deleting them, so the selection
can be evaluated later and losing wallets do not disappear from the record.
Archiving sets `watched_wallets.archived_at` and `archive_reason`, disables the
wallet, and removes its current `wallet_scores` row. Reconstructed trades, score
snapshots, and equity metrics are kept, and materialized trades of archived
wallets are never rebuilt, so their history survives raw fill retention.
Archived wallets leave the pool list, scoring, polling, realtime selection, and
copy allocation. `GET /wallets?archived=true` lists them, and enabling an
archived wallet returns it to the pool. Discovery treats an archived wallet as
new again after `promotion.readmit_archived_after_days` (30); if it passes the
quality checks it is readmitted to the pool. If it fails, the rejected candidate
row holds it back for `promotion.readmit_recheck_hours` (24), so the imports in
between do not download the same history again. Manual wallet deletion still
deletes.

- `POST /wallets/prune-all` is the dashboard-facing pruning entrypoint.
- Orphan-fill pruning deletes stored fill data whose wallet address is no longer
  present in `watched_wallets`.
- Zero-fill pruning archives polled wallets that have no stored fill rows at
  all.
- Stale-fill pruning archives polled wallets with stored fills when their latest
  fill is at least the configured inactivity window old. The default is 30 days.
  It requires a poll after that inactivity window elapsed, so stale cleanup does
  not archive wallets solely because their local import state is old.
- Minimum closed trades pruning archives scored wallets with fewer than 20
  closed trades.
- Drawdown pruning archives non-active, non-copy wallets whose equity-curve
  drawdown is at or above `rules.max_drawdown.max_equity_drawdown_pct` (50%).
- Low-score pruning archives polled, scored wallets whose reconstructed closed
  trade count is at least the configured minimum and whose final score matches
  the configured cutoff in `backend/config/prune.json` (40 trades, below 55).
- Current drawdown is not part of `POST /wallets/prune-all`. It is handled by
  wallet scoring and paper allocation filters during normal operation. The
  standalone `POST /wallets/prune-current-drawdown` endpoint remains available
  for isolated maintenance.
- All pruning rules use the shared protection policy. Sources with active copy
  state, active paper allocations, open source, paper, or live positions,
  legacy open copy trades, or non-terminal trading orders are excluded. Orphan
  fill pruning applies the same policy even if the `watched_wallets` row is
  missing.
- Protection is rechecked immediately before archiving or deleting.
- Manual wallet deletion removes all rows classified as wallet-owned, including
  monitoring, source-trade sync, ignored-fill, score snapshot, equity metric,
  and inactive allocation rows. Discovery candidates and completed execution
  history are preserved.
- Pruning no longer adds wallets to the discovery ignore list; the archive
  cooldown prevents an immediate re-add instead.

### Realtime Monitoring

```mermaid
sequenceDiagram
  participant Worker as Monitor Worker
  participant WS as Hyperliquid WebSocket
  participant DB as Postgres
  participant Redis as Redis
  participant UI as Dashboard

  Worker->>WS: subscribe userFills
  WS-->>Worker: snapshot or realtime fills
  Worker->>DB: commit fills and execution inbox row
  Worker->>Worker: enqueue inbox wakeup
  alt queue has capacity
    Worker->>DB: claim oldest due inbox row
  else queue is full
    Worker->>DB: poll and claim the durable inbox row
  end
  Worker->>DB: execute live then paper copy
  Worker->>DB: delete success or schedule retry
  Worker-->>Redis: best-effort XADD presentation event
  UI->>API: GET /events or /events/recent
  API->>Redis: XREAD from Last-Event-ID or XREVRANGE recent
  API-->>UI: live event stream
```

### Paper Copy Simulation

```mermaid
sequenceDiagram
  participant Worker as Monitor Worker
  participant PriceCache as Mid Price Cache
  participant HL as Hyperliquid Info API
  participant WS as Hyperliquid WebSocket
  participant DB as Postgres
  participant Redis as Redis
  participant UI as Dashboard

  Worker->>DB: load top scored paper allocation wallets
  Worker->>WS: subscribe userFills for selected wallets
  Worker->>WS: subscribe allMids for default and requested dexes
  WS-->>PriceCache: allMids updates
  WS-->>Worker: non-snapshot source fill
  Worker->>DB: insert wallet fill with dedupe
  par Fetch source state
    Worker->>HL: clearinghouseState for source perp equity
  and Fetch execution price
    Worker->>PriceCache: fresh mid after configured latency
    PriceCache-->>Worker: websocket_mid or cache miss
    Worker->>HL: HTTP allMids fallback on cache miss
  end
  Worker->>HL: l2Book for the fill coin
  Worker->>Worker: shared copy decision, paper risk gate, and IOC book fill
  Worker->>DB: update paper account, position, and fill rows
  Worker->>Redis: publish paper_copy event
  Worker->>DB: recover missed paper fills after restart or snapshot
  loop every paper_copy_risk_check_seconds
    Worker->>HL: metaAndAssetCtxs, fundingHistory and candidate books
    Worker->>DB: equity snapshots, funding, liquidations, and exit-only latch
  end
  UI->>API: GET /paper-trading?view=research&account={account_key}
  API->>DB: load paper state
  opt include_market_prices=true
    API->>HL: current market prices for open paper positions
  end
  API->>API: compute unrealized PnL and per-account source-wallet PnL
  API-->>UI: accounts, allocations, positions and selected account wallet PnL and fills
  UI->>API: GET /paper-trading/accounts/{account_key}/performance
  API->>DB: equity snapshots and round trips since the last reset
  API-->>UI: equity curve, drawdown, trade statistics, newest round trips
  UI->>API: POST /paper-trading/accounts
  API->>DB: create disabled dashboard-managed paper account
  API-->>UI: refreshed paper trading summary
  UI->>API: POST /paper-trading/accounts/{account_key}/reset
  API->>DB: reset account balance counters and record the reset time
  API-->>UI: refreshed paper trading summary
  UI->>API: POST /paper-trading/accounts/{account_key}/stop
  API->>DB: disable new entries and adds for that account
  API-->>UI: refreshed paper trading summary
  UI->>API: POST /paper-trading/accounts/{account_key}/close-all-and-stop
  API->>DB: disable new entries and adds for that account
  API->>HL: current market prices for that account's open paper positions
  API->>DB: close each open paper position in its own transaction
  API-->>UI: refreshed paper trading summary, or 409 naming positions left open
  UI->>API: POST /paper-trading/positions/{position_id}/close
  API->>HL: current market price for that paper position
  API->>DB: apply slippage, fee, realized PnL, and close fill
  API-->>UI: refreshed paper trading summary
  UI->>API: POST /paper-trading/sources/{source_wallet}/close
  API->>HL: current market prices for that source's open paper positions
  API->>DB: close every open paper position for the source
  API-->>UI: refreshed paper trading summary
```

Paper and live share one decision module, `copy_decision.py`, described in
[Shared Copy Decisions](#shared-copy-decisions). Its entry sizing uses
`plan_entry_sizing` in `trading_core.py`. Each copied source gets an equal share of the allocation
budget (10% each for the default ten sources, a 100% budget). The target position is allocation /
source perp equity times the source position after the fill, taken from the
fill's `startPosition` plus its size. Orders are placed at the source fill, and
each entry targets the gap. The default opening rounds up to the minimum.
The planner limits adds to the proportional fill plus one minimum before
exchange lot rounding and the minimum buffer. Exposure caps
apply to notional, not margin, and to entries only: 3x the source allocation
per source, 3x account equity in total, 1.5x account equity net in the entry's
direction (long minus short for a long entry), and 0.5x account equity per coin
by default. `entry_exposure_room` returns the smallest room and the cap that
set it. Each engine fills an `EntryExposure` with the four amounts, valued at
mark: paper from its positions at the mark price, live from the larger of its
attributed and exchange positions plus unfilled entry orders. Sizing equity is
at mark too, cash plus unrealized PnL in paper and the account value in live.
Exits keep the proportional close ratio.
Valid source perp equity is required for opens and adds only. Reduce, close, and
flip-close parts are processed against existing paper positions even when the
current Hyperliquid source state reports zero or unavailable perp equity after
the source has exited. An entry needs verified DEX metadata and USDC collateral
(token 0). Standard sources use the per-DEX account value. Unified sources
use the single USDC total from `spotClearinghouseState` regardless of perp
value. Portfolio margin and other unverified modes cannot increase exposure.

When current drawdown scoring is enabled, paper allocation only selects top
score wallets whose latest `wallet_scores.current_drawdown_status` is `ok`.
Since engine `2026-12-31` it also leaves out wallets whose stored
`watched_wallets.user_abstraction` is a mode that entries refuse. Selection and
entries share the allowlist `COPYABLE_MODES` in `hyperliquid_account_mode.py`, and
live reads its sources from the same allocations.
The trading worker reads source per-coin leverage from Hyperliquid `clearinghouseState`
and uses `notional / leverage` for margin accounting. Increases require positive
integer leverage and a known cross or isolated mode in both engines.
When live mids are enabled, a WebSocket
`allMids` cache is used first. HTTP `allMids`, dex-specific `allMids`, and then
`metaAndAssetCtxs` are used as fallbacks for stale or missing cached prices.
When a `dex:COIN` fill misses cache, the worker requests a matching dex-specific
WebSocket `allMids` subscription so later fills can use cached prices.
For isolated HIP-3 positions, Hyperliquid `marginSummary.accountValue` can equal
isolated position equity and move with `totalMarginUsed`, so it should not be
read as a stable wallet cash balance.
Both engines use `order_precision.py` to normalize the limit, size and
minimum plus buffer before checking all four exposure limits again. Live
checks remaining capacity with reservations before dispatch. Both engines
value new orders at the higher of limit and observed mid. Live rejects
SDK precision changes. A retry needs the original sizing record and the
same source mode, DEX, token and lot size. Reduce-only exchange rounding
and missing-data retries are documented in `PARITY_GAPS`.

`tradeIntent.sizing` stores the proportional order and position targets,
normalized order notional, positive excess, estimated taker fee and margin
as a share of equity. Paper execution, live responses and reconciled fills
record executed notional, excess and margin share. The share estimates
initial margin. Entries carry a stable `policyFingerprint` for the engine,
configuration and experiment rules. A separate `inputFingerprint` covers
the selected source score and ranks, allocation, reference capital, equity,
exposures, observed price, side, market identity, precision and fee terms
under that policy. It identifies sizing inputs only. It cannot reconstruct
the upstream score or a historical order book. Losses can exceed that amount. Exchange fees and realized
results come from the fills. See the exchange
[price and size rules](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size).

Paper execution starts the
configured latency while source account state is fetched in parallel, then
prices from live mids when enabled. Opens and adds are skipped when their
adverse observed drift exceeds the configured max drift limit. Favorable price
drift is allowed and recorded as 0 bps. Exits in both engines bypass the drift
guard so price movement cannot strand copied exposure. New open or
add fills are admitted only when their durable first observation is within
`trading_copy_max_entry_age_seconds` of the source timestamp, so snapshot or
recovery entries cannot open exposure minutes after the source traded. A separate
`trading_copy_max_decision_age_seconds` deadline counts queue and pricing
time through the entry decision. It also applies on live retries with a
recorded source clock. Both deadlines leave reductions and exits alone. Live copy stores stale-entry
decisions in the per-fill lifecycle ledger and links a `TradingOrder` only when
the result is a terminal order-level decision. Each pre-submit decision stores
its decision time and exact reason, including source or total allocation
exhaustion, reconciliation state, source account state, and submit validation
failures.

Live-copy scheduling uses `live_copy_work` as the single durable ownership
boundary for realtime and recovery. Realtime ingestion inserts one unique work
row in the same transaction as a newly stored source fill. Startup, snapshot,
and periodic recovery only enqueue missing candidate fills into the same table.
They do not call live execution through an independent path. Claims are
committed before Hyperliquid I/O, canonical source ordering is stored with each
work item, and transient failures return the item to a durable retry schedule.
The pre-barrier terminalization pass only claims entry parts whose source fill
is already stale. Fresh entries remain unclaimed until the normal execution
pass, which gives each fresh part one lifecycle claim and prevents a self-owned
`processing` lease from blocking that same work item.

The execution path does not run full account reconciliation before evaluating a
fresh entry. It consumes the latest authoritative reconciliation snapshot and
lets the dedicated reconciliation loop refresh exchange state. Entry submission
still enforces reconciliation completeness and maximum snapshot age, and it
enforces the entry-intent TTL from actual local intent construction to exchange
submission. A retryable order retains its original construction time instead of
renewing the TTL on each retry.
Before a `TradingOrder` exists, the same configured TTL bounds preparation from
the entry part's immutable first processing claim. An unresolved entry becomes
the terminal no-order decision `live_entry_preparation_expired`; reduce and
close parts are not expired by this pre-intent deadline. Once an order exists,
its original `created_at` and the normal intent-expiry path remain authoritative.
An exit from a source without an attributed position is ignored without retry
when another source currently owns that market. Truly incomplete or conflicting
lifecycle proof remains retryable and never creates an order until ownership is
proven.
The renewable `live_execution:{account_key}` fence is shared by order
submission, reconciliation, and margin-setting synchronization. A busy fence is
a transient coordination result, not evidence of another visible fill. A fully
validated entry that cannot submit because the fence is busy is persisted as
`skip:live_execution_busy` with its complete pre-dispatch intent. Retry reuses
the original logical order ID, size, notional, leverage, margin mode,
limit price, and creation time without requiring a fresh source leverage read,
then rechecks current price drift and the normal account, lifecycle,
reconciliation, risk, and capacity gates. The original TTL is never renewed;
expiry becomes `live_entry_intent_expired`.
`LiveCopyFillState` stores explicit execution-claim, processing-start, and
decision timestamps. These are Python wall-clock values and are not derived
from PostgreSQL transaction-scoped `now()` values.

Paper fees use
Hyperliquid's base perp taker fee by default, 0.045%, because paper execution
models immediate taker-style fills rather than resting maker orders.
`market_fees.py` scales it per market as the exchange does: a HIP-3 market
charges `max(1, scale) + scale` times the base rate for its
`deployerFeeScale`, and a tenth of that in growth mode. `MarketFeeSchedule`
reads both from the `meta` of each HIP-3 perp dex once an hour, keeps the last
terms when a read fails, and retries after a minute; a market whose terms were
never read pays the base rate. Entries, exits, liquidations, manual closes,
and recovery closes all charge through `paper_fee_usd`. Funding,
liquidation, order book fills, and the paper loss limits are described in
[Paper Risk and Market Simulation](#paper-risk-and-market-simulation).
Stored paper position notional and margin represent simulated entry exposure.
Adds increase stored margin by the new fill margin, and partial closes reduce
stored margin proportionally. Current notional is calculated separately from mark
price, for unrealized PnL and for the exposure caps.
For paper positions, entry delay uses the actual simulated opening clock
minus source time. A legacy position without that clock has unknown delay.
Live open position summaries expose the same
source-to-open delay by matching stored live open fills back to the copied
source wallet fill timestamp. Exchange aggregate live position rows reuse the
matching source-position delay when available and the dashboard labels that
aggregate-row value as source-to-exchange. Realtime live-copy execution runs
before paper-copy simulation so live orders do not wait for paper latency or
paper-only bookkeeping.
Live reconciliation anchors an exchange aggregate position to the earliest
matching copied source position. This prevents reconciliation from cutting off
valid fills in the current position lifecycle. Open-position add counts include
only actual `add` executions and exclude the initial open and a new position
created by a flip.
When multiple source fills have the same timestamp, paper-copy processing orders
close and flip-close fills first by descending source `startPosition` before
falling back to the fill id. This keeps large split exits deterministic.

Paper copy state is durable in Postgres. Trading worker restarts keep existing
`paper_positions` and `paper_copy_fills`, retain source wallets with open paper
positions in the copy allocation set, and run recovery after worker start,
WebSocket snapshots, and the configured periodic recovery interval. Recovery
rotates through sources with active allocations, open positions or unfinished
work. The oldest attempted source runs first, with open exposure first on ties.
Each turn tries up to 25 pending exits before one discovery page of up to
1,000 inputs by default. Exit retries, page processing and source-flat checks
can proceed independently when another step fails.

The first window starts five minutes before the earlier of the oldest open
position and the effective copy start. Existing rows have revision zero.
An insert or correction registers the newest ingestion revision in
`paper_fill_changes`. A short per-source ingestion lock waits for writers
before reading the high-water mark. Later revisions enter the next window,
including fills older than the last source timestamp. Pages follow source
time, market, close priority, start position and numeric then textual fill ID.
The same key breaks ties across pages. A source cursor and its pending inputs
commit together before pricing. Only the matching generation can be cleared
with the decisions. Account key, source, fill ID and part index enforce
idempotency across restarts. New decisions also record the balance epoch
and effective activation time. Historical decisions keep their original values.

Recovery checks entry age again at decision time using the configured maximum.
The live queue retains its own admission policy. Old exits remain eligible for
the original position. A retryable skip stores its input and position ID.
Closing that position clears the retry link even after wallet fill retention.
A replacement cannot inherit the retry. Partial IOC fills still require the
separate remainder work described in the trading audit.

The paper summary reports pending exits, oldest waiting times, age of the
oldest staged source event, the ratio of fully duplicate inputs to discovered
inputs and the largest consecutive page failure count. Dashboard alerts
identify waiting exits and stalled sources.

- Live-copy recovery uses its per-account/source baseline and per-fill state
  ledger instead of rewinding from the oldest open live position. Completed
  dispositions are excluded before the recovery limit, while overlap for owned
  live positions keeps their exits recoverable. Stale entries become terminal
  decisions; unavailable source state or execution prerequisites use bounded
  retry state and do not create fake live order rows.
Paper-copy mutations also take a Postgres advisory transaction lock per source
wallet. That serializes realtime fill processing, recovery reconciliation, and
manual closes for the same source exposure.
The paper fill worker checks for an eligible account by key and commits any
allocation updates before requesting prices. It also finishes the inventory
read before fetching missing prices. After pricing it locks eligible accounts
in key order and reads the current source selection time. A cached selection
cannot authorize a new entry once that time has been cleared. Existing
positions can still close. Recovery checks only position IDs present before
the source observation, so a replacement waits for the next pass.

The research quality page requests `GET /paper-trading/quality` with
optional `left` and `right` account keys and `days` from 1 to 30. A
read-only repeatable-read transaction selects up to two unarchived accounts
for detail. Each decision sample uses the newest 10,000 rows after the
latest reset within the window, including legacy rows without an epoch.
One extra row detects truncation, which disables matching. Funding and
equity use the whole selected window after reset. The browser receives
aggregates without source addresses, order books or raw payloads.

Realtime paper deliveries consisting entirely of single-part entries use
ordered groups targeting at most 72 account decisions. The initial eligible
account count is a sizing hint. Every group keeps all accounts for one fill
together even when more than 72 accounts qualify. A group reads current
inputs through the normal caches, locks accounts in key order and commits
before the next one. Other workers can run between groups. If processing
fails, retry the original delivery. Existing decision keys suppress booked
parts. Mixed deliveries, flips, closes, recovery pages and retry sets retain
their transaction boundaries. The decision deadline still uses source time.

Evaluation starts at an offset derived from the first ordered signal's hash
and rotates by one account per source fill across group boundaries. With
stable membership each account leads once per cycle. The zero-based
`diagnostics.accountTurn` measures evaluation order. Scoping and deduplication
can leave gaps in the recorded turns. Account locks remain in key order.
The initial lock check permits one refresh of expired risk quotes outside
the transaction, then reacquires the locks. Entry checks still require
fresh prices before and after the risk calculation. An account's locked
portfolio supplies ownership, sizing and unrealized source loss for a
single decision. Each decision reads it again to see earlier mutations.

The session can retain objects across commits. A row lock alone leaves those
objects stale. Locked reads of paper accounts and positions use
`populate_existing` to refresh their values before applying changes.
The risk loop also fetches funding rates before locking accounts and positions.
It settles captured hourly inventory under lock, including positions since closed.

The lock order is the source lock, then account rows, then position rows, and
every step that takes the source lock ends its transaction before it returns,
also when it changed nothing. A recovery pass handles source after source on
one session, so a lock carried into the next source would be taken after the
account rows and deadlock with the copy of that source's fills.

Standard paper accounts allow one source per account and market under the
account row lock. Any other material position blocks both opens and adds
with `paper_market_reserved_by_other_source`. Legacy co-owners retain their
own exit rights. Once a single owner remains it can add again. Live also
checks outstanding orders and the exchange account under its dispatch lock.

Only the `share_cross_market` experiment allows same-side cross positions
from several sources. Each keeps its own position. The earliest owner sets
the leverage for joiners. Opposite or isolated positions block sharing.

Successful paper fills also store a `raw_payload.tradeIntent` object from the
shared trading core. That intent contains side, action, size, notional, limit
price, reduce-only state, and deterministic client order id, so live execution
can consume the same planned order shape that paper simulation uses.
Allocation refresh also restores open paper-position sources into
`watched_wallets` as neutral `pool` rows if an earlier prune removed the pool
row.
Retained sources outside the current top 10 keep their allocation record only
for managing existing exposure. They are reduce only in paper and live alike:
they can reduce or close matching copies, a new entry is skipped with
`retained_source_new_position_blocked` (live
`live_retained_source_new_market`), and an add to an open copy is skipped
with `retained_source_add_blocked` (live `live_retained_source_add_blocked`).
Both engines take the rule from `copy_decision.entry_precheck`, and live
checks it again at its final submission gate.
The paper summary reports slot state separately from trade state. Allocation rows
use `monitorStatus` as `monitored`, `connecting`, `offline`, or `waiting`.
Source history rows use `monitorStatus` as `monitored` or `history`.
`sourceStatus` is `trading`, `retained`, `entries_paused`,
`waiting_for_trades`, or `waiting_for_slot`. The Trading page derives the state
per account and adds `not_copied`: a source without a slot and without a
position on the shown account waits for a slot only when its reason is
`waiting_for_realtime_slot`. Any other such source is listed because another
account still holds its positions, and is rendered as `Not copied`. Confirmed WebSocket subscription
state is authoritative for the `monitored` label; accumulated monitoring
duration is historical performance data only. Live Copy Sources begins with
the worker's desired and confirmed wallet sets even when live-account entries
are paused, then supplements them with allocation and open-position sources.
Live source performance metadata aggregates realized PnL and fill count across
the complete source-attributed `trading_fills` ledger. The dashboard divides
that realized PnL by the same wallet's accumulated monitored seconds for the
displayed US$/h rate. It never combines live PnL with a paper-derived per-hour
rate. Copy Sources sorts by allocation-used percentage descending,
followed by used USD, realized PnL, status, pool rank, and wallet-address
tie-breakers. Wallet PnL History sorts by realized PnL descending, followed by
total PnL, pool rank, and wallet address.
Open-position rows sort by durable opening time ascending and use position
identity as a deterministic tie-breaker, so mark updates do not reorder them.
The opening time is shown as a relative time with the full local timestamp on
hover, and the copy delay from the source fill is shown below it.
Dashboard source counters are reduced from the same current source rows as the
table, so source-attributed open positions drive the trading count
even when exchange aggregate positions are preferred in the separate
open-position display.
Paper source rows use the allocations and positions of the selected account;
realized PnL, fill counts, and followed time come from all-time copy history
across paper accounts, and the page says so when more than one paper account
exists. Open source-attributed exposure is `trading` only when it has both
a current realtime slot and entry permission. Otherwise it is retained for
reductions and exits and rendered as `reduce only`. Entry readiness separately
determines whether an empty slotted source is `waiting_for_trades` or
`entries_paused`.
Paper account `enabled` is database runtime state after the account has been
created through the dashboard or API. Forskning creates paper accounts
with a selected USD starting balance. Trading creates live accounts with a wallet
name, optional wallet address, and optional vault address. Empty wallet address
fields use and save `HYPERLIQUID_WALLET_ADDRESS`. Live account keys are
generated internally from the wallet route, so the display name can change
without creating a duplicate route. New live accounts start disabled and reconcile
the exchange wallet snapshot immediately so equity, balance, and open live
positions are visible before trading is started. The live exchange sync
figure can also manually refresh the selected live account snapshot. The
shared workspace adapts paper and live account sources into the same account view
model (`lib/trading/accounts.ts`), so the same panels and tables render the
selected account. `components/trading/TradingWorkspace.tsx` owns refresh,
account selection, lifecycle actions, confirmations, and create-account
orchestration. Headline figures use one PnL semantic for paper and live: net
realized is gross fill PnL minus fees plus signed funding, and total PnL adds
current unrealized PnL. The performance ledger's cash-flow-adjusted PnL
remains a separately labeled account detail.
`components/trading/AccountTransactions.tsx` loads the selected live
account's full external cash-flow ledger independently from the four-second
account summary refresh. It has no manual action and reloads whenever the
account's normal automatic reconciliation advances `lastReconciledAt`.
`components/trading/PerformanceChart.tsx` owns the interactive SVG chart and
`lib/trading/performance.ts` the closed-trade statistics. Each workspace
can change enabled state for one account without disabling other accounts.
Disabled paper accounts are excluded from new entries and adds, but are still
included when an existing open position for the source needs a reduce or exit
fill. Live accounts use `enabled`, `exit_only`, and `disabled` status. The
close-all-and-stop route sets the selected account to exit-only first, closes
open positions for that account, and disables the account only after a fresh
exchange reconciliation confirms no exchange positions remain. Paper close-all
loads one price snapshot and then closes each position in its own transaction.
Each close takes the source lock before the account lock, like the copy engine;
closing every position in one transaction held the account lock while waiting
for the next source's lock and deadlocked with a copy of that source. A
position that cannot close, for example without a price, stays open and is
named in a 409 response while the other closes are kept. Archive requires a stopped, flat paper account.
It hides the account and its generic mirror and disables allocations. The key
and UUID stay reserved. Funding, decisions and cash movements remain auditable.
A reset requires the same flat state and opens a new balance epoch.

Paper cash events are append-only. PostgreSQL journals signed fees, realized
movements and funding when the source row is inserted, in the same transaction.
The account summary compares stored cash to a separate projection in
`ledgerCashUsd`. `ledgerEquityUsd` includes unrealized PnL only when all marks
are present. The worker checks cash before entries and independently sums
events on snapshot passes. Differences above USD 0.01 block entries on that
account and appear in dashboard alerts. Restarting cannot clear the block.
Exits remain available. A full matching check clears the alert. Manual cash
movements require a reference, actor, reason and expected epoch.
Live archival requires a disabled and reconciled flat account.
The summary also exposes `poolRank` and `sourceStatusReason`. `poolRank` is the
source wallet's score rank in the wallet pool, while `sourceStatusReason`
explains why a source is retained or waiting without relying on monitor-slot
ordering. If a source is a valid copy candidate but a specific paper allocation
is inactive, retained allocation rows report `paper_account_disabled` only when
the paper account is disabled. Otherwise they report `allocation_inactive`.
After replay, recovery fetches the source wallet's live perp state. If an open
paper position no longer has a matching source coin and side, paper closes it at
the current simulated market price with normal fee and slippage. Coin matching
uses the same `dex:COIN` alias handling as market data, so HIP-3 prefixed fills
can match unprefixed live position keys.
The dashboard can also manually close an open paper position. Manual closes use
the same simulated current market price, adverse slippage, and fee model, then
persist a normal `close` fill in `paper_copy_fills` so account PnL and source
wallet history remain durable across restarts.
Copy source rows can also manually close all open paper positions for a selected
source wallet across paper accounts. The source-wide close uses the same manual
close execution model and fails without committing if any required execution
price is unavailable.

Paper copy fill rows store source wallet sizing context in
`paper_copy_fills.source_perp_equity_usd`. The API also exposes
`sourceAccountValueUsd` as a read alias for the same value. Current wallet
position snapshots store Hyperliquid `positionValue` in
`wallet_positions.position_value_usd`, while historical fill notional remains in
`wallet_fills.notional_usd`.

### Shared Copy Decisions

Engine `2026-12-20.4` reuses data only within the locked transaction for
a multi-signal realtime page containing single-part openings or adds.
Positions and consumed depth are the same mutable rows each account owns.
Every signal flushes before the next, including cash and funding triggers.
Account rotation never changes lock order. Each fill receives the same
transaction timestamp PostgreSQL would supply and a unique UUID.

The engine recomputes equity, unrealized loss, peak and entry limits per
decision. Daily and weekly snapshot anchors expire when the next snapshot
enters a window. Realized source totals include both endpoints. They expire
when a fee changes them, an old event leaves the window or a future-dated
event enters. A backward clock invalidates both sets of references. Neither
the current mark check nor the final committed source read is cached.
Starting with engine `2026-12-20.7`, close-only realtime bursts also group
their writes per signal. Under the source and account locks each market
retains its position and depth. Pending sizes belong to the position ID
and are read again after any partial fill or skip. A closed position stays
flat for the remainder of the page. Mixed pages, recovery, flips and
existing retries keep their individual reads.

A realtime delivery can wait behind earlier pages until recovery has
decided its fills. Since engine `2026-12-23` each realtime page first drops
the fills that every current account has a final decision on, before it
requests any input, and fills the page with the rest. A close waiting for
a retry is not final. The check takes no lock and only saves requests: the
locked page still settles a decision made in between.

Risk quote cache hits require fresh marks for the requested markets on
each DEX. Concurrent readers share a refresh. On entry-only paper pages
the first locked read checks the actual held markets again. A missing or
stale mark can trigger one refresh outside the locks, followed by a new
locked read. Incomplete valuations still block increases. Mixed pages
do not delay exits for an extra attempt to find missing marks.

Each risk quote request carries its own timing object. For every HTTP
attempt the client waits for its budget grant, records UTC dispatch
immediately before the transport call and measures elapsed transport
time. Only the successful attempt supplies the dispatch time. Cached
quotes retain their original dispatch and receipt times. An older source
timestamp still shortens the usable lifetime.

When there is open inventory the periodic paper risk pass requests
market contexts at execution priority. The worker still gives exits
precedence. The benchmark alone stays at background priority. Fee terms,
hourly rate reads and independent oracle sampling keep their priorities.
After reacquiring accounts and positions in order the pass compares
the current markets and clocks with its preflight. If a market appeared
or a required quote expired, it commits eligible quote observations,
releases locks and rebuilds the market inputs once. The second attempt
has a time limit of one mark lifetime capped at five seconds. The cache
can reuse recent DEX responses. The pass reads inventory again before
settling funding and updating risk. It never waits on the network while
holding these locks.

After a realtime paper batch commits a partial or retryable exit, the
worker wakes the existing recovery loop once per source. Repeated wakeups
coalesce. The queue holds at most 256 paper sources and serves up to eight
due sources per turn in deadline order. If a targeted pass reports an
outstanding exit, it can trigger three more attempts after waits of one,
two and four seconds. A new signal can bring a retry forward. Lock contention
does not spend an attempt. Recovery checks the original position, residual
size and depth already used. Periodic replay remains the durable fallback
after a restart, queue overflow or exhausted attempts.
Live exits continue through exchange reconciliation.

Engine `2026-12-20` checks new openings, adds and the opening side of
flips against committed wallet fills for the exact source and market.
The indexed read starts at the candidate millisecond, includes ties and
uses the canonical source order. A continuous signed position ending at
zero or flipping closes that lifecycle even if the source reopened.
Partial reductions preserve it. Missing or corrected candidates, broken
continuity and more than 512 rows fail closed. These checks do not apply
to reductions or exits. Paper repeats mark freshness checks after the read.

The shared rule uses only data visible to the decision. A receipt awaiting
commit or an exit that arrives later can still race an opening. Live also
checks the current candidate and later fills after order preparation and
before marking each unsent attempt dispatching. Only a ready order with
a pending, unattempted dispatch can be canceled here. Possible submissions
still require reconciliation. No exchange request runs under these locks.

Paper records `diagnostics.sourceCheck` with the observed status, UTC time,
row count, truncation flag and hashed references. A proven close records
`source_position_already_closed` as a policy skip. Inconclusive evidence
records `source_lifecycle_unknown` as a technical miss. Live stores the
same evidence in `executionTrace.sourceCheck` on skipped decisions and
intents. Dispatch evidence uses `dispatchSourceCheck`. Older records
cannot establish visibility.
The [copy audit](audit-measurements.md#reproduce-the-december-20-entry-check)
compares these checks to reconstructed positions separately.

Paper and live copy apply the same rules to a source fill. The code is split so
each engine keeps only its own execution and bookkeeping:

- `copy_signal_service.py` turns a raw wallet fill into ordered fill parts
  (open, add, reduce, close, flip-close), loads and caches source account state
  (perp equity, per-coin leverage, margin mode, and current positions, including
  unified-account USDC), and loads execution and mark prices from the WebSocket
  mid cache with HTTP fallbacks.
- `copy_decision.py` decides what to do with one fill part. `entry_precheck`
  runs the price-free checks: valid source price, no pre-existing source
  position, no opposite copied position, and an active allocation.
  `decide_entry` adds source equity, execution price, entry price drift, and
  the target-position sizing from `plan_entry_sizing`. `decide_close` sizes
  exits from the source close ratio, closes the whole copied position when the
  source no longer holds the coin (`source_position_is_final_close`), and never
  blocks an exit on price drift. Partial closes below the minimum order are
  combined with earlier skipped closes through `aggregate_below_min_close`
  before they are sent.
- `copy_risk_rules.py` holds the account loss rules (rolling 24 hour loss,
  7 day loss, and drawdown from peak) and the per-source loss limit. It imports
  no service modules, so the live and paper services can both depend on it.

Decisions return engine-neutral reason codes. Paper maps them through
`PAPER_DECISION_REASONS` and live through `LIVE_DECISION_REASONS`, which keeps
the historic skip reasons that the dashboards and stored rows already use.
Live defers a missing execution price or source equity for retry instead of
terminalizing the decision, because the live work queue retries; paper records
a skip.

### Paper Risk and Market Simulation

`paper_execution_simulator.py` holds pure functions for the simulated market,
and `paper_risk_service.py` applies them to stored paper state.

- With `paper_copy_order_book_fills`, copied orders, dashboard closes,
  time limits, hard stops and source-flat reconciliation all consume
  `paper_book_depth`. The source and account locks serialize inventory
  changes. Each account gets independent bids and asks per coin. Level
  debits, fills and cash changes commit together. The limit uses the observed
  mid and `live_trading_limit_slippage_bps`. Price and fees use the actual
  simulated volume-weighted execution.
- The [L2 event](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions)
  supplies exchange time without a sequence number. Equal milliseconds
  share depth even across workers. An older timestamp cannot replace it.
  A newer snapshot replaces both sides, which cannot prove actual
  replenishment. Exchange and receipt ages use
  `trading_copy_market_price_cache_stale_seconds`, allowing exchange time
  up to one second ahead. After waiting for locks, refresh expired books
  once outside the transaction and reload inventory. Recheck at execution.
- `raw_payload.paper.orderBookFill` records the limit, prices, timestamps
  and requested, accepted, filled, residual and canceled sizes. Acceptance
  means the simulation had a usable snapshot. An unavailable book accepts
  zero. Explicitly disabling book fills selects `modeled_slippage`.
- Partial source exits reserve only the residual against the position UUID.
  Recovery retains the financial row and writes a linked IOC attempt. A
  repeated close ratio cannot multiply the residual. Position deletion
  invalidates its retries. Dashboard requests stay on the original position.
  Each recovery turn attempts up to 25 manual and 25 copied exits per source,
  further capped by the source page limit. Hard stops remain latched until
  flat and require an explicit restart. Source-flat and time-limit exits
  recheck their own conditions.
- Margin mode: paper positions copy the source's cross or isolated margin mode
  from Hyperliquid `clearinghouseState`. Unknown settings block increases.
- `risk_quotes.py` reads [asset contexts](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals)
  by DEX. Mids reference execution. Marks value positions. Oracles price
  funding. `paper_risk_quotes` keeps the latest receipt, exchange time when
  supplied, asset and collateral identifiers when known, tiers and indicative
  funding. Depth stays separate. The freshness bound covers request start
  through use, plus source time when present. Without a source timestamp,
  exchange-side staleness cannot be measured. A missing mark or tier on a
  required market blocks increases. Exits can proceed independently.
- With `paper_copy_funding_enabled`, `paper_freeze_hours` captures the old
  size for each crossed UTC hour on resize, deletion or a worker sweep.
  The clock starts on database insertion. The next sweep classifies new
  hours against the switch. Previously pending settlements survive a pause.
  A reset supersedes unsettled hours from the previous balance epoch.
- `paper_funding_hours` pairs published `fundingHistory` rates with the last
  fresh oracle received within 30 seconds up to the boundary. This estimates
  the [settlement price](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding).
  Later quotes cannot fill a gap. After one minute the worker requests missing
  rates for up to 64 markets per pass with six concurrent requests and
  retries each missing hour after at least a minute. Unresolved payments
  stay visible. A unique position and hour key prevents duplicate cash
  entries even if the rate arrives after a close. Positive rates debit
  longs and credit shorts. Source loss includes signed funding. Live assigns
  a payment only if one source's reconstructed signed size matches it.
- The trading worker supervises `paper-funding-observer` when paper trading,
  copying and funding are enabled. It starts 30 seconds before a UTC hour
  and repeats at eight-second intervals, normally at 30, 22, 14 and 6 seconds
  before settlement. It joins a window already in progress on startup.
  Each attempt reads distinct held markets and releases the session before
  requesting contexts concurrently by DEX. Each DEX can persist independently.
  Requests share the normal API budget and are bounded by the quote TTL,
  five seconds and the remaining window. An attempt has an eight-second
  deadline. The observer tests freshness at receipt and writes only hourly
  oracle observations. Risk and entry samples remain eligible. The latest
  eligible observation wins until the rate is checked or recorded.
  When a DEX fails or returns incomplete prices, the observer waits one
  second and checks held markets again for that DEX only. It can make one
  such extra request per DEX and UTC hour per worker run, within the same
  eight-second deadline and the original pre-hour observation window.
  The ordinary schedule, API budget and independent rate retries still apply.
  Logs include scheduled and actual starts, held-market discovery time,
  per-DEX requests, receipts, rejection reasons and storage duration.
  A valid sample can leave the row unchanged if a newer observation or
  a rate check won the race. Only committed changes count as written.
  The observer takes no account locks and never creates payments. The
  existing risk pass owns settlement. API outages, timeouts, worker downtime
  and positions opened after the last sample can still leave gaps.
- With `paper_copy_liquidation_enabled`, the mark triggers a
  [liquidation](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/liquidations).
  Maintenance sums each [tier](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margin-tiers)
  at half its initial margin rate. Cross positions share maintenance bands
  per coin and use cash less isolated margin plus cross unrealized PnL.
  Isolated positions use their own margin plus PnL and remaining funding.
  The simulator caps isolated losses at funded margin. The worker prefetches
  books for likely breaches and checks again under lock. A new breach
  without depth waits for the next pass. Partial executions record a
  `reduce`, scale remaining margin and funding, and leave the residual for
  reassessment. Partial reductions preserve cumulative funding in results.
  Pending hours retain the product of subsequent size reduction ratios so
  late payments affect only the remaining margin share.
  A terminal execution records `liquidation`. With books
  explicitly off, liquidation executes at mark. Exchange backstops, exact
  liquidation scheduling and separate collateral pools remain approximations.
- Loss limits: with `paper_copy_loss_limits_enabled`, paper accounts use the
  live limits from `live_trading.json`. Marked-to-market equity is recorded in
  `paper_account_equity_snapshots` every `paper_copy_equity_snapshot_seconds`
  and kept for 35 days, with the long and short notional at mark and the BTC
  mark price, so the dashboard can show the net exposure over time beside the
  market. The highest equity across valid risk passes and entry checks since reset is
  also stored as `paper_trading_accounts.peak_equity_usd`, so the drawdown
  limit measures from the peak like live even after old snapshots are pruned.
  The same snapshots draw the dashboard's equity curve and drawdown. A reset
  deletes them and stores `paper_trading_accounts.balance_reset_at`, from
  which paper statistics, source PnL, and closed trades are counted.
  `paper_trading_accounts.copy_started_at` is when the account was last
  started: set at creation, on every start of a stopped or exit-only account,
  and when a changed configuration enables it. `process_paper_copy_fills`
  asks `paper_fill_copy_scope` for every account and fill. An entry needs the
  source to have traded, and the fill to have been first stored, at or after
  the later of that start and the source's
  `watched_wallets.copy_eligibility_started_at`, by the same
  `entry_follows_activation` rule live applies to its lane. A fill from
  before is skipped without a `paper_copy_fills` row, unless the account
  held a copy of that source and coin when the source traded: then exits and
  same-side adds are applied and only a new market or the new side of a flip
  is left out. A stopped account without positions is not loaded for a
  source's fills, so this start is what keeps recovery from entering what
  the source did while the account was stopped.
  A breach of the 24 hour, 7 day, or drawdown limit sets
  `exit_only_at` and `exit_only_reason` on the account and writes an audit log
  row. An exit-only paper account still reduces and closes positions but takes
  no new entries or adds until it is started or reset. The reason
  `max_daily_loss` is a pause instead: `refresh_paper_loss_limits` clears it on
  the entry gate and on each valid risk pass once the 24 hour loss is back
  inside the limit, and replaces it with a latching rule that is breached. New entries from a
  source are also skipped as `source_loss_limit` when that source's 7 day
  realized net PnL plus current unrealized PnL has lost more than the
  per-source limit.

The `paper-risk` loop runs in the trading worker every
`paper_copy_risk_check_seconds` when paper copy is enabled. It locks paper
accounts in key order before their positions, the same order the copy engine
and manual closes use, so the loop, fill processing, and dashboard closes
cannot deadlock. The copy engine finishes its network reads before it takes
these locks.

### Paper Experiments

`paper_experiments.py` defines the copy rules a paper experiment account
changes on purpose. `PaperExperimentRules` is stored as JSONB in
`paper_trading_accounts.experiment_rules` when the account is created and never
changes; SQL NULL keeps the account on the live rules.

- Policy: `copy_policy_settings` adds an experiment's rules as `experiment.`
  settings, so each experiment account has a fingerprint of its own and a
  `copy_policies` row, which `record_copy_policy` registers next to the shared
  policy. Paper fills, liquidations, and performance segments use the
  account's own fingerprint.
- `share_cross_market` enables same-side cross sharing. All other
  experiments retain exclusive ownership unless they set this flag too.
- `wait_for_minimum` stores the cumulative source quantity and reference
  price in the skipped fill's `pendingEntry`. A partial unique index allows
  one active deadline per account, source and coin. Under the account lock,
  a consecutive add consumes the previous attempt. It keeps the earliest
  expiry and checks drift against the lowest long or highest short source
  price. A new opening requires a flat start. Only the residual leg of a
  flip starts a new sequence. The first fill starts the configured entry
  age window, with a 60 second fallback when the age gate is off.
- [Study B](development.md#rounding-study) inserts two stopped accounts,
  activates both at one timestamp and records their initial policy
  boundaries in a single transaction. Registration is scoped to the new
  keys. An audit row freezes account identities, balance epochs, network,
  policies, capital and cutoff. Existing paper workers supply both paths.
  Decision history adds source terms, activation, sequence and sizing
  evidence to execution events. Samples include the account start so
  replay detects restarts. Liquidation records carry the balance epoch
  for the same execution trigger as other orders.
- Late join: `entry_precheck` and `decide_entry` take `join_preexisting` and
  `follow_fill_only`, both off for live. A joined entry and every later add of
  a position with `paper_positions.joined_preexisting` are sized by
  `plan_entry_sizing(fill_only=True)`: the fill's proportional share, rounded
  like an add and bounded by the exposure caps, without catching up to the
  target position.
- Time limit: after the hard stops, the `paper-risk` loop runs
  `run_paper_retained_source_time_limits`. A source is reduce only while
  `watched_wallets.copy_eligibility_started_at` is NULL. The loop stamps
  `paper_positions.source_retained_at` on the experiment's copies of such a
  source, clears it when the source is copied again, and closes a copy at
  market through `close_paper_position_manually` with the `time-limit:` close
  once the account's limit has passed, each close in a transaction of its own.
  Marking locks the account row before it updates positions, in key order.
  Allocation refresh clears timers for reselected sources even between
  risk passes. After pricing, the close verifies the original timer and
  takes a shared row lock on the inactive source before consuming depth.
  A locked or missing source defers execution. A new eligibility epoch
  cancels the previous deadline.
- [Study C](development.md#retained-risk-study) reuses the paired study
  enrollment, attribution export and common-input checks from study B.
  With decision history enabled, the risk loop records source activity
  for positions held by either account, including controls without timers.
  Timeout events include the actual timer start. The offline report
  separates sampled exposure from timing and cost of recorded fills.
- Shortest holding time: `load_copy_source_allocations` puts
  `wallet_scores.typical_hold_hours` on each candidate's allocation, and
  `entry_precheck` takes `source_hold_blocked`, off for live. The rule filters
  entries per account and never the shared selection or its realtime slots.
  Scoring computes the time in `source_holding.py`, adds it to the daily
  snapshot as `typicalHoldHours`, and gives it no part in the score.
- Live never applies these rules, so they are not in `PARITY_GAPS`, and the
  dashboard labels an experiment's results as no forecast for live.

### Live-Ready Trading Core

The backend separates copied order planning from execution. The shared
`trading_core` module produces `TradeIntent` objects and shared sizing helpers.
Paper execution consumes those intents through the existing paper simulator.
Live execution has a separate Hyperliquid adapter. The trading worker executes
live copy only when global live trading, copy execution, and the selected live
account are enabled. It can also reconcile enabled live accounts when live
trading is enabled.

Live trading is split by responsibility, lowest layer first:

- `live_trading_constants`, `live_trading_errors`: shared names and errors.
- `live_exchange_parsing`: pure parsing of exchange fills, positions, funding,
  and ledger rows.
- `live_exchange_fetch`: paged reads from the exchange.
- `live_account_state`, `live_account_access`: what the last reconciliation
  says about an account, and loading accounts, orders, and positions.
- `live_position_reconciliation`, `live_fill_reconciliation`: bringing local
  positions, fills, funding, and order statuses in line with the exchange.
- `live_performance_service`: the time-weighted performance index and the loss
  state measured on it.
- `live_reconciliation_service`: one reconciliation run and its record.
- `live_order_submission`: the entry gates, the per-account execution lock,
  and dispatch recovery.
- `live_close_service`: the close-all operation, the hard stop, and close
  order pricing.
- `live_closed_trades`: closed trades rebuilt from fills.
- `live_trading_service`: the account lifecycle (create, start, stop, disable,
  delete) and manual closes.

`copy_types` holds the batch result and source allocation both engines share,
and `hyperliquid_account_mode` reads how an account holds its collateral.

Generic live-ready tables sit beside the legacy paper tables:

- `trading_accounts`: paper and live account registry with status, network,
  wallet address, vault address, and account PnL fields.
- `trading_positions`: account/source/coin position state for live copy and
  reconciliation.
- `trading_orders`: idempotent order records keyed by deterministic client order
  id and source fill sequence.
- `trading_order_dispatches`: an append-only exchange-attempt ledger per live
  order, including an attempt-specific CLOID, exchange outcome, and
  uncertain-delivery status lookup diagnostics.
- `trading_close_all_operations`: resumable account-level close-all state.
- `trading_close_all_items`: per-position close progress linked to the latest
  durable live order.
- `trading_reconciliation_runs`: one auditable row per live reconciliation
  attempt with component statuses, counts, errors, and final completeness.
- `trading_fills`: reconciled exchange fill records.
- `trading_funding_payments`: signed Hyperliquid `userFunding` entries,
  deduplicated per live account and exchange event.
- `trading_account_cash_flows`: signed external capital movements imported from
  Hyperliquid `userNonFundingLedgerUpdates`. Deposits, withdrawals, and
  transfers to or from another account are included. Spot/perp and account-class
  transfers inside the same account are excluded. The account-scoped
  `GET /trading/accounts/{account_key}/cash-flows` endpoint returns the complete
  ordered ledger, including classified `send`, internal, spot, and sub-account
  transfers to or from another address, plus aggregate inflow, outflow, and
  net-flow totals. It does not filter the imported ledger down to only literal
  `deposit` and `withdrawal` event names. A
  `cashFlowTracking.historicalBackfillVersion` marker in the account
  configuration makes the first successful import all-time and later imports
  incremental. Existing accounts without the marker automatically backfill.
- `trading_account_performance_snapshots`: verified live equity snapshots with
  period cash flows, period return, cumulative trading PnL, and a chain-linked
  performance index.
- `live_copy_source_states`: one baseline and lifecycle marker per live account
  and source wallet. It records activation, the latest baseline timestamp and
  same-timestamp fill IDs, plus an observability high-water mark and compact
  unowned preexisting-market state. This is audit state, protected by
  `RESTRICT` foreign keys, and is not owned by wallet cleanup.
- `live_copy_fill_states`: one durable disposition per live account, source
  fill, and planned fill part. It records the immutable plan version and
  expected part count, processing origin, terminal or retryable outcome,
  attempt timing, and optional link to the `TradingOrder` created by a real
  order-level decision.

Live copy lifecycle and recovery use these tables as a separate state machine
from the raw fill and order ledgers:

- `WatchedWallet.copy_eligibility_started_at` is the global source-selection
  epoch. `LiveCopySourceState` is per live account/source and has its own
  `activated_at`. A normal entry requires both the immutable first observation
  to be at or after `activated_at` and the authoritative source timestamp to be
  at or after the activation time. Baseline IDs only scope recovery candidates;
  they never grant entry permission. Same-timestamp late arrivals can be
  candidates, but are not automatically eligible. A source selected for one
  account cannot keep a disabled account's lane active. Flat ineligible lanes
  become inactive, while nonzero owned positions and unresolved orders retain
  exit management. Start refreshes every eligible lane's baseline in the same
  transaction before entries are enabled.
- `LiveCopySourceState.entry_eligible` is the authoritative account/source
  entry-routing truth. Current selection sets it to true. Owned-only retention
  keeps the source state active with the flag false, and reselection sets it
  back to true only after a fresh baseline. Paper allocation activity is not an
  indirect substitute for this final live-entry decision.
- Activating an account/source pair captures the newest known `WalletFill`
  timestamp and every ID observed at that timestamp. Only a narrowly proven
  same-side owned continuation may cross a fresh retained baseline. A fresh
  post-baseline lifecycle still has to pass the normal entry gates.
- Each source fill is split into planned lifecycle parts, then claimed through
  `live_copy_fill_states` with one of the four recovery origins: `realtime`,
  `snapshot_recovery`, `startup_recovery`, or `periodic_recovery`. The state
  records `pending`, `retryable`, `order`, `terminal_skip`, or
  `baseline_ignored`, together with bounded backoff timing and attempt count.
  The complete immutable plan is committed before part zero may dispatch. A
  committed flip-close therefore always leaves its flip-open as a durable
  pending or terminal row after a worker crash. The final gate takes the
  account-scoped lifecycle lock before source-state and fill-state row locks,
  then commits before the exchange request.
- `WalletFill` remains the complete source audit truth. `TradingOrder` is linked
  only after a real live order or a terminal order-level decision exists. An
  unowned preexisting add, reduce, close, or flip-close is recorded as
  `baseline_ignored` and does not create a failed order row. A post-baseline
  flip-open starts a fresh lifecycle and can be copied only after the normal
  entry gates pass.
- The account API does not suppress `TradingOrder` history with payload flags.
  Existing failures and terminal decisions remain visible and auditable; the
  lifecycle fix prevents transient prerequisites from manufacturing new rows.
- Reconciliation, source state, source equity, leverage, margin mode, and
  execution-price prerequisites that are temporarily unavailable stay in the
  fill-state ledger with exponential backoff. Realtime inbox work remains
  pending for retry when that source event came through the inbox. These
  pre-order deferrals do not manufacture `TradingOrder` rows. Their separate
  pipeline decisions remain operationally visible, but are not called fills or
  orders when no `tradingOrderId` exists.
- An entry that exceeds the configured TTL is a terminal stale decision. It is
  distinct from a retryable prerequisite and retains both the original source
  timestamp and the decision timestamp. The API also exposes the processing
  origin, `observedAt`, and `firstObservedAt`. The dashboard derives ingest lag,
  total source-to-decision age, and processing lag from these timestamps, allowing
  ingest delay to be distinguished from processing delay. This terminal stale
  state creates no `TradingOrder`.
- Recovery filters completed dispositions before applying its limit, selects
  only due pending or retryable work, and retains nonzero owned positions plus
  unresolved orders, including filled orders whose exchange fills are not fully
  materialized. This overlap keeps old exits recoverable and removes fixed-
  prefix starvation while preserving exit management. Later non-stale fills
  behind an unfinished same-market predecessor are removed before `LIMIT`.
  Stale entries alone may bypass that query barrier so the prepass can record
  their terminal no-order decision.
- Processing is ordered per live account, source wallet, and coin using the
  canonical numeric source-fill key. Close and flip-close parts precede opens,
  and a pending or retryable earlier fill is a durable head-of-line barrier for
  later fills in the same market lane, including work arriving through a
  separate realtime inbox item. Independent coins are not blocked.
- Lifecycle mutations take one account-scoped PostgreSQL advisory transaction
  lock before source-state and fill-state row locks. Activity synchronization
  reads account/source keys first and then follows that same lock order, avoiding
  the previous row-lock to advisory-lock inversion.
- Legacy attribution and lifecycle keys bootstrap only from strict current
  executed-fill proof. Exchange and manual-test reserved sources are excluded;
  historical existence alone cannot create attribution or an active lane.
- Reconciliation can leave a valid aggregate exchange position while a copied
  source-attribution row is missing. A continuation add or close restores that
  attribution only if executed fills reconstruct the current market lifecycle,
  the reconstructed aggregate matches the exchange side and size, no competing
  source owns the market, and manual fills do not add unexplained exposure.
  Recovery restores at most the proven source size and defers ambiguous cases
  without submitting an order.
- A pending or retryable `reduce`, `close`, or `flip_close` is itself durable
  ownership work. It retains the account/source lane, watched-wallet record,
  realtime subscription priority, and recovery eligibility even if the source
  position or logical order row is temporarily absent.
- Reconciliation upgrades an exchange-attributed fill to its copied source only
  when the stored exchange order id or dispatch CLOID matches a durable logical
  order for the same account and market. Periodic reconciliation then runs strict
  attribution bootstrap immediately, allowing normal reduce-only exit recovery
  to close the proven copied exposure. Unmatched manual fills are never claimed.
- A continuation entry with no owned source position checks the account-market
  reservation before attribution recovery. An existing reservation owned by a
  different source is terminal for that entry instead of retrying as ambiguous.
  Other attribution failures remain fail-closed and retryable only within the
  bounded pre-intent entry window. Exit attribution remains retryable.
- Flip-close and flip-open remain separate ordered parts. Flip-open is retryable
  while the old source-attributed side still exists, allowing reconciliation to
  confirm the close before any opposite-side entry is submitted.

Account transitions are guarded:

- Create always produces a disabled account and deduplicates the active wallet
  route by network, wallet, and optional vault.
- Start requires `LIVE_TRADING_ENABLED=true`, valid credentials, complete fresh
  reconciliation, tradable capital, no unfinished close-all, and fresh
  account/source baselines captured before the enabled transition.
- Stop moves the account to `exit_only`, cancels unsent entries, and deactivates
  flat source lanes while retaining lanes that still own exposure or work.
- Disable reconciles and requires the exchange to be flat with no pending work.
- Delete archives only a disabled, freshly reconciled, flat account. Financial,
  dispatch, close-all, reconciliation, risk, and audit history is retained.

Every transition increments `lifecycle_version` and records a status timestamp
and reason. The execution path reloads the current account under its execution
lock and rechecks account status, intent freshness, and risk limits before final
entry dispatch.

Existing paper accounts are mirrored into `trading_accounts`. A stopped paper
account is mirrored as `exit_only` because copied exits and reductions are still
allowed after new entries are disabled.

The Hyperliquid live adapter uses the official Python SDK at execution time. It
submits IOC limit orders with deterministic client order ids and supports
reduce-only orders. It refuses to submit unless live trading is enabled,
credentials are configured, the account network matches the configured network,
account status allows the requested intent, and the intent is a live intent for
that account.
Before SDK submission, the adapter normalizes size and limit price to
Hyperliquid tick and lot precision from market metadata. This prevents SDK
`float_to_wire` rounding failures and stores the submitted wire size on the
order so reconciliation can compare fills against the actual exchange request.
For prefixed HIP-3 markets, it loads the matching SDK `perp_dexs` metadata and
uses whichever SDK order coin name exists for the market, either the base symbol
or the prefixed symbol.
Live entry orders are submitted as IOC-limit orders priced from live mid plus
`live_trading_limit_slippage_bps`, which defaults to 20 bps. The separate
`live_trading_max_slippage_bps` value is the hard safety cap. If the execution
price is not aggressive enough to cross resting liquidity, Hyperliquid rejects
the IOC order without opening exposure.
Trading-worker startup recovery runs in the background and prioritizes live
copy before paper copy, so realtime subscriptions can start without waiting for
historical recovery to finish.
Partial live reduce and close copy parts whose notional is below the configured
minimum are skipped locally before order creation. When current source state
remains open, later partial close parts aggregate earlier below-min skips for
the same live account, source, coin, and side until the combined reduce can be
submitted. When current source state shows the source is flat or on the
opposite side, live copy treats that close fill as final and uses the full
remaining copied source-position size. If that final close is below the minimum,
the backend submits a reduce-only dust close with wire size adjusted up to the
minimum notional.
Reduce-only dust closes are adjusted independently from the small-entry
adjustment toggle because exits must be able to clear residual exposure.
Recovery can retry older local `live_close_below_min_order_notional` skip rows
so existing dust positions are not left open after this final-close check.
If a copied source-position row is missing, recovery reconstructs the current
executed market lifecycle. Historical open-fill existence alone never proves
ownership. Unexplained manual or competing exposure remains retryable and no
reduce-only order is submitted.
Automatic copied live entries also require a complete reconciliation snapshot no
older than the configured maximum and an unexpired entry intent. They pass
account-level guardrails for rolling 24 hour loss, rolling 7 day loss, drawdown
from peak, and max orders per minute, plus a per-source loss limit.
Stale, partial, or failed reconciliation blocks new entries without changing the
account lifecycle status. The account remains enabled, reconciliation continues,
and entries resume automatically after a complete fresh snapshot. Reconciliation
transitions into partial or failed health record warning risk and audit entries.
Breached 7 day loss, drawdown, or order-rate limits trip the account to
`exit_only`, cancel unsent entries, and record a critical risk event and audit
entry. Exits are still copied and nothing is force closed; the account stays
exit-only until it is started again. A breached 24 hour loss limit blocks
entries the same way a stale snapshot does: the account stays enabled and
entries resume when the loss is back inside the limit. Expired intents and static leverage or slippage violations
are rejected before submission.
Account losses come from the time-weighted `performance_index` that every
reconciliation writes to `trading_account_performance_snapshots`. It reflects
equity including unrealized PnL and funding, and excludes deposits and
withdrawals. Rolling losses compare the latest index with the snapshot at or
before the window start, falling back to the baseline snapshot, and drawdown
compares it with the highest index. Accounts without snapshots skip these checks.
The per-source limit adds the source's realized net PnL over 7 days to the
current unrealized PnL of its open positions and blocks only that source's
entries.
Copy sizing and the final entry gate share `load_live_copy_exposure`. Source
exposure is the current notional of the source's positions plus unfilled entry
orders. Account exposure is the larger of attributed source positions and the
authoritative exchange positions, plus all unfilled entry orders, so neither a
fill that is not yet reconciled nor unattributed exposure is missed. The gate
repeats the cap check under the account lock.
For non-reduce-only orders, leverage and margin mode follow the current source
position as the exchange setting; exposure is limited by the notional caps
instead. Leverage must remain a positive
whole number. The adapter applies `updateLeverage` to the resolved Hyperliquid
market with `isCross=true` for cross or `isCross=false` for isolated and
requires a successful response before submitting the order. Missing source
leverage or margin mode blocks the entry instead of falling back to a local
value. Generic leverage-missing skip rows are not reusable intents. A complete
pre-dispatch intent persisted only because the account fence was busy can retry
without rereading current source leverage, using the leverage and margin mode
captured in that intent. Reduce-only orders never mutate exchange margin
settings.

The source `userFills` stream does not emit leverage-only or margin-mode-only
changes. The live copy recovery loop therefore reads current source
`clearinghouseState` for every open source-attributed position. It serializes a
target margin-setting update through the same per-account execution lock used
by order submission, records the accepted change in the audit log, and updates
the stored source and exchange position views. This keeps an open target
position aligned when the source changes from 3x to 1x or between cross and
isolated without placing another order.
Live capital mode is config-driven. `unified` uses Hyperliquid
`spotClearinghouseState` as the balance source of truth for equity, cash, Start
trading validation, and live copy sizing. `standard_per_dex` keeps separate
default and HIP-3 perp capital, and copied entries size from the same perp dex
as the copied market.

Live order lifecycle is persisted in `trading_orders` and exchange delivery is
persisted as append-only rows in `trading_order_dispatches`. `TradingOrder`
keeps the logical source-part idempotency key. Every exchange attempt derives a
different deterministic 128-bit CLOID from that key and its attempt number.
New orders are committed as `ready` with attempt 1 pending. The dispatcher then
commits `submitting` before it calls Hyperliquid. An exchange response moves the
order to `accepted`, `rejected`, `filled`, `partially_filled`, or `canceled`. A
known pre-submit configuration or market rejection can become `failed`. A
timeout or other lost response becomes `uncertain` because the exchange may
have accepted it. Uncertain attempts are recovered only through status lookup
with the same CLOID and are never resubmitted.

Only definitive IOC no-match and open-interest-cap rejections may retry. Their
source fill is reprocessed with fresh pricing and all lifecycle, risk, capacity,
drift, and original-TTL checks. Retry never widens slippage and stops after
three exchange submissions. All other exchange rejects are terminal.

Live dispatch is serialized per account by a renewable Postgres job lock. The
lock survives multiple short database transactions, so no business row lock or
open write transaction spans the network request. After restart, the trading
worker processes durable outbox rows before normal reconciliation. A
`submitting` or `uncertain` order is queried through `orderStatus` with its
deterministic cloid before any retry decision. Normal reconciliation also
imports `userFillsByTime` rows into `trading_fills` and syncs aggregate account
positions from `clearinghouseState` into `trading_positions` with source wallet
`__exchange__`.

Account reconciliation acquires the same per-account
`live_execution:{account_key}` fence as order dispatch and margin synchronization.
A snapshot therefore cannot interleave with an in-flight submission or margin
update, even when API and worker processes target the same account concurrently.
Periodic margin sync first compares the local exchange and source-attributed
rows; matching settings update local metadata without taking the fence or
calling Hyperliquid. Actual exchange changes acquire the fence and revalidate
before updating.

Live close-all is a resumable operation, not one long API transaction. The
account is committed as `exit_only` first. `trading_close_all_operations` stores
the account-level workflow and `trading_close_all_items` stores the result for
each exchange position. Each reduce-only close uses the durable order
dispatcher. The trading worker resumes unfinished operations after restart, and
the account changes to `disabled` only after reconciliation confirms that no
exchange positions remain. `POST /trading/accounts/{account_key}/close-all-and-stop`
returns the operation id and operation status with submitted and failed counts.

Live reconciliation uses component-level completeness instead of treating one
partially returned response as a complete account snapshot. The default perp
account and each discovered HIP-3 dex are independent authoritative scopes.
Only a successfully fetched scope may upsert or remove positions in that scope.
If a dex request fails, its exchange position rows and source-attributed rows
remain unchanged. If the perp dex catalog itself fails, scopes that were not
discovered during that attempt are also preserved.

Fill history pagination is complete only when Hyperliquid returns a short or
empty page. Reaching the configured page safety limit or receiving a request
error records a partial attempt. Pagination overlaps the last returned
timestamp and deduplicates fills so multiple fills in the same millisecond are
not skipped. Reaching Hyperliquid's 10000-fill history availability boundary is
also reported as partial. Stored live fill totals are recomputed after
each import, so account realized PnL and fees self-heal from the idempotent fill
ledger. Order status lookups that remain unresolved also make the attempt
partial.

Spot capital and per-dex capital are merged independently. A failed component
keeps its last known value and is marked stale instead of being replaced with
zero. `trading_accounts.last_reconciled_at` represents the last fully complete
account snapshot. The latest attempt, including partial or failed status, is
stored in account reconciliation metadata and in
`trading_reconciliation_runs`. New live entries require a complete snapshot,
while reduce-only exits remain allowed. Reconciliation run history older than
30 days is removed during later reconciliation attempts so periodic audit rows
do not grow without bound.

Live fill reconciliation also updates source-attributed live positions for
matched copied orders. Those source positions let exit-only accounts continue
to reduce or close copied exposure without allowing new entries.
An exchange close without a matching order can reuse a source wallet only when
there is exactly one matching source position and its remaining size covers the
fill. Reconciliation also replays the durable source-attributed fill inventory
to repair historical exchange closes under the same one-owner and sufficient-
size rules. It leaves mixed or ambiguous exposure under `__exchange__` rather
than guessing. The raw Hyperliquid `liquidation` key is retained on
`trading_fills`; API liquidation flags and Trading badges are derived from that
exchange evidence for both recent fills and reconstructed closed live trades.
Live copy reserves one source per live account and market while source exposure
or a nonterminal entry order exists. A different source opening the same market
is skipped until that market is free, even on the same side, because
Hyperliquid stores one net exchange position and margin setting for the account
market. This also prevents cross, isolated, or leverage settings from different
sources overwriting each other on the same coin. Different coins in the same
account can independently follow different source margin modes. Matching exits
and adds from the reserved source continue to execute.

Paper performance lives in `paper_performance_service.py` and is served per
account by `GET /paper-trading/accounts/{account_key}/performance`, apart from
the four-second summary, because it changes only with new snapshots and
closes. Closed trades are round trips built in one SQL pass: a running count
of `open` and `flip_open` fills per source, coin, and side numbers each
position lifecycle, and the fills of a lifecycle are summed once it has a
`close`, `flip_close`, or `liquidation` fill. Funding comes from
`paper_funding_payments` of the same source, coin, and side while the round
trip was open. Statistics cover every round trip since the account's
`balance_reset_at`; only the newest are listed. The response also carries the
equity snapshots with their long and short exposure and BTC price, reduced to
about 600 points that keep each bucket's low and high equity, and the largest
drawdown measured on all snapshots. The dashboard adds
the current live mark to the curve and compares it with the stored peak, so a
drawdown deeper than every snapshot is reported too. Rows whose source close
fill was a Hyperliquid liquidation are marked.
Recent fills remain in the summary as the diagnostic fill and skip activity
log, limited per account, and the Trading page renders them in the Executions
tab. Source-wallet PnL in the summary is grouped per account and source and
counts fills and funding after the account's last balance reset.

Discovery candidate source metrics use explicit unit-bearing database columns:
`source_account_value_usd`, `source_pnl_usd`, and `source_roi_pct`.

Both routes set a fixed account type on the shared workspace. Selection,
draft restoration and write paths stay within that type. Only paper
selections update the analytics cookie. Forskning loads the paper summary
and selected performance without fetching live accounts. Trading loads
live account data and a reduced paper summary for shared source allocations,
labels and monitoring. A failed source refresh leaves live updates available.
The selected account owns every view
model, so accounts, copy sources, source history, open positions, closed
trades, and executions are never mixed across paper and live rows or across
accounts. Live source history derives realized PnL from all-time source
metadata, then supplements it with live positions, recent fills, live orders,
and persisted live pre-submit skips. Known wallet labels are reused for display
names only. Copy source monitor slots and source eligibility are shared across
paper and live execution, then rendered with account-specific exposure, PnL,
activity, and execution status. Live-only historical sources are excluded from
copy sources and remain visible in the source history tab. Executions use the
same result-oriented rows for paper and live, so filled, skipped, rejected, and
failed attempts read the same way. Skip activity is sorted by its last decision
update while retaining the source fill time as context. Live source allocation
bars reuse the shared source allocation percentage against live account
equity. Live equity uses exchange equity, while allocation usage and sizing use
account equity. Tradable equity is still used as the order availability guard
before submitting new live orders.
Source rank, pool rank, score, and labels are resolved from the trading API source metadata
and merged with paper summary metadata, so live-only fills and orders do not lose
pool context. The trading API reconstructs live closed trades from stored live
fills by grouping open and close executions into complete trade windows; manual
exchange position closes are included too, and close-only exchange fills use
Hyperliquid realized PnL to estimate the entry price when no local open fill is
available. Fill fees and `closedPnl` remain authoritative Hyperliquid fill
fields. Funding is imported from the separate Hyperliquid `userFunding` ledger,
preserves its signed USDC amount, and is attributed to the matching account and
coin position window. Live trade net PnL is `closedPnl - fee + funding`.
Individual reduce and close fills remain in the Executions tab. Live exchange position rows use reconciled Hyperliquid position
payloads for mark
price, current notional, unrealized PnL, and ROE. Trading open position rows
also expose realized PnL plus add and close fill counts for the current position
window, with live realized PnL summed from the same close, reduce, and
flip-close fills used by the counts. Source-attributed live position rows are
refreshed from the matching exchange mark on reconciliation, so source
performance and copy source rows show current unrealized PnL instead of stale
fill-time values.
Every complete reconciliation records a live account performance snapshot after
the authoritative equity and external cash-flow ledgers are complete. On
migration, reconciliation requests Hyperliquid `portfolio` history and selects
the `allTime.accountValueHistory` series. It separately imports matching
historical external cash flows, replaces temporary local performance snapshots,
and rebuilds the chain-linked index from the earliest valid account-value point.
Hyperliquid `send` ledger events are classified by their source and destination
addresses, so USDC received from another address is external capital while
self-addressed transfers between spot and perp dex scopes remain internal. When
the first deposit predates the first positive portfolio value, reconstruction
uses a synthetic zero-equity anchor immediately before that deposit and drops
leading zero-value samples. This prevents initial staged deposits from appearing
as trading return.
If either history is missing or incomplete, the previous stored complete
exchange snapshot becomes the safe zero-return baseline and the historical
backfill remains eligible for a later retry. Later periods use Modified Dietz
cash-flow weighting and chain-link their returns into the account's time-weighted
return.
Deposits and withdrawals therefore change capital and sizing without rewriting
earlier performance. The API reports the tracking start, net external flows,
cash-flow-adjusted account return, and trading PnL separately. Partial
reconciliation never advances the performance series.
If exchange
reconciliation no longer has a matching market and side, the source-attributed
row is removed, and if manual exchange activity partially reduced the market,
source exposure is scaled down to match the reconciled exchange size. Live
position rows can submit an individual
reduce-only close order. If that manual close submit returns an uncertain
post-submit error, the backend immediately reconciles the account and treats
the request as successful when the target position is closed, reduced, or the
order is found accepted by exchange state. Successful manual close submissions
also reconcile immediately so the exchange fill and closed trade row can show
up without waiting for the next worker loop. History lists show 25 rows per
page.
- Copy Decisions are a separate lifecycle diagnostic view, so stale no-order
  decisions are not placed in the Executions tab. Each stale row shows
  its processing origin, source time, first observed time, ingest lag, total
  source-to-decision age, and processing lag when available. Correlated orders
  also expose logical status plus the latest attempt CLOID, exchange reject,
  raw response, submit count, and status lookup diagnostics. These fields distinguish
  source ingest delay from time spent in the live-copy pipeline.
Manual reconciliation can pass a bounded `lookback_minutes` query parameter to
force a historical live fill backfill when the normal latest-fill overlap would
start too late.
Account reset actions restore the configured starting capital and clear
account-level realized PnL and fee counters, but they do not delete open paper
positions, copied fills, or closed trade history.

## Important Constraint

Hyperliquid user-specific WebSocket subscriptions are limited. Realtime
monitoring is reserved for open copy-exposure sources, the highest scoring copy
candidates, and fallback active wallets. Full-pool analysis should use periodic
historical polling instead.
