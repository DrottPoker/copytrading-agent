# Risk Model

This document explains how the system limits position size and losses, why
each limit exists, and what the loss incident taught us. The limits apply to
live trading and, with the same rules, to paper accounts.

## Principles

- **Copy in proportion, never bigger.** A copied position should carry the
  same share of risk for our account as the source position carries for the
  source. Rounding, minimum orders, or leverage must never make the copy
  riskier than the original.
- **Entries are gated, exits are not.** Every limit stops new exposure. No
  limit ever blocks closing or reducing a position, because a guard that traps
  us in a losing position is worse than no guard.
- **Losses are measured on equity, not trades.** Limits use account value
  including open positions, adjusted for deposits and withdrawals, so a large
  unrealized loss counts before it is realized.
- **Paper first.** Paper accounts run the same rules, so a strategy change is
  tested on paper before it can cost money.

## The Incident

The first live run copied ten wallets with a margin-based allocation per
source. It grew an account from about 800 USD to about 1,100 USD in a month.
Then one source, a very large wallet, scaled into a position with many small
fills while the price moved against it. The wallet was down 1 to 2% on the
trade. Our account was down 30% from that single trade, which erased the
month's profit, and live trading was stopped.

What went wrong:

1. **Every small fill became a full minimum order.** The copy was sized fill
   by fill. A 5,000 USD fill from a wallet with millions in equity maps to
   less than a dollar at our size, and every one of them was rounded up to
   Hyperliquid's 10 USD minimum. A wallet that scales in with a hundred small
   fills therefore built a position for us that was many times its
   proportional size.
2. **The caps limited margin, not size.** Allocation was a share of margin, so
   a source running high leverage could carry a much larger notional position
   than its share of the account suggested.
3. **The loss check was too slow and too loose.** The only account limit was
   a 50% loss per calendar week, which reset every week and allowed half the
   account to go before anything stopped.
4. **Nothing limited a single source.** One wallet's losing trade could keep
   adding exposure while the rest of the account paid for it.
5. **Scoring did not ask whether a wallet could be copied at our size.** The
   wallet looked excellent on its own terms; its trades were simply too small
   to copy faithfully with our capital.

What changed, one fix per cause:

1. Entries are sized against a target position, so many small source fills
   add up to one proportional position instead of many minimum orders.
2. Exposure caps limit notional size, so leverage cannot inflate a copy.
3. Rolling 24 hour, 7 day, and drawdown-from-peak limits replace the weekly
   check.
4. A per-source loss limit stops entries from a source that is losing.
5. Scoring measures copyability at our size and caps wallets whose trades
   mostly fall below the minimum order.

Later reviews added two more lessons. Paper had drifted from live: it blocked
exits on price moves and lacked the loss limits, so paper results looked
different from what live would have done. Both engines now share one decision
module. And paper filled every order at the mid price, which hid how large
orders fare in a thin market; it now fills against the real order book.

A full code review in November 2026 found five more gaps, all fixed:

- A source that was liquidated or auto-deleveraged never produced a close we
  could follow, so the live copy stayed open with nobody to follow.
- A source with a unified account was sized on a fragment of its equity, which
  inflated its copies several times over.
- A coin on a builder dex could be priced from the main dex market with the
  same symbol.
- An account stopped by a loss limit could not be started again, because the
  old loss stopped it at its first new entry.
- The ten sources were picked again at every scoring, with no minimum score.

## Position Sizing

Each of the ten copy sources gets 10% of the account: a 100% budget
(`trading_copy_max_total_allocation_pct`) split equally over
`trading_copy_top_wallet_count`. The share scales the source's positions, it
is not margin: a source at 5x leverage gives a copy with five times its share
in notional. The exposure caps below
bound the total size. When many leveraged sources are positioned at once, the
total cap can still be reached and later entries are then trimmed or skipped.
For a source, the **target position** is:

```text
target notional = allocation / source account value * source position notional
```

The source position is read from the fill itself (`startPosition` plus the
fill size), so the target follows the source exactly even if we missed earlier
fills.

The source account value depends on how the source holds its collateral. A
standard account is sized on its perp account value. A unified or portfolio
margin account keeps every balance in spot, where the USDC total is marked to
market; its perp account value is only a fragment and is never used. When the
account mode or the balance cannot be read, entries from that source wait and
its exits are still copied.

