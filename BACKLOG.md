# BACKLOG.md

## Active

- [x] [manual:2026-11-05] **Fill the missing current-day Schwab bar** — Schwab posts a
  day's daily candle after the 16:30 ET refresh, so 238 of 312 Schwab-sourced tickers
  ended a session behind (Yahoo-sourced ones did not) and the chart skips that day
  until the next run. Add a later refresh, or fill the last bar from Yahoo.
  Done 2026-12-23: a lagging Schwab series takes the finished session from Yahoo. Needs the K3s image rebuilt to take effect.
- [ ] [manual:2026-11-05] **Refresh the holdings aggregate on a schedule** — the ticker
  list comes from the finance repo's `holdings-aggregate.json`, rebuilt only by its
  own job (last 2026-11-04 16:11 ET), so new positions and fills do not appear until
  then.
  2026-12-23: the scheduled script can rebuild it first (`TRADILITY_HOLDINGS_REFRESH_COMMAND`); not turned on.
  **Requires human:** set that variable to the finance repo's rebuild command on the host (the K3s pod only reads the export, so it also needs a host step or timer there).
- [x] [manual:2026-11-05] **Move fundamentals with the live price** — valuation ratios
  (P/E, PEG, P/B) stay on the last report while price, RSI, VWAP and trend are live.
  Done 2026-12-23 in the live view.
- [x] [manual:2026-11-05] **Offer an intraday VWAP** — VWAP 20 is a rolling daily-bar
  proxy (typical price × volume), so it will not match a charting platform's session
  VWAP; Schwab's API has no indicator endpoints, so this would be computed from
  intraday bars.
  Done 2026-12-23: **Session VWAP** in the detail view (five-minute bars). Tested against fake brokers only.

- [ ] [manual:2026-10-15] **Ask GitHub Support to purge pre-rewrite commits** — this
  repository's published history was rewritten (most recently on 2026-10-15,
  to remove per-commit AI attribution trailers). GitHub keeps serving the old
  commits to anyone with a hash, and through the read-only `refs/pull/*` refs
  of earlier pull requests, until Support garbage-collects them. The request
  is filed once for the whole portfolio from traction-control's backlog; mark
  this done when an old hash returns 404 here. Never push an old clone's
  history back.
  **Requires human:** a GitHub Support request, filed from traction-control's backlog.

## Trading

