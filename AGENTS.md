# AGENTS.md

## Purpose

`tradility` is a standalone Python analytics and trading application that computes technical
indicators (RSI, VWAP) on investment ticker holdings and watchlists. It reads ticker lists from a finance pipeline's
`holdings-aggregate.json` export or from an explicit CLI argument, fetches OHLCV price data via
**yfinance** or Schwab, outputs a structured `tradility-analysis.json`, and ships its own optional
loopback web UI. Portfolio portals such as Clockwork are integrations, not runtime dependencies.

## Portfolio Standards

This repository follows the portfolio-wide conventions defined in
`../../util-repos/traction-control`. Read `traction-control/AGENTS.md`,
`traction-control/CHATHISTORY.md`, and `traction-control/LESSONSLEARNED.md` before making
cross-repo changes.

Shared utility repos available for common capabilities:

- `../../util-repos/archility` — architecture bootstrap, Graphviz diagrams, blueprint audits
- `../../util-repos/auto-pass` — KeePassXC-backed secret retrieval
- `../../util-repos/clockwork` — cron / systemd manifest rendering; tradility integrates here
- `../../util-repos/tachometer` — repo profiling and resource measurement
- `../../util-repos/nordility` — VPN switching
- `../../util-repos/shock-relay` — external messaging (Signal, Telegram, SMS, Gmail)
- `../../util-repos/dyno-lab` — unified test bench (fixtures, mocks, schema validation)
- `../../util-repos/crew-chief` — local Ollama LLM inference

## Repository Layout

```
src/tradility/
  __init__.py       — public re-exports
  __main__.py       — python -m tradility entry point
  cli.py            — argparse CLI (tradility command)
  fetch.py          — market-data selection (Schwab, Binance.US, yfinance fallback)
  indicators.py     — RSI, VWAP, SMA/EMA, MACD, Bollinger, ATR and OBV calculations
  intraday.py       — session VWAP from five-minute bars
  options.py        — read-only option chains and straddle costs
  analyze.py        — orchestration: load → fetch → compute → serialize
  benchmarks.py     — market / sector / industry benchmark returns (Vanguard ETFs, Yahoo industry indexes)
  actuals.py        — actual (trade-based) performance rebuilt from the order history
  splits.py         — Yahoo split history; restates pre-split fills into today's shares
  income.py         — Schwab dividend/interest; canonical name, then position description, then a local override
  web.py            — standalone loopback web application and domain APIs
  web_state.py      — owner-only manual order state and broker-export merge
  templates/        — packaged Tradility dashboard
  static/           — packaged standalone theme assets
tests/
  test_indicators.py
exports/            — gitignored; runtime JSON output lives here
docs/
  contributor-architecture-blueprint.md
  diagrams/repo-architecture.puml
  diagrams/repo-architecture.drawio
```

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

## Local CI Verification

Run before every push:

```bash
pre-commit run --all-files
pytest -q
```

## Sudo Boundary

Agents cannot run `sudo` in this environment. Complete non-elevated work and
validation, then give the user the exact elevated command to run if a live
system change requires it. Do not claim that change was applied until the
user shares the result.

## Architecture Notes

- Market/provider calls stay in their domain adapters. The web application reads local artifacts
  and may proxy only to Tradility's loopback trader service, preserving its credential boundary.
- Crypto tickers from Binance use bare symbols (`BTC`). `analyze.py` maps them to Yahoo Finance
  format (`BTC-USD`) for fetching and restores the original symbol in JSON output.
- `exports/` is gitignored. Never commit generated analysis JSON.
- The `--holdings` flag reads `holdings-aggregate.json` from the local finance pipeline.
  That pipeline's repo path is a local reference — record it in `REFS-LOCAL.md`.

## Backlog Data Sources

Built adapters live in `src/tradility/sources/`: Schwab (history, reusing the finance pipeline's
credentials), Binance.US (public coin candles) and Alpha Vantage (optional fundamentals).
