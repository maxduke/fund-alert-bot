# Support optional Hithink market-data provider

`MARKET_DATA_PROVIDER` selects the market-data backend: `akshare` remains the
default, and `hithink` opts into the official Tonghuashun Hithink Financial
API (`https://fuyao.aicubes.cn`). Enabling `hithink` requires
`HITHINK_FINANCE_API_KEY`, sent over HTTPS in the `X-api-key` header and never
logged, echoed in error messages, or committed to version control.

When `MARKET_DATA_PROVIDER=hithink` is selected, Hithink serves:

- Reference ETF forward-adjusted (`qfq`) daily history via
  `GET /api/fund/market/historical`.
- Open-ended feeder-fund exact-date and latest unit NAV via
  `GET /api/fund/performance/nav?nav_type=unit`.
- A-share stock unadjusted daily history via
  `GET /api/a-share/prices/historical?adjust=none`.
- Exchange-listed CN index daily history via
  `GET /api/a-share-index/prices/historical`.

The following responsibilities deliberately remain outside Hithink:

- Intraday ETF pre-alerts use Tencent (`qt.gtimg.cn`, `source=tencent`), not
  Hithink `/api/fund/market/snapshot` or Sina `hq.sinajs.cn`: live verification
  confirmed that Hithink snapshot `data.timestamp` tracks server wall-clock
  time instead of exchange quote time (violating ADR 0008), and Sina returns
  HTTP 403 Forbidden to overseas VPS IPs. Tencent provides exact exchange quote
  timestamps (`YYYYMMDDHHMMSS` in `Asia/Shanghai`).
- Unadjusted ETF daily history delegates to Sina (`fund_etf_hist_sina`) because
  Hithink ETF historical prices are fixed `qfq` and must not be relabeled as
  unadjusted.
- The CN trading calendar stays on `CNMarketCalendar` (Sina) because Hithink
  `/api/a-share/calendar/trading-days` covers only `[today - 1 year, today]`
  without future dates.
- Index valuations remain on the CSI official indicator XLS source (ADR 0019).
- Feeder-fund QDII/overseas type verification remains on Xueqiu
  (`fund_individual_basic_info_xq`) because Hithink `profile/detail` omits a
  fund-type field.
- Non-exchange indices unsupported by Hithink (such as `.CSI` codes) fail
  closed without substitution.

Hithink error handling stays bounded and fail-closed:

- HTTP 429 or `code=4001` with `rate_limited` retries with bounded backoff;
  `daily_limited` stops retries immediately and suppresses further Hithink
  requests until the next `Asia/Shanghai` calendar day.
- `code=3002` (data not yet ready) raises `EmptyMarketDataError` without retry.
- `1xxx`, `2xxx`, `3001`, and `3004` fail closed without retry.
- `5xxx`, HTTP 5xx, network errors, and malformed JSON retry within the
  configured budget.

Shared trusted source constants define accepted confirmed-history and unit-NAV
sources (`akshare_eastmoney` and `hithink`) and realtime quote sources
(`eastmoney`, `sina_fallback`, and `tencent`). Because different providers can compute
slightly different forward-adjusted histories, switching providers triggers a
full-window fetch and atomically replaces mismatched `source` rows for that
series in `market_daily_history` only after the replacement fetch succeeds,
preventing mixed-source series or data loss on failed refreshes.