Each entry buys only the gap between the target and our current position:

- A new position opens with at least one minimum order (10 USD).
- Later adds round to the nearest minimum order: a gap of at least half a
  minimum order buys one, a smaller gap is skipped and catches up later.
- An add never buys more than its own proportional fill plus one minimum
  order, so exposure missed earlier is not chased at a worse price.
- An add without a known source position (`source_position_unknown`) is
  skipped rather than guessed.

Example with a 1,000 USD account: each source gets 100 USD. A source with
2,000,000 USD of equity that builds a 300,000 USD position (15% of its equity)
in 60 fills of 5,000 USD has a target of 15 USD for us, and our position stays
within one minimum order of it. The old fill-by-fill rule would have bought 60
minimum orders, 600 USD. A 10% price move then costs the source 1.5% and us
about 1.50 USD instead of 60 USD.

Exits follow the source's close ratio: if the source closes 40% of its
position, we close 40% of ours. When the source has no position left, we close
ours completely. Partial closes below the minimum order are combined with the
next ones until they add up to a valid order.

A liquidation or auto-deleveraging of the source is copied as a close. As a
safety net behind the fills, both engines compare each copied position with
the source's own account: when the source has held no position on that side
for 60 seconds and no close is on its way, live closes the copy with a
reduce-only order and records a `live_source_flat_close` risk event. A source
whose state cannot be read never closes anything.

## Exposure Caps

Caps apply to notional size, not margin, and limit entries only; exits are
never capped. The cap with the least room left decides an entry:

| Cap | Default | Setting |
| --- | --- | --- |
| One source | 3x its allocation | `trading_copy_max_source_exposure_multiple` |
| Whole account | 3x account equity | `trading_copy_max_total_exposure_multiple` |
| Net exposure in the entry's direction | 1.5x account equity | `trading_copy_max_net_exposure_multiple` |
| One coin, all sources together | 0.5x account equity | `trading_copy_max_coin_exposure_multiple` |

The net cap counts long minus short for a long entry and short minus long for
a short one. It stops the account from leaning too far one way when many
sources trade the same direction, which is how a broad market move turns into
a large loss. An entry against the lean lowers the net exposure, so the net
cap gives it more room. The coin cap stops several sources from stacking one
coin, since one coin is one price risk however many sources hold it.

Equity and exposure are valued at mark, as the exchange values a live account:
equity includes unrealized PnL, and a position counts its size times the mark
price. An opening that only partly fits is trimmed to the remaining room if
that room still holds a minimum order. Rounding never pushes an order past a
cap. Live re-checks every cap under the account lock just before sending,
counting attributed positions, exchange positions, and unfilled entry orders.
A live account in the `standard_per_dex` capital mode sizes against the equity
of the market's perp dex and counts only the positions on that dex, so there
its caps apply per dex. The default `unified` mode, which paper simulates,
applies them across the whole account.

The trading page shows the net exposure of equity now, in the risk panel and
the headline strip, and over time in the Exposure view of the performance
panel, beside BTC's price change over the same period.

## Entry Filters

An entry is skipped when:

- it was first observed more than 20 seconds after the source traded
  (`trading_copy_max_entry_age_seconds`), so restarts and recoveries never open
  stale positions;
- the source traded before the account began copying it, which is the later
  of the account's last start and the source's selection. A new account, and
  one started again after a stop, therefore begin flat instead of entering
  what its sources already hold at today's price;
- the price has moved more than 30 bps against us since the source's fill
  (`trading_copy_max_price_drift_bps`);
- the fill adds to a source position that we never copied, for example one
  the source opened before we started following it;
- we hold the opposite side in that market;
- the source's account mode or account value cannot be read, so the copy
  cannot be sized;
- another source owns the market on the same account. Live also checks
  unresolved orders. Only the paper sharing experiment can share ownership.
- the source's allocation is inactive, for example a retained source that has
  dropped out of the top ten. A retained source is reduce only: it can neither
  open a new position nor add to one, in paper and live alike.

