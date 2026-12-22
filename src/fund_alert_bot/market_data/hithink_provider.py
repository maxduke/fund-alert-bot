"""Tonghuashun Hithink Financial API market data provider."""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import requests

from fund_alert_bot.market_data._common import (
    _CACHE_MAX_ENTRIES as _DEFAULT_CACHE_MAX_ENTRIES,
)
from fund_alert_bot.market_data._common import (
    _CN_TIMEZONE,
    BaseMarketDataProvider,
    cn_today,
    format_sina_etf_symbol,
    strip_exchange_prefix,
    to_timestamp,
)
from fund_alert_bot.market_data.exceptions import (
    EmptyMarketDataError,
    MarketDataFetchError,
    UnsupportedAssetTypeError,
)
from fund_alert_bot.market_data.index_valuation import (
    IndexValuation,
    fetch_csindex_valuations,
)
from fund_alert_bot.market_data.models import (
    AssetType,
    FundNav,
    Instrument,
    PriceBasis,
    RealtimeQuote,
)
from fund_alert_bot.market_data.normalize import (
    NORMALIZED_COLUMNS,
    PRICE_INPUT_COLUMNS,
    normalize_history,
)
from fund_alert_bot.market_data.provider import DateLike, MarketDataProvider

DEFAULT_HITHINK_BASE_URL = "https://fuyao.aicubes.cn"
HITHINK_SOURCE = "hithink"
SINA_HISTORY_SOURCE = "sina_history"
_SIX_DIGITS_RE = re.compile(r"[0-9]{6}")
_NON_RETRYABLE_CODES = frozenset({1001, 1002, 1003, 1004, 2001, 2003, 2004, 3001, 3004})
_RETRYABLE_CODES = frozenset({5001, 5002, 5003})
_NAV_RANGES: tuple[tuple[str, int], ...] = (
    ("week", 7),
    ("month", 30),
    ("tmonth", 90),
    ("hyear", 180),
    ("year", 365),
    ("twoyear", 730),
    ("tyear", 1095),
    ("fyear", 1825),
)
LOGGER = logging.getLogger(__name__)
_CACHE_MAX_ENTRIES = _DEFAULT_CACHE_MAX_ENTRIES


