# REFS-PUBLIC.md — Public References

> Record external public repositories, datasets, documentation, APIs, or other
> public resources that this repository utilizes or depends on.
> This file is tracked and intentionally kept free of private or local-only details.

## Public Repositories

- https://github.com/ranaroussi/yfinance — fallback OHLCV data source; MIT license
- https://github.com/pallets/flask — optional standalone web application framework; BSD-3-Clause

## Public Datasets and APIs

- https://finance.yahoo.com — price data served via yfinance; equities, ETFs, and crypto (`*-USD` pairs)
- https://api.schwabapi.com/ — primary price-history source plus read-only
  order, transaction, income, and split data for configured Schwab accounts
- https://api.binance.us/ — read-only order history for configured Binance accounts
- https://digital.fidelity.com/ftgw/digital/trade-equity/index/orderEntry —
  Fidelity order-entry surface used by the optional reviewed browser workflow

## Documentation and Specifications

- https://pandas.pydata.org/docs/ — DataFrame and Series operations used throughout
- https://flask.palletsprojects.com/ — standalone web application and testing APIs
- https://developer.schwab.com/ — Schwab Trader API documentation and app registration
- https://developers.binance.us/ — Binance.US API documentation
- https://school.stockcharts.com/doku.php?id=technical_indicators:relative_strength_index_rsi — RSI definition
- https://school.stockcharts.com/doku.php?id=technical_indicators:vwap_intraday — VWAP definition

## Notes

- yfinance data quality varies by ticker; crypto pairs use Yahoo's `SYMBOL-USD` convention.
- The rolling VWAP implemented here is a daily-bar proxy, not true intraday VWAP.