None of these filters apply to exits. A retained source keeps a realtime slot
only when the copy candidates leave one free; otherwise the exit watcher reads
its positions about every five seconds and pulls in its exit fills, so the
copies still follow it out. With more watched sources than a quarter of the
info request budget covers, the watcher reads them less often instead of
taking the budget from the rest of the worker. When the realtime loop stalls
and the slots are unknown, the watcher follows every source with open copies,
so a stalled loop does not leave exits unwatched.

## Account Loss Limits

| Limit | Default | Setting |
| --- | --- | --- |
| Loss over a rolling 24 hours | 10% | `live_trading_max_daily_loss_pct` |
| Loss over a rolling 7 days | 20% | `live_trading_max_weekly_loss_pct` |
| Drawdown from the peak | 25% | `live_trading_max_drawdown_pct` |

Live accounts measure these on the time-weighted performance index, so
deposits and withdrawals never look like gains or losses. Paper accounts have
no external cash flows and measure them on equity snapshots taken every five
minutes, with the drawdown measured from the highest equity since the account
was last reset.

Both engines check the limits at the entry gate. No limit closes a position:
the account keeps reducing and closing with its sources and only stops
opening.

The 7 day limit and the drawdown limit **latch**. The account becomes
**exit-only** and stays so until someone starts it again, so a deep loss
always gets a human look. Live also cancels unsent entry orders and records a
critical risk event.

The 24 hour limit is a **pause**. The account stays switched on, new entries
are skipped, and entries resume by themselves when the loss over the last 24
hours is back inside the limit, because the positions recovered or the window
moved past the drop. A bad day therefore costs at most a day of entries, with
no one having to notice it, while the two latching limits stand behind it. A
latching breach takes precedence when both are reached. Live records one
warning risk event when a pause begins; paper marks the account with the rule
and both write an audit entry when it begins and ends.

Starting a breached account is the human look. Each limit has its own restart
(`daily_loss_reset_at`, `weekly_loss_reset_at`, `drawdown_reset_at`), and a
start restarts only the limits that are breached at that moment, so the
reviewed loss cannot stop the account again at its first new entry. The other
limits keep their windows and the drawdown keeps its peak: starting again
after every bad day never hides the sum of those days from the 7 day limit or
the drawdown limit. Starting an account that is inside its limits changes
nothing. A paper account inside a pause can be resumed by hand, which restarts
the 24 hour limit; a live account inside a pause is stopped and started.

## Paper mark freshness

The mark lifetime includes transport, processing, waits for other markets
and database locks. Time in the local request budget queue before dispatch
does not age an unrequested quote. An earlier exchange timestamp still
takes precedence. The periodic pass can refresh once outside locks and
must validate the final marks for each account. A missing or expired
required price leaves a valuation gap and cannot support an increase.
An unavailable BTC benchmark is omitted if the account has no BTC risk.
Live account values continue to come from exchange reconciliation.

## Hard Stop

The loss limits stop new exposure and leave open positions to the sources'
own exits. The hard stop is the last line behind them: when drawdown from the
peak reaches `live_trading_hard_stop_drawdown_pct`, every position is closed
and the account is stopped. Live checks it after each reconciliation and uses
the durable close-all operation, which is resumed until the account is flat.
Paper checks it on its risk pass against the equity snapshots.

It is off by default (0). When set, it must be at least the drawdown limit, so
it never fires before entries have stopped. A forced close realizes the loss at
the worst moment, so set it to a level you would rather take than keep
following the sources.

## Source Loss Limit

New entries from a source stop when that source has lost 5% of account equity
over the last 7 days (`live_trading_max_source_loss_pct`), counting realized
net PnL from its closed copies plus the unrealized PnL of its open copies. Its
exits are still copied. The block lifts by itself as the losses age out of the
7 day window or the open positions recover.

## Scoring as a Risk Control

Scoring decides which wallets we copy, so it is the first line of defense:

- Copyability is measured at our size: the share of a wallet's trades that
  reach the minimum order after scaling to our allocation, and how far above
  the minimum the typical copied trade lands. When fewer than half of its
  trades reach the minimum, the wallet's score is capped, down to zero.
- Averaging down into losing positions is penalized.
- Return and drawdown come from the wallet's own equity curve, including
  unrealized losses, so a wallet that hides losses in open positions does not
  look safe.
