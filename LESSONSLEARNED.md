# LESSONSLEARNED.md

Tracked durable lessons for `tradility`.
Unlike `CHATHISTORY.md`, this file should keep only reusable lessons that should change how future sessions work in this repo.

## How To Use

- Read this file after `AGENTS.md` and before `CHATHISTORY.md` when resuming work.
- Add lessons that generalize beyond a single session.
- Keep entries concise and action-oriented.
- Do not use this file for transient status updates or full session logs.
- Before final reporting for meaningful work, either add any durable lesson
  discovered during the request or explicitly report why no durable lesson was
  added.

## Lessons

- **Benchmark persisted mutations through the canonical store, with a bounded synthetic namespace.**
  A loopback-only Tachometer endpoint may bypass browser CSRF only with the explicit safe-mutation
  header. Keep its state outside real tickers, cap it to one inert row, and use the same validation,
  atomic save, permissions, and readback path as the owner UI; never call a broker from a benchmark.
- Keep the standalone web process on local artifacts and a narrow loopback
  proxy to the credential-holding trader service. Package the templates and
  default theme with the `web` extra, bind loopback by default, require CSRF
  for browser mutations, and treat portfolio navigation, targets, finances,
  and scheduling as optional provider integrations.
- Document the repository around its real execution, curation, or integration flow instead of only the top-level folder list.
- Keep local-only, private, reference-only, or generated boundaries explicit so published or runtime behavior is not confused with offline material or non-committable inputs.
- Keep tracked examples, fixtures, and `.example` templates scrubbed of real paths, usernames, hostnames, account identifiers, or other instance-specific values; real operator data belongs only in gitignored local config.
- If the repo exposes a dashboard or admin surface, keep loopback-safe defaults in the app itself and treat wider network exposure as an explicit trust-boundary decision rather than a documentation assumption.
- Re-run repo-appropriate validation after changing generated artifacts, diagrams, workflows, or other CI-facing files so formatting and compatibility issues are caught before push.
- True intraday VWAP resets each session; on daily bar data use a rolling-window proxy and document the distinction clearly in both code and output JSON so consumers are not misled.
- Crypto tickers from Binance use bare symbols (BTC, ETH). yfinance requires the -USD suffix (BTC-USD). Map at fetch time and restore original symbol in output to keep JSON consistent with holdings-aggregate.json.
- Broker platform features and broker API capabilities are separate contracts.
  Keep OAuth/refresh-token ownership in the governed credential pipeline, pass
  only a short-lived access token across the adapter boundary, and verify each
  research field has supported API access before promising it in Tradility.
- A derived buy/hold/sell label must name itself as a technical composite,
  publish its component scores and methodology, and explicitly avoid implying
  analyst consensus or investment advice. Keep authorized third-party ratings
  as a separate source contract.
- Slow-changing qualitative metadata belongs in a source-labeled TTL cache,
  separate from daily price provenance. Preserve stale cached profiles through
  transient provider failures, keep list payloads compact, and never present a
  generated business summary as an official company mission or vision.

- **A reinvested dividend is a trade, not an order.** Schwab posts it as a `TRADE` with no order id, so it is absent from the order history. Older rows are labeled `Dividend Reinvest`; current rows name the security and sit within a few days of that dividend. Keep the company-named ones only when the dividend matches, because a money-market sweep has the same shape. Read the trade history in 90-day windows and split a page that comes back full. Count the shares from the reinvestment date and take those dollars out of the dividends; counting both the shares and the cash overstates the return.
- **Never run the Schwab token command per request.** Schwab rotates the refresh token on every
  exchange and revokes it when an old one is replayed, so a poll (the Live quotes) or a frequent
  timer that exchanges each time, with overlapping processes, kills the credential until someone
  re-authorizes in a browser. Go through `resolve_access_token` (one exchange per 20 minutes per
  process, a lock across processes, a one-minute failure backoff), keep the timers sparse, and never
  write the access token to disk.