class HithinkMarketDataProvider(BaseMarketDataProvider, MarketDataProvider):
    """Fetch normalized market data from Hithink REST API with non-Eastmoney helpers.

    Intraday ETF pre-alerts use Tencent (``qt.gtimg.cn``, which exposes the
    exchange quote timestamp and avoids Sina HTTP 403 blocks on overseas VPS
    IPs), unadjusted ETF daily history delegates to Sina, trading calendars
    remain on Sina, index valuations remain on CSI official XLS, and fund-type
    metadata remains on Xueqiu.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_HITHINK_BASE_URL,
        timeout_seconds: int = 15,
        retries: int = 3,
        retry_delay_seconds: float = 0.5,
        latest_lookback_days: int = 45,
        history_cache_ttl_seconds: float = 300.0,
        fund_nav_cache_ttl_seconds: float = 300.0,
        realtime_spot_ttl_seconds: float = 30.0,
        sina_failure_ttl_seconds: float = 30.0,
        today_factory: Callable[[], date] = cn_today,
        http_get: Callable[..., Any] | None = None,
        ak_module: Any | None = None,
    ) -> None:
        cleaned_key = api_key.strip() if isinstance(api_key, str) else ""
        if not cleaned_key:
            raise ValueError("api_key must not be empty")
        cleaned_base_url = (
            base_url.strip().rstrip("/") if isinstance(base_url, str) else ""
        )
        if not cleaned_base_url:
            raise ValueError("base_url must not be empty")
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be at least 1")
        if retries < 1:
            raise ValueError("retries must be at least 1")
        if not math.isfinite(retry_delay_seconds) or retry_delay_seconds < 0:
            raise ValueError("retry_delay_seconds must be non-negative")
        if latest_lookback_days < 1:
            raise ValueError("latest_lookback_days must be at least 1")
        if (
            not math.isfinite(history_cache_ttl_seconds)
            or history_cache_ttl_seconds < 0
        ):
            raise ValueError("history_cache_ttl_seconds must be non-negative")
        if (
            not math.isfinite(fund_nav_cache_ttl_seconds)
            or fund_nav_cache_ttl_seconds < 0
        ):
            raise ValueError("fund_nav_cache_ttl_seconds must be non-negative")
        if (
            not math.isfinite(realtime_spot_ttl_seconds)
            or realtime_spot_ttl_seconds < 0
        ):
            raise ValueError("realtime_spot_ttl_seconds must be non-negative")
        if not math.isfinite(sina_failure_ttl_seconds) or sina_failure_ttl_seconds < 0:
            raise ValueError("sina_failure_ttl_seconds must be non-negative")

        self._init_common(
            retries=retries,
            retry_delay_seconds=retry_delay_seconds,
            latest_lookback_days=latest_lookback_days,
            history_cache_ttl_seconds=history_cache_ttl_seconds,
            realtime_spot_ttl_seconds=realtime_spot_ttl_seconds,
            sina_failure_ttl_seconds=sina_failure_ttl_seconds,
            today_factory=today_factory,
            http_get=http_get,
            ak_module=ak_module,
        )
        self._api_key = cleaned_key
        self._base_url = cleaned_base_url
        self._timeout_seconds = timeout_seconds
        self._fund_nav_cache_ttl_seconds = fund_nav_cache_ttl_seconds
        self._fund_nav_cache: dict[tuple[str, str], tuple[float, pd.DataFrame]] = {}
        self._daily_limited_on: date | None = None

    def _cache_max_entries(self) -> int:
        return _CACHE_MAX_ENTRIES

    def expected_history_source(
        self,
        asset_type: AssetType,
        price_basis: PriceBasis,
    ) -> str | None:
        """Return the expected confirmed history source for cache isolation."""

        resolved_asset = self._resolve_asset_type(asset_type)
        resolved_basis = self._resolve_price_basis(price_basis)
        if resolved_asset is AssetType.CN_ETF and resolved_basis is PriceBasis.QFQ:
            return HITHINK_SOURCE
        if (
            resolved_asset is AssetType.CN_ETF
            and resolved_basis is PriceBasis.UNADJUSTED
        ):
            return SINA_HISTORY_SOURCE
        if (
            resolved_asset
            in {AssetType.CN_STOCK, AssetType.CN_INDEX, AssetType.CN_OPEN_FUND}
            and resolved_basis is PriceBasis.UNADJUSTED
        ):
            return HITHINK_SOURCE
        return None

    def clear_caches(self) -> None:
        """Clear in-memory history and positive NAV caches on explicit refresh."""

        self._history_cache.clear()
        self._fund_nav_cache.clear()

    def get_history(
        self,
        instrument: Instrument,
        start_date: DateLike,
        end_date: DateLike,
        *,
        price_basis: PriceBasis = PriceBasis.UNADJUSTED,
    ) -> pd.DataFrame:
        """Return normalized daily history for an instrument."""

        asset_type = self._resolve_asset_type(instrument.asset_type)
        basis = self._resolve_price_basis(price_basis)
        if asset_type is not AssetType.CN_ETF and basis is not PriceBasis.UNADJUSTED:
            raise UnsupportedAssetTypeError(
                "Adjusted price history is currently supported only for cn_etf."
            )

        start_ts = to_timestamp(start_date)
        end_ts = to_timestamp(end_date)
        cache_key = (
            strip_exchange_prefix(instrument.symbol),
            asset_type.value,
            start_ts.strftime("%Y%m%d"),
            end_ts.strftime("%Y%m%d"),
            basis.value,
        )
        cached = self._read_history_cache(cache_key)
        if cached is not None:
            LOGGER.debug("Hithink history cache hit key=%s", cache_key)
            return cached

        raw_data, source = self._fetch_raw_history(
            instrument,
            asset_type,
            start_ts.date(),
            end_ts.date(),
            basis,
        )
        history = normalize_history(raw_data, asset_type, source=source)
        history = history[
            (history["date"] >= start_ts) & (history["date"] <= end_ts)
        ].reset_index(drop=True)
        if history.empty:
            raise EmptyMarketDataError(
                f"No market data returned for {instrument.symbol} "
                f"between {start_date} and {end_date}."
            )

        result = history[NORMALIZED_COLUMNS].copy()
        result.attrs.update(
            {
                "symbol": strip_exchange_prefix(instrument.symbol),
                "source": source,
                "price_basis": basis.value,
                "frequency": "daily",
            }
        )
        latest_in_result = pd.Timestamp(result["date"].iloc[-1])
        incomplete_today_request = (
            end_ts >= to_timestamp(self._today_factory()) and latest_in_result < end_ts
        )
        if not incomplete_today_request:
            self._write_history_cache(cache_key, result)
        return result

    def get_latest(self, instrument: Instrument) -> dict[str, object] | None:
        """Return the latest normalized row for an instrument."""

        asset_type = self._resolve_asset_type(instrument.asset_type)
        if asset_type is AssetType.CN_ETF:
            try:
                quote = self.get_etf_realtime_quote(instrument)
                return {
                    "date": pd.Timestamp(
                        quote.fetched_at.astimezone(_CN_TIMEZONE).date()
                    ),
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": quote.price,
                    "volume": quote.volume,
                    "amount": quote.amount,
                    "source": f"{quote.source}_realtime",
                }
            except MarketDataFetchError:
                pass
        elif asset_type is AssetType.CN_OPEN_FUND:
            try:
                nav = self.get_fund_nav(instrument)
            except EmptyMarketDataError:
                return None
            return {
                "date": pd.Timestamp(nav.date),
                "open": None,
                "high": None,
                "low": None,
                "close": nav.value,
                "volume": None,
                "amount": None,
                "source": nav.source,
            }

        end_date = self._today_factory()
        start_date = end_date - timedelta(days=self._latest_lookback_days)
        try:
            history = self.get_history(instrument, start_date, end_date)
        except EmptyMarketDataError:
            return None
        latest_row = history.iloc[-1].to_dict()
        return {
            key: None if pd.isna(value) else value for key, value in latest_row.items()
        }

    def get_etf_realtime_quote(self, instrument: Instrument) -> RealtimeQuote:
        """Return a bounded per-symbol Tencent ETF quote with exchange timestamp."""

        return self.get_tencent_etf_realtime_quote(instrument)

    def get_fund_nav(
        self,
        instrument: Instrument,
        nav_date: DateLike | None = None,
    ) -> FundNav:
        """Return a validated exact-date or latest feeder-fund unit NAV."""

        if (
            self._resolve_asset_type(instrument.asset_type)
            is not AssetType.CN_OPEN_FUND
        ):
            raise UnsupportedAssetTypeError("Unit NAV requires cn_open_fund.")

        symbol = strip_exchange_prefix(instrument.symbol)
        today = self._today_factory()
        expected = None if nav_date is None else to_timestamp(nav_date).date()
        nav_range = (
            "month"
            if expected is None
            else _select_nav_range((today - expected).days + 7)
        )
        history = self._fetch_open_fund_nav_frame(symbol, nav_range)
        history = history.loc[history["date"] <= to_timestamp(today)]
        if expected is not None:
            history = history.loc[history["date"] == to_timestamp(expected)]
        if history.empty:
            expected_text = "latest" if expected is None else str(expected)
            raise EmptyMarketDataError(
                f"No unit NAV returned for {symbol} on {expected_text}."
            )

        row = history.iloc[-1]
        value = pd.to_numeric(row["close"], errors="coerce")
        if pd.isna(value) or not math.isfinite(float(value)) or float(value) <= 0:
            raise EmptyMarketDataError(
                f"Unit NAV for {symbol} on {row['date'].date()} is invalid."
            )
        return FundNav(
            symbol=symbol,
            date=row["date"].date(),
            value=float(value),
            source=HITHINK_SOURCE,
        )

    def _fetch_index_valuations(self, index_symbol: str) -> tuple[IndexValuation, ...]:
        return fetch_csindex_valuations(
            index_symbol,
            today=self._today_factory(),
            http_get=self._http_get,
        )

    def _fetch_raw_history(
        self,
        instrument: Instrument,
        asset_type: AssetType,
        start_date: date,
        end_date: date,
        price_basis: PriceBasis,
    ) -> tuple[pd.DataFrame, str]:
        today = self._today_factory()
        if asset_type is AssetType.CN_ETF:
            if price_basis is PriceBasis.UNADJUSTED:
                raw_data = self._call_with_retry(
                    self._akshare.fund_etf_hist_sina,
                    request_kind="sina:history",
                    error_label="Auxiliary market data",
                    symbol=format_sina_etf_symbol(instrument.symbol),
                )
                return raw_data, SINA_HISTORY_SOURCE
            thscode = _format_thscode(instrument.symbol, AssetType.CN_ETF)
            clamped_start = max(start_date, _years_ago(today, 5) + timedelta(days=1))
            if clamped_start > end_date:
                raise EmptyMarketDataError(
                    f"Requested ETF history range ends before Hithink's 5-year window "
                    f"for {instrument.symbol}."
                )
            data = self._hithink_get(
                "/api/fund/market/historical",
                params={
                    "thscode": thscode,
                    "interval": "1d",
                    "start": _cn_day_start_ms(clamped_start),
                    "end": _cn_day_end_ms(end_date),
                },
                request_kind="hithink:etf_history",
            )
            returned_code = data.get("thscode")
            if returned_code is not None and str(returned_code).upper() != thscode:
                raise MarketDataFetchError(
                    f"Hithink ETF history returned unexpected symbol "
                    f"{returned_code!r} for {thscode}."
                )
            return _bars_to_frame(data.get("item")), HITHINK_SOURCE

        if asset_type is AssetType.CN_STOCK:
            thscode = _format_thscode(instrument.symbol, AssetType.CN_STOCK)
            clamped_start = max(start_date, _years_ago(today, 10) + timedelta(days=1))
            if clamped_start > end_date:
                raise EmptyMarketDataError(
                    f"Requested stock history range ends before Hithink's 10-year "
                    f"window for {instrument.symbol}."
                )
            data = self._hithink_get(
                "/api/a-share/prices/historical",
                params={
                    "thscode": thscode,
                    "interval": "1d",
                    "start": _cn_day_start_ms(clamped_start),
                    "end": _cn_day_end_ms(end_date),
                    "adjust": "none",
                },
                request_kind="hithink:stock_history",
            )
            return _bars_to_frame(data.get("item")), HITHINK_SOURCE

        if asset_type is AssetType.CN_INDEX:
            thscode = _format_thscode(instrument.symbol, AssetType.CN_INDEX)
            clamped_start = max(start_date, _years_ago(today, 5) + timedelta(days=1))
            if clamped_start > end_date:
                raise EmptyMarketDataError(
                    f"Requested index history range ends before Hithink's 5-year "
                    f"window for {instrument.symbol}."
                )
            data = self._hithink_get(
                "/api/a-share-index/prices/historical",
                params={
                    "thscode": thscode,
                    "interval": "1d",
                    "start": _cn_day_start_ms(clamped_start),
                    "end": _cn_day_end_ms(end_date),
                },
                request_kind="hithink:index_history",
            )
            return _bars_to_frame(data.get("item")), HITHINK_SOURCE

        if asset_type is AssetType.CN_OPEN_FUND:
            symbol = strip_exchange_prefix(instrument.symbol)
            nav_range = _select_nav_range((today - start_date).days + 7)
            frame = self._fetch_open_fund_raw_frame(symbol, nav_range)
            return frame, HITHINK_SOURCE

        raise UnsupportedAssetTypeError(f"Unsupported asset type: {asset_type!r}")

    def _fetch_open_fund_raw_frame(
        self,
        symbol: str,
        nav_range: str,
    ) -> pd.DataFrame:
        thscode = _format_thscode(symbol, AssetType.CN_OPEN_FUND)
        data = self._hithink_get(
            "/api/fund/performance/nav",
            params={
                "thscode": thscode,
                "range": nav_range,
                "nav_type": "unit",
            },
            request_kind="hithink:nav",
        )
        return _nav_items_to_frame(data.get("item"))

    def _fetch_open_fund_nav_frame(
        self,
        symbol: str,
        nav_range: str,
    ) -> pd.DataFrame:
        cache_key = (symbol, nav_range)
        if self._fund_nav_cache_ttl_seconds > 0:
            cached = self._fund_nav_cache.get(cache_key)
            if cached is not None:
                cached_at, frame = cached
                if time.monotonic() - cached_at <= self._fund_nav_cache_ttl_seconds:
                    return frame.copy(deep=True)
                self._fund_nav_cache.pop(cache_key, None)

        raw = self._fetch_open_fund_raw_frame(symbol, nav_range)
        normalized = normalize_history(
            raw, AssetType.CN_OPEN_FUND, source=HITHINK_SOURCE
        )
        if self._fund_nav_cache_ttl_seconds > 0:
            self._fund_nav_cache.pop(cache_key, None)
            self._fund_nav_cache[cache_key] = (
                time.monotonic(),
                normalized.copy(deep=True),
            )
            if len(self._fund_nav_cache) > self._cache_max_entries():
                self._fund_nav_cache.pop(next(iter(self._fund_nav_cache)))
        return normalized

    def _hithink_get(
        self,
        path: str,
        *,
        params: dict[str, Any],
        request_kind: str,
    ) -> dict[str, Any]:
        today = self._today_factory()
        if self._daily_limited_on == today:
            raise MarketDataFetchError(
                "Hithink daily quota reached; retry suppressed until tomorrow."
            )

        url = f"{self._base_url}{path}"
        last_error: Exception | None = None
        for attempt in range(1, self._retries + 1):
            self._count_request(request_kind)
            try:
                response = self._http_get(
                    url,
                    params=params,
                    headers={"X-api-key": self._api_key},
                    timeout=self._timeout_seconds,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt == self._retries:
                    break
                if self._retry_delay_seconds > 0:
                    time.sleep(self._retry_delay_seconds)
                continue

            status_code = getattr(response, "status_code", 200)
            payload = _try_read_json(response)
            code = payload.get("code") if isinstance(payload, dict) else None
            message = payload.get("message") if isinstance(payload, dict) else None
            request_id = (
                payload.get("request_id") if isinstance(payload, dict) else None
            )

            if status_code == 429 or code == 4001:
                message_text = str(message or "").lower()
                if "daily_limited" in message_text:
                    self._daily_limited_on = today
                    LOGGER.warning(
                        "Hithink daily quota reached; suppressing retries "
                        "date=%s request_id=%s",
                        today.isoformat(),
                        request_id,
                    )
                    raise MarketDataFetchError(
                        "Hithink daily quota reached (daily_limited)."
                    )
                last_error = MarketDataFetchError(
                    f"Hithink rate limited (code={code}, request_id={request_id})."
                )
                if attempt == self._retries:
                    raise last_error
                if self._retry_delay_seconds > 0:
                    time.sleep(self._retry_delay_seconds * attempt)
                continue

            if code == 3002:
                raise EmptyMarketDataError(
                    "Hithink market data is not ready yet (code=3002)."
                )

            if code in _NON_RETRYABLE_CODES or (
                isinstance(status_code, int)
                and 400 <= status_code < 500
                and status_code != 429
            ):
                raise MarketDataFetchError(
                    f"Hithink request rejected "
                    f"(http={status_code}, code={code}, request_id={request_id})."
                )

            if (
                (isinstance(status_code, int) and status_code >= 500)
                or code in _RETRYABLE_CODES
                or not isinstance(payload, dict)
            ):
                last_error = MarketDataFetchError(
                    f"Hithink upstream error "
                    f"(http={status_code}, code={code}, request_id={request_id})."
                )
                if attempt == self._retries:
                    raise last_error
                if self._retry_delay_seconds > 0:
                    time.sleep(self._retry_delay_seconds)
                continue

            if status_code != 200 or code != 0:
                raise MarketDataFetchError(
                    f"Hithink unexpected response "
                    f"(http={status_code}, code={code}, request_id={request_id})."
                )

            data = payload.get("data")
            if not isinstance(data, dict):
                raise MarketDataFetchError(
                    f"Hithink response data is missing or malformed "
                    f"(request_id={request_id})."
                )
            return data

        raise MarketDataFetchError(
            f"Hithink request failed after {self._retries} attempts."
        ) from last_error


def _format_thscode(symbol: str, asset_type: AssetType) -> str:
    raw = str(symbol).strip()
    lower = raw.lower()
    if asset_type is AssetType.CN_OPEN_FUND:
        bare = strip_exchange_prefix(lower)
        if not _SIX_DIGITS_RE.fullmatch(bare):
            raise MarketDataFetchError(
                f"Unsupported CN open-fund symbol for Hithink: {symbol!r}."
            )
        return f"{bare}.OF"

    if asset_type is AssetType.CN_ETF:
        if lower.startswith("sh") and _SIX_DIGITS_RE.fullmatch(lower[2:]):
            return f"{lower[2:]}.SH"
        if lower.startswith("sz") and _SIX_DIGITS_RE.fullmatch(lower[2:]):
            return f"{lower[2:]}.SZ"
        if not _SIX_DIGITS_RE.fullmatch(raw):
            raise MarketDataFetchError(
                f"Unsupported CN ETF symbol for Hithink: {symbol!r}."
            )
        if raw.startswith("5"):
            return f"{raw}.SH"
        if raw.startswith("1"):
            return f"{raw}.SZ"
        raise MarketDataFetchError(
            f"Unsupported CN ETF exchange for Hithink symbol: {symbol!r}."
        )

    if asset_type is AssetType.CN_STOCK:
        if lower.startswith(("sh", "sz", "bj")) and _SIX_DIGITS_RE.fullmatch(lower[2:]):
            return f"{lower[2:]}.{lower[:2].upper()}"
        if not _SIX_DIGITS_RE.fullmatch(raw):
            raise MarketDataFetchError(
                f"Unsupported CN stock symbol for Hithink: {symbol!r}."
            )
        if raw.startswith(("920", "4", "8")):
            return f"{raw}.BJ"
        if raw.startswith(("6", "9")):
            return f"{raw}.SH"
        if raw.startswith(("0", "3")):
            return f"{raw}.SZ"
        raise MarketDataFetchError(
            f"Unsupported CN stock exchange for Hithink symbol: {symbol!r}."
        )

    if asset_type is AssetType.CN_INDEX:
        if lower.startswith(("sh", "sz")) and _SIX_DIGITS_RE.fullmatch(lower[2:]):
            return f"{lower[2:]}.{lower[:2].upper()}"
        if not _SIX_DIGITS_RE.fullmatch(raw):
            raise MarketDataFetchError(
                f"Unsupported CN index symbol for Hithink: {symbol!r}."
            )
        if raw.startswith("399"):
            return f"{raw}.SZ"
        if raw.startswith("000"):
            return f"{raw}.SH"
        raise MarketDataFetchError(
            f"Unsupported CN index exchange for Hithink symbol: {symbol!r}."
        )

    raise UnsupportedAssetTypeError(f"Unsupported asset type: {asset_type!r}")


def _select_nav_range(days_needed: int) -> str:
    for range_name, span_days in _NAV_RANGES:
        if days_needed <= span_days:
            return range_name
    raise EmptyMarketDataError(
        "Requested feeder-fund NAV date is older than Hithink's 5-year range."
    )


def _years_ago(value: date, years: int) -> date:
    target_year = value.year - years
    try:
        return value.replace(year=target_year)
    except ValueError:
        return value.replace(year=target_year, day=28)


def _cn_day_start_ms(day: date) -> int:
    dt = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=_CN_TIMEZONE)
    return int(dt.timestamp() * 1000)


def _cn_day_end_ms(day: date) -> int:
    dt = datetime(day.year, day.month, day.day, 23, 59, 59, 999000, tzinfo=_CN_TIMEZONE)
    return int(dt.timestamp() * 1000)


def _ms_to_cn_date_str(value: object) -> str | None:
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ms):
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=_CN_TIMEZONE).date().isoformat()


def _bars_to_frame(items: object) -> pd.DataFrame:
    if not isinstance(items, list) or not items:
        return pd.DataFrame(columns=PRICE_INPUT_COLUMNS)
    rows: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            raise MarketDataFetchError("Hithink historical bar item is malformed.")
        rows.append(
            {
                "date": _ms_to_cn_date_str(item.get("date_ms")),
                "open": item.get("open_price"),
                "high": item.get("high_price"),
                "low": item.get("low_price"),
                "close": item.get("close_price"),
                "volume": item.get("volume"),
                "amount": item.get("turnover"),
            }
        )
    return pd.DataFrame(rows, columns=PRICE_INPUT_COLUMNS)


def _nav_items_to_frame(items: object) -> pd.DataFrame:
    columns = ["\u51c0\u503c\u65e5\u671f", "\u5355\u4f4d\u51c0\u503c"]
    if not isinstance(items, list) or not items:
        return pd.DataFrame(columns=columns)
    rows: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            raise MarketDataFetchError("Hithink NAV item is malformed.")
        rows.append(
            {
                "\u51c0\u503c\u65e5\u671f": _ms_to_cn_date_str(item.get("nav_date")),
                "\u5355\u4f4d\u51c0\u503c": item.get("unit_nav"),
            }
        )
    return pd.DataFrame(rows, columns=columns)


def _try_read_json(response: Any) -> object:
    try:
        return response.json()
    except Exception:  # noqa: BLE001
        return None