- Wallets with few trades are capped, and scores are pulled toward neutral
  until 40 closed trades, so a short lucky streak cannot reach the top.
- A wallet with a large open drawdown right now is penalized and capped, and
  allocation only selects wallets whose current drawdown state is `ok`.
- A wallet with an account type that cannot be copied, such as portfolio margin,
  takes none of the ten places.
- No wallet scoring below 50 becomes a copy source
  (`trading_copy_min_source_score`), so a weak pool leaves places empty instead
  of copying its least bad wallets.
- A source that is already copied keeps its place while it ranks within the
  best 12 eligible wallets (`trading_copy_source_retain_rank`). New sources
  still have to reach the top ten, so the last places do not change hands
  every time two neighbouring scores swap.

## Execution Safety

- `LIVE_TRADING_ENABLED=false` is the default and the only global switch.
- In production the signing key must be a Hyperliquid API wallet, which can
  trade but cannot withdraw. A main wallet key on the server would let anyone
  who reads it empty the account, so live accounts with such a key cannot start
  and are made exit-only.
- Live accounts start disabled and need a complete exchange reconciliation no
  older than 90 seconds before an entry can be sent.
- Orders are IOC limit orders 20 bps beyond the execution mid
  (`live_trading_limit_slippage_bps`), so an order never fills far from the
  expected price; it fills partly or not at all instead.
- An entry intent expires 30 seconds after it is built and is never renewed.
- At most 50 orders per minute per account.

## Paper Parity

Paper accounts apply all of the rules above through the same code as live,
and add the parts of reality that paper would otherwise skip:

- orders fill against the real order book within the live limit, so large
  orders in thin markets fill partly or not at all;
- open positions pay and receive hourly funding;
- positions are liquidated with Hyperliquid's isolated and cross margin rules;
- the account loss limits and the source loss limit make paper accounts
  exit-only exactly like live ones.

A strategy that only works on paper because paper ignores one of these is not
a strategy we want live.

Both engines check a 20 second decision deadline on risk increases in the
standard configuration. The live intent TTL remains separate. Both engines
also judge an entry's age from the same first observation of
the source fill, copy a source's entries only from when the account began
copying it, close a copy whose source went flat only after the same
60 second grace period, and give the realtime slots in the same order.

The standard paper account and live reserve one source per market.
An optional paper experiment allows several sources on the same side
in cross margin. The first owner sets leverage. Use a separate account
to compare the effect of this rule.

Live reserves capacity during unresolved orders and can reject a submission
when reconciliation is stale. Paper simulates immediate order book execution.
Every such difference is listed in the parity registry,
`backend/app/services/copy_parity.py`. While the list is not empty, live is
not in sync with paper: every live account shows a warning that live should
not be used yet, and starting a live account requires accepting each listed
difference. A change that makes paper behave differently from live adds an
entry in the same change, and bumps `COPY_ENGINE_VERSION` so the paper results
before and after the change stay apart. A bumped engine version that nobody
compared with live shows up as a difference of its own.

Each paper fill records the copy policy, a fingerprint of the engine version
and the copy and scoring settings, and the app version that decided it. Paper results are
only a clean measurement of one policy; the account page warns when the
results since a reset mix policies and lists them per policy.

## What the Limits Do Not Cover

- **Correlated sources.** The account, directional and coin caps constrain
  size. Several distinct coins can still move together. No limit estimates
  that correlation directly.
- **Gaps.** Limits act on the next check. A price gap or an exchange outage can
  move an account past a limit before it trips.
- **Open positions.** With the hard stop off, no limit closes a position. A
  source that holds a loser keeps the copy open however far the account falls.
- **Changed account types.** A source that moves to portfolio margin keeps its
  place until scoring reads the account type again, up to a day later. Its new
  entries are refused at once, so the place gives no copies in the meantime.
- **Leverage.** The copy uses the source's leverage setting. Exposure caps
  bound the size, but a highly leveraged copy can still be liquidated on a move
  the account could have survived at lower leverage.
- **Strategy decay.** A wallet that stops being good is caught only as its
  score falls or its losses reach the source limit.

Review these risks before raising capital or loosening any default.