- **A JSON endpoint must be checked with a strict parser.** Python and Chromium accept bare `NaN`;
  Safari's `Response.json()` rejects it ("The string did not match the expected pattern") and every
  call that follows, such as the refresh token fetch, fails. Fill gaps before exporting, read NaN as
  null on the way out, and test responses with `parse_constant` raising.

- **Test an order-placing screen against a fake trader service, never the real brokers.** Start
  `trader_service` in a thread with the policy and the scripted `Fake` broker from `tests/test_trading.py`, point
  the web app at it with `TRADILITY_TRADER_URL`, and drive the page in a real browser: preview sends nothing, a
  wrong phrase sends nothing, a full ladder places in order, a refused rung stops the rest, and the audit trail
  shows each step. A preview against the real trader still calls the broker's preview API on a real account.
- **A batch of real orders needs its own confirmation rule.** A ladder always needs its typed phrase, even when
  the policy lets single orders go with a click, is re-checked against the current price before the first order
  is sent, and stops at the first rung that fails so it never leaves unexpected gaps. Every rung still obeys the
  per-order cap and price band, and the whole must fit in the daily total.

### 2026-11-15 — The scheduled refresh in K3s: what broke and what it taught

- A job whose every source can fail must never write "nothing" over an existing export. The order step replaced the
  order history with an empty file when no broker was reachable; it now keeps the previous export, and the K3s pod does
  not fetch orders at all (the host timer that holds the credentials owns that file).
- Never prove a job against live outputs it can overwrite. Use a scratch copy of the data folders for a trial run.
- curl's resolver (behind yfinance) gives up when the egress policy refuses the first search-domain lookup. Pods that
  use it need `ndots: 1` so the real hostname is asked first.
- yfinance can return leftover header rows inside the bars; coerce to numbers and drop rows with no close instead of
  letting one ticker fail the whole run.
- A trigger drop-in named `99-` still lost to the unit's own `local.conf`. Name it `zz-` and verify the effective
  `ExecStart` after installing it.

### 2026-11-20 — The K3s refresh runs a baked image, and a wait must not start with a side channel

- The scheduled refresh runs the image built by `deploy/k3s/build-image.sh`, not the checkout. Merged code takes effect
  only after rebuilding the image; for a manual run also `feed-token.sh feed`, then create a Job from
  `cronjob/tradility-refresh`. Check the export (for example its `dividend_adjustment` block) rather than the merge.
- `run-job.sh` started its deadline when `kubectl logs -f` returned, and that call can fail at once (inotify limit), so
  a refresh that needs about five minutes was deleted mid-run. Measure a deadline from the thing it bounds, never from a
  convenience call, and test with that call failing.
- A killed pod can leave the shared `flock` held for a moment: the next job exited in under a second with no output.
  A silent instant exit from a `flock --nonblock` wrapper means the lock; retry after the old pod is gone.

### 2026-11-30 — A broker description is a fallback, not the company name

- Match a Schwab dividend to the canonical company name first. The position description shares words across funds, so using it as the only name false-matches a short name that also appears inside a longer one.
- When one canonical name leads by less than the margin, the position descriptions may confirm that same name. They may not award the payment to a different holding. When the canonical names tie, or none fit, leave the payment unattributed.
- Schwab glues a suffix onto the previous word (`AVERAGEETF`, `FSPONSORED`, `CORPORATEBD`) and sometimes two words (`SIRIUSXM`). Split those before scoring. What is still ambiguous belongs in the local description-to-ticker file, not in a guessed match. The tracked example carries no account data.

### 2026-11-30 — A split's leftover fraction is not a broken share count

- Restate a fill from before an ex-date into today's shares (quantity times each later ratio, price divided by the same factor) before comparing it with the holding. A fill on the ex-date is already in the new shares.
- Brokers do not keep the fraction. Some pay cash for it and some round it up to one whole share, so the holding can differ from the restated fills by less than one share per account per split. Allow that slack. A larger gap is a transfer or a missing trade and stays unreconciled.
- The cash paid for a fraction is not in the order history, so the position's gain still includes that fraction's cost.