- [ ] [manual:2026-11-06] **More elaborate order strategies** — ladders ship first (the Order templates
  tab); next are dollar-sized rungs (turned into whole shares or a coin's lot size), a take-profit sell
  placed above each filled buy rung, geometric rung spacing and sizing, and a way to cancel or replace a
  whole ladder in one step. Each needs its own limit and failure rules before it places anything.
  2026-12-23: done are dollar-sized rungs, geometric spacing and sizing, and cancelling a whole ladder. Left: a take-profit sell above each filled buy rung, and replacing a whole ladder in one step (cancel, then preview a new one, works today).
  **Requires human:** decide the limit and failure rules for placing take-profit sells without a confirmation, and for a one-step ladder replace (cancel accepted but placement refused).
- [ ] [manual:2026-11-06] **Options straddles (a call and a put)** — Tradility's order path handles stocks,
  ETFs and coins only: no option chains, expiries, strikes or Schwab option legs, and the ticker format does not
  accept an option symbol. A real options straddle needs a read-only chain view and a preview first, then its
  own limits and failure rules. (The two-sided ladder, buys below and sells above the price, is done.)
  2026-12-23: done is a read-only chain view with each strike's straddle cost and breakevens. No option order path.
  **Requires human:** decide the limits and failure rules for option orders before any are built, and check the chain view against live Schwab data.

- [ ] [manual:2026-11-01] **Enable Binance.US trading** — the code is done (signed orders, tick/lot/minimum
  filters, `api_credentials.py --trade` in the finance repo) but there is no trade-enabled key yet. Create a key
  with trading on and withdrawals off in its own KeePass entry, add `institutions.bin.trade_credentials` to the
  finance config, set `TRADILITY_BINANCE_TRADE_CREDENTIAL_COMMAND`, set `binance = true` in
  `~/.config/tradility/trading.toml`, then check a preview and place one small order. Also disable withdrawals
  on the current read-only key, which the Accounts panel shows can withdraw.
  **Requires human:** create the trade-enabled API key, store it, edit the finance and policy configs and place a test order.
- [ ] [manual:2026-11-01] **Enable Binance.US withdrawals (optional, high risk)** — the code is done and off by
  default. Needs a separate withdraw-enabled key restricted to this machine's IP behind
  `TRADILITY_BINANCE_WITHDRAW_CREDENTIAL_COMMAND`, destinations and caps under `[withdrawals]` in the policy and
  Binance.US's own address whitelist; test with a tiny amount.
  **Requires human:** an owner decision, a withdraw-enabled IP-restricted key, allowlisted destinations and a live test.
- [x] [manual:2026-11-01] **Replace or amend an open Schwab order** — orders can be previewed, sent and cancelled
  but not edited; add a replace (cancel plus new, or Schwab's replace endpoint) with the same preview and typed
  confirmation.
  Done 2026-12-23: preview, typed `REPLACE <id>`, Schwab's replace request. Tested against a fake broker only; try one small live replacement after the services restart.

- [ ] [manual:2026-11-01] **Fidelity live read** — Fidelity accounts are only known from monthly or quarterly
  statements (the latest is as of 2026-02-28), so their balances, positions and the "everything" totals are stale
  and there are no open orders. Fidelity has no individual API and SnapTrade's connection is read-only; options are a
  read-only authenticated browser session (windshield, with the 2FA handling the statement downloader already has),
  or an aggregator that supports Fidelity positions. Either one feeds `statement_accounts`' replacement.
  **Requires human:** choose a browser session or an aggregator, then sign in or create the account.
- [ ] [manual:2026-11-01] **Fidelity order submission (high risk, unofficial)** — decided against for now: only
  Fidelity's website can submit orders, so it would mean browser automation behind the same policy, caps, preview
  and audit log, and it may breach Fidelity's terms. Revisit if Fidelity or an aggregator adds trading.
  **Requires human:** an owner decision to revisit (terms of service, real money).

## Data Sources

- [x] **Alpha Vantage adapter** — `src/tradility/sources/alpha_vantage.py`; free tier with API key; better fundamentals and EPS data than yfinance; rate-limited (5 calls/min free tier)
  Done 2026-12-23 (`sources/alpha_vantage.py`, off without a key). Fundamentals and EPS only where Schwab has none; not tried against the live service.
- [x] **Schwab API adapter** — five-year price history, the finance pipeline's
  noninteractive rotating-token helper, live validation, and explicit Yahoo
  fallback landed in v0.2; remaining: add batched real-time quotes and surface
  token-health detail without exposing credentials
  Done 2026-12-23: batched real-time quotes already served the live view; token health is now in the trader status (`schwab_auth`) and the order pane.
- [x] **Binance API adapter** — `src/tradility/sources/binance.py`; native OHLCV for crypto tickers; eliminates Yahoo Finance proxy for `*-USD` pairs; reuse the finance pipeline's `api.binance.us` integration
  Done 2026-12-23 (`sources/binance.py`). The K3s pod's egress policy excludes Binance.US, so its runs still use Yahoo for coins.

## Indicators

- [x] **Trend — SMA / EMA** — 50 / 200-day simple moving averages and the combined long-term trend landed in v0.2; remaining: 20-day SMA plus 20 / 50 / 200-day EMAs
  The rest landed 2026-12-23.
- [x] **Momentum — MACD** — 12/26/9 default; signal line crossover; histogram
- [x] **Volatility — Bollinger Bands** — 20-day SMA ± 2σ; add `bb_upper`, `bb_lower`, `bb_signal` to output
- [x] **Volatility — ATR** — 14-day Average True Range; useful for position sizing
- [x] **Volume — OBV** — On-Balance Volume; trend confirmation

## Integration

- [ ] [manual:2026-11-04] **Finish portal federation** — configure Clockwork to
  link or reverse-proxy the standalone Tradility service, add optional provider
  contracts for To Invest targets and consolidated finances, then remove its
  duplicated Tradility template and domain API implementations after the
  standalone deployment is verified. (The page template is now a synced copy of
  the packaged one, not a duplicate to maintain.)
  2026-12-23: tradility's side of the provider contracts is done (`TRADILITY_TARGETS_URL`, `TRADILITY_FINANCES_URL`, see README).
  **Requires human:** verify the standalone deployment, then in Clockwork serve the two provider endpoints, link or proxy Tradility and remove the duplicated code (another repository).
- [x] **Standalone Tradility web application** — `tradility-web` serves the
  packaged indicator/detail UI and Tradility-owned analysis, order, refresh,
  account, transfer, and trader-proxy APIs without Clockwork.
- [x] **Legacy Clockwork to-tradility webpage** — `/to-tradility` loads
  `tradility-analysis.json`; retained temporarily as a migration fallback.

## Done

- [x] [manual:2026-12-23] **Upload build artifacts from CI.** The `build` job keeps the wheel and sdist for 14 days.
- [x] [manual:2026-12-23] **Run CI jobs only when relevant files change.** Jobs are skipped when a change cannot affect them (rules in `ci.yml`).
- [x] [bug-sweep:2026-11-29] Schwab token feeder rollback: `handover.sh pod-on` checks kubectl first and an EXIT trap removes drop-in and feeder on any failure (2026-12-23).
- [x] [manual:2026-11-30] **Link reinvested dividends** — a Schwab `Dividend Reinvest` trade is the buy of the shares it purchased. The shares count from that date, and those dollars are removed from the ticker's dividends so the payout is not counted twice.
- [x] [manual:2026-11-30] **Harden dividend name matching** — a Schwab payment with no ticker matches the canonical name first, then the position description when that name fits nothing, then an exact local override for names that stay ambiguous. The Sectors and Industries view lists payments that stay unattributed and tickers whose share count does not reconcile.
- [x] [manual:2026-11-30] **Restate stock splits in actual performance** — fills from before an ex-date are converted into today's shares, so a reverse split (such as AMTD, MVIS or BYND) no longer leaves the ticker out. A fraction cashed out or rounded up to one share per account still reconciles; a wider gap stays unreconciled.
- [x] [manual:2026-11-20] **Dividend-adjust Schwab price history** — Schwab's daily bars were raw (split-adjusted)
  closes, so the 255+ Schwab tickers showed price-only returns next to total-return benchmarks. Bars are now scaled
  at each ex-dividend date the way Yahoo does (matches its adjusted close exactly), with dividends cached daily and
  `--raw-prices` as the opt-out (#86). The 2026-11-20 refresh shows 325 adjusted, 0 raw.
- [x] [manual:2026-11-19] **One page template for standalone and Clockwork** — `templates/index.html` has an
  `embedded` switch; Clockwork carries a synced copy with a drift test (#85, Clockwork #230).
- [x] [manual:2026-11-20] **`run-job.sh` waits from job creation** — a failing log-follow no longer starts the
  300 s clock early and kills a running refresh; `JOB_WAIT` defaults to 1500 s (#88).

- [x] [manual:2026-11-06] **Order templates on the Clockwork page** — the same tab on `/to-tradility` (Clockwork
  #176), sharing the saved templates with the standalone application.
- [x] [manual:2026-11-06] **Two-sided ladders (straddles of orders)** — a template can hold buy rungs below and
  sell rungs above the price: one preview, one phrase naming both sides (`BUY 3 SELL 3 AAPL`), both sides in
  the per-order and daily limits, and the sell rungs checked against what the account holds before anything is
  sent.
- [x] [manual:2026-11-05] **Live prices for every ticker** — a top-bar Live control (off,
  5 s to 5 min) fetches one batch of Schwab and Binance.US prices; coin prices work
  with Binance trading off. (#53, #54)
- [x] [manual:2026-11-05] **Live indicators** — RSI, VWAP, moving averages, trend and the
  technical rating move with the live price from stored bars; the detail rating,
  range and indicator cards follow too. (#55, #59)
- [x] [manual:2026-11-05] **Fast orders refresh** — parallel broker requests and a
  recent-days merge (about 12 s instead of 2.5 minutes), with a user timer. (#55)
- [x] [manual:2026-11-05] **Never exchange the Schwab token per request** — one exchange
  per 20 minutes per process, locked across processes, with a failure backoff; the
  per-request exchange had got the refresh token revoked. (#57)
- [x] [manual:2026-11-05] **Serve strict JSON** — bare NaN in the export broke Safari;
  it is filled at the source and read as null by the servers. (#56)

- [x] **Qualitative company profiles** — attach cached, sourced names,
  descriptions, sector/industry or fund metadata, headquarters, website,
  exchange, employees, entity type, and freshness; leave official vision empty
  rather than generating one.
- [x] **Clickable stock-detail data** — each successful ticker carries a
  chart-ready five-year history, period returns, 52-week range, and transparent
  technical-rating components for the Clockwork detail view.
- [x] **Clockwork daily refresh** — the tracked wrapper and Clockwork-owned
  weekday user-systemd timer are installed; the dashboard exposes stale/run
  status and a safe manual refresh action.
- [x] **Multi-year trend baseline** — the default horizon is five years and
  each successful ticker includes 50/200-day simple moving averages plus a
  combined long-term trend signal alongside RSI and VWAP.

## Pending

- [ ] [codecov:2026-12-23] **Raise patch coverage on PR #102: 94.9772% patched, 33 changed lines have no test coverage.** Files: src/tradility/trading.py (8 missing, 94.28%), src/tradility/web.py (8 missing, 85.45%), src/tradility/sources/alpha_vantage.py (6 missing, 93.87%), src/tradility/sources/binance.py (5 missing, 94.18%), src/tradility/fetch.py (2 missing, 96.92%), and 3 more. Add tests for the uncovered lines. (codecov-pr:102, https://github.com/casonk/tradility/pull/102#issuecomment-8001013084)
- [x] [codecov:2026-11-20] **Raise patch coverage on PR #91: 85.7143% patched, 2 changed lines have no test coverage.** Files: src/tradility/profiles.py (1 missing, 80%), src/tradility/web.py (1 missing, 0%). Add tests for the uncovered lines. (codecov-pr:91, https://github.com/casonk/tradility/pull/91#issuecomment-7048949453) Done 2026-12-23 (`tests/test_coverage_gaps.py`).
- [x] [codecov:2026-11-20] **Raise patch coverage on PR #86: 84.8214% patched, 17 changed lines have no test coverage.** Files: src/tradility/dividends.py (13 missing, 85.05%), src/tradility/cli.py (2 missing, 0%), src/tradility/analyze.py (1 missing, 75%), src/tradility/fetch.py (1 missing, 94.73%). Add tests for the uncovered lines. (codecov-pr:86, https://github.com/casonk/tradility/pull/86#issuecomment-7037892369) Done 2026-12-23 (`tests/test_coverage_gaps.py`).

- [ ] [manual:2026-12-23] **Let the K3s refresh read Binance.US candles** — coins there still come from
  Yahoo because the egress policy leaves Binance.US out.
  **Requires human:** decide whether the pod may reach api.binance.us (public data, no key), then apply the policy.
