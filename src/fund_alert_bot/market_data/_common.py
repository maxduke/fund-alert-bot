"""Shared helpers and base class for market data providers."""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests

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
    Instrument,
    PriceBasis,
    RealtimeQuote,
)
from fund_alert_bot.market_data.provider import DateLike

_SINA_QUOTE_URL = "https://hq.sinajs.cn/list={symbol}"
_TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q={symbol}"
_REALTIME_HTTP_TIMEOUT_SECONDS = 8
_CN_TIMEZONE = ZoneInfo("Asia/Shanghai")
_CACHE_MAX_ENTRIES = 128
LOGGER = logging.getLogger(__name__)


def cn_today() -> date:
    """Return today's date in Asia/Shanghai."""

    return datetime.now(_CN_TIMEZONE).date()


def to_timestamp(value: DateLike) -> pd.Timestamp:
    """Convert a date-like value into a timezone-naive normalized Timestamp."""

    timestamp = pd.Timestamp(pd.to_datetime(value, errors="raise"))
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_localize(None)
    return timestamp.normalize()


def format_sina_etf_symbol(symbol: str) -> str:
    """Format a CN ETF symbol with Sina's lowercase exchange prefix."""

    normalized = symbol.lower()
    if normalized.startswith(("sh", "sz")):
        return normalized
    if normalized.startswith("5"):
        return f"sh{normalized}"
    if normalized.startswith("1"):
        return f"sz{normalized}"
    return normalized


def strip_exchange_prefix(symbol: str) -> str:
    """Remove an explicit leading ``sh`` or ``sz`` prefix."""

    normalized = symbol.lower()
    if normalized.startswith(("sh", "sz")):
        return normalized[2:]
    return symbol


def parse_sina_etf_quote(response: Any, symbol: str) -> RealtimeQuote:
    """Parse one Sina ``hq.sinajs.cn`` ETF response into a RealtimeQuote."""

    content = getattr(response, "content", b"")
    text = (
        bytes(content).decode("gb18030")
        if content
        else str(getattr(response, "text", ""))
    )
    match = re.search(r'var hq_str_([a-z]{2}\d{6})="([^"]*)"', text)
    if match is None:
        raise ValueError("Sina realtime response has no quote data.")
    if match.group(1) != format_sina_etf_symbol(symbol):
        raise ValueError("Sina realtime response symbol does not match.")
    values = match.group(2).split(",")
    if len(values) < 32:
        raise ValueError("Sina realtime response is incomplete.")
    quote_time = datetime.strptime(
        f"{values[30]} {values[31]}",
        "%Y-%m-%d %H:%M:%S",
    ).replace(tzinfo=_CN_TIMEZONE)
    price = read_positive_float(values[3], "Sina latest price")
    return RealtimeQuote(
        symbol=symbol,
        price=price,
        previous_close=read_text_float(values[2]),
        volume=read_text_float(values[8]),
        amount=read_text_float(values[9]),
        source="sina_fallback",
        fetched_at=quote_time,
    )


def parse_tencent_etf_quote(response: Any, symbol: str) -> RealtimeQuote:
    """Parse one Tencent ``qt.gtimg.cn`` ETF response into a RealtimeQuote."""

    content = getattr(response, "content", b"")
    text = (
        bytes(content).decode("gb18030")
        if content
        else str(getattr(response, "text", ""))
    )
    match = re.search(r'v_([a-z]{2}\d{6})="([^"]*)"', text)
    if match is None:
        raise ValueError("Tencent realtime response has no quote data.")
    if match.group(1) != format_sina_etf_symbol(symbol):
        raise ValueError("Tencent realtime response symbol does not match.")
    values = match.group(2).split("~")
    if len(values) < 38:
        raise ValueError("Tencent realtime response is incomplete.")
    if values[2].strip() != symbol:
        raise ValueError("Tencent realtime response bare symbol does not match.")
    quote_time = datetime.strptime(
        values[30].strip(),
        "%Y%m%d%H%M%S",
    ).replace(tzinfo=_CN_TIMEZONE)
    price = read_positive_float(values[3], "Tencent latest price")
    previous_close = read_text_float(values[4])
    lots = read_text_float(values[6])
    volume = None if lots is None else lots * 100.0
    slash_parts = values[35].split("/")
    if len(slash_parts) == 3:
        amount = read_text_float(slash_parts[2])
    else:
        wan = read_text_float(values[37])
        amount = None if wan is None else wan * 10000.0
    return RealtimeQuote(
        symbol=symbol,
        price=price,
        previous_close=previous_close,
        volume=volume,
        amount=amount,
        source="tencent",
        fetched_at=quote_time,
    )


def read_unix_timestamp(value: object) -> datetime:
    """Parse a positive Unix timestamp (seconds) into a UTC datetime."""

    timestamp = read_text_float(value)
    if timestamp is None or timestamp <= 0:
        raise ValueError("Realtime response has no valid timestamp.")
    return datetime.fromtimestamp(timestamp, tz=UTC)


def read_mapping_float(values: dict[str, object], key: str) -> float | None:
    """Read a finite float from a mapping entry, or return None."""

    return read_text_float(values.get(key))


def read_positive_float(value: object, label: str) -> float:
    """Parse a positive finite float or raise ValueError."""

    number = read_text_float(value)
    if number is None or number <= 0:
        raise ValueError(f"{label} must be positive and finite.")
    return number


def read_text_float(value: object) -> float | None:
    """Parse a finite float from text/number, returning None on invalid input."""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class BaseMarketDataProvider:
    """Shared caches, retries, and non-Eastmoney helpers for providers."""

    def _init_common(
        self,
        *,
        retries: int,
        retry_delay_seconds: float,
        latest_lookback_days: int,
        history_cache_ttl_seconds: float,
        realtime_spot_ttl_seconds: float,
        sina_failure_ttl_seconds: float,
        today_factory: Callable[[], date],
        http_get: Callable[..., Any] | None,
        ak_module: Any | None,
    ) -> None:
        self._retries = retries
        self._retry_delay_seconds = retry_delay_seconds
        self._latest_lookback_days = latest_lookback_days
        self._history_cache_ttl_seconds = history_cache_ttl_seconds
        self._realtime_spot_ttl_seconds = realtime_spot_ttl_seconds
        self._sina_failure_ttl_seconds = sina_failure_ttl_seconds
        self._today_factory = today_factory
        self._http_get = http_get or requests.get
        self._ak_module = ak_module

        self._history_cache: dict[
            tuple[str, str, str, str, str], tuple[float, pd.DataFrame]
        ] = {}
        self._etf_quote_cache: dict[tuple[str, str], tuple[float, RealtimeQuote]] = {}
        self._sina_failed_at: dict[str, float] = {}
        self._tencent_failed_at: dict[str, float] = {}
        self._request_counts: dict[str, int] = {}

    def _cache_max_entries(self) -> int:
        return _CACHE_MAX_ENTRIES

    def request_counts(self) -> dict[str, int]:
        """Return provider-visible logical attempts.

        Proxy-internal retries are not counted.
        """

        return self._request_counts.copy()

    def _count_request(self, kind: str) -> None:
        self._request_counts[kind] = self._request_counts.get(kind, 0) + 1

    def get_sina_etf_realtime_quote(self, instrument: Instrument) -> RealtimeQuote:
        """Return a bounded per-symbol Sina ETF quote with exchange timestamp."""

        if self._resolve_asset_type(instrument.asset_type) is not AssetType.CN_ETF:
            raise UnsupportedAssetTypeError("Realtime plan quotes require cn_etf.")
        symbol = strip_exchange_prefix(instrument.symbol)
        cached = self._read_etf_quote_cache("sina", symbol)
        if cached is not None:
            return cached
        failed_at = self._sina_failed_at.get(symbol)
        self._raise_if_source_cooling_down(
            "Sina",
            failed_at,
            ttl_seconds=self._sina_failure_ttl_seconds,
        )
        try:
            self._count_request("sina:realtime")
            response = self._http_get(
                _SINA_QUOTE_URL.format(symbol=format_sina_etf_symbol(symbol)),
                headers={"Referer": "https://finance.sina.com.cn"},
                timeout=_REALTIME_HTTP_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            quote = parse_sina_etf_quote(response, symbol)
        except Exception as exc:  # noqa: BLE001
            self._sina_failed_at[symbol] = time.monotonic()
            if len(self._sina_failed_at) > self._cache_max_entries():
                self._sina_failed_at.pop(next(iter(self._sina_failed_at)))
            LOGGER.warning(
                "Sina realtime ETF quote failed symbol=%s error=%s",
                symbol,
                exc,
            )
            raise MarketDataFetchError("Sina realtime ETF quote failed.") from exc
        self._sina_failed_at.pop(symbol, None)
        self._write_etf_quote_cache("sina", symbol, quote)
        return quote

    def get_tencent_etf_realtime_quote(self, instrument: Instrument) -> RealtimeQuote:
        """Return a bounded per-symbol Tencent ETF quote with exchange timestamp."""

        if self._resolve_asset_type(instrument.asset_type) is not AssetType.CN_ETF:
            raise UnsupportedAssetTypeError("Realtime plan quotes require cn_etf.")
        symbol = strip_exchange_prefix(instrument.symbol)
        cached = self._read_etf_quote_cache("tencent", symbol)
        if cached is not None:
            return cached
        failed_at = self._tencent_failed_at.get(symbol)
        self._raise_if_source_cooling_down(
            "Tencent",
            failed_at,
            ttl_seconds=self._sina_failure_ttl_seconds,
        )
        try:
            self._count_request("tencent:realtime")
            response = self._http_get(
                _TENCENT_QUOTE_URL.format(symbol=format_sina_etf_symbol(symbol)),
                timeout=_REALTIME_HTTP_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            quote = parse_tencent_etf_quote(response, symbol)
        except Exception as exc:  # noqa: BLE001
            self._tencent_failed_at[symbol] = time.monotonic()
            if len(self._tencent_failed_at) > self._cache_max_entries():
                self._tencent_failed_at.pop(next(iter(self._tencent_failed_at)))
            LOGGER.warning(
                "Tencent realtime ETF quote failed symbol=%s error=%s",
                symbol,
                exc,
            )
            raise MarketDataFetchError("Tencent realtime ETF quote failed.") from exc
        self._tencent_failed_at.pop(symbol, None)
        self._write_etf_quote_cache("tencent", symbol, quote)
        return quote

    def get_fund_type(self, symbol: str) -> str:
        """Return one fund's declared type from the per-symbol Xueqiu endpoint."""

        frame = self._call_with_retry(
            self._akshare.fund_individual_basic_info_xq,
            request_kind="xueqiu:metadata",
            symbol=strip_exchange_prefix(symbol),
        )
        if frame.empty or not {"item", "value"}.issubset(frame.columns):
            raise EmptyMarketDataError("Fund metadata is empty or malformed.")
        matches = frame.loc[
            frame["item"].astype(str).str.strip() == "基金类型", "value"
        ]
        if matches.empty or not str(matches.iloc[0]).strip():
            raise EmptyMarketDataError("Fund metadata has no declared fund type.")
        return str(matches.iloc[0]).strip()

    def _fetch_index_valuations(self, index_symbol: str) -> tuple[IndexValuation, ...]:
        return fetch_csindex_valuations(
            index_symbol,
            today=self._today_factory(),
            http_get=self._http_get,
        )

    def get_index_valuations(self, index_symbol: str) -> tuple[IndexValuation, ...]:
        """Read the exact index's official CSI file with a bounded request."""

        self._count_request("csindex:valuation")
        return self._fetch_index_valuations(index_symbol)

    def _call_with_retry(
        self,
        func: Callable[..., pd.DataFrame],
        *,
        attempts: int | None = None,
        request_kind: str | None = None,
        error_label: str = "Market data",
        **kwargs: object,
    ) -> pd.DataFrame:
        last_error: Exception | None = None
        retry_count = self._retries if attempts is None else attempts
        for attempt in range(1, retry_count + 1):
            try:
                if request_kind is not None:
                    self._count_request(request_kind)
                return func(**kwargs)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt == retry_count:
                    break
                if self._retry_delay_seconds > 0:
                    time.sleep(self._retry_delay_seconds)
        raise MarketDataFetchError(
            f"{error_label} call failed after {retry_count} attempts."
        ) from last_error

    def _read_history_cache(
        self,
        cache_key: tuple[str, str, str, str, str],
    ) -> pd.DataFrame | None:
        if self._history_cache_ttl_seconds <= 0:
            return None
        cached = self._history_cache.get(cache_key)
        if cached is not None:
            cached_at, history = cached
            if time.monotonic() - cached_at <= self._history_cache_ttl_seconds:
                return history.copy(deep=True)
            self._history_cache.pop(cache_key, None)

        # A wider request already fetched for the same instrument and basis can
        # satisfy a narrower request without another provider call.
        for candidate_key, (cached_at, history) in tuple(self._history_cache.items()):
            if (
                candidate_key[0] != cache_key[0]
                or candidate_key[1] != cache_key[1]
                or candidate_key[4] != cache_key[4]
            ):
                continue
            if time.monotonic() - cached_at > self._history_cache_ttl_seconds:
                self._history_cache.pop(candidate_key, None)
                continue
            if candidate_key[2] > cache_key[2] or candidate_key[3] < cache_key[3]:
                continue
            start = pd.Timestamp(cache_key[2])
            end = pd.Timestamp(cache_key[3])
            narrowed = history.loc[
                (history["date"] >= start) & (history["date"] <= end)
            ]
            if not narrowed.empty:
                return narrowed.reset_index(drop=True).copy(deep=True)
        return None

    def _write_history_cache(
        self,
        cache_key: tuple[str, str, str, str, str],
        history: pd.DataFrame,
    ) -> None:
        if self._history_cache_ttl_seconds > 0:
            self._history_cache.pop(cache_key, None)
            self._history_cache[cache_key] = (
                time.monotonic(),
                history.copy(deep=True),
            )
            if len(self._history_cache) > self._cache_max_entries():
                self._history_cache.pop(next(iter(self._history_cache)))

    def _read_etf_quote_cache(
        self,
        source: str,
        symbol: str,
    ) -> RealtimeQuote | None:
        cached = self._etf_quote_cache.get((source, symbol))
        if cached is None:
            return None
        cached_at, quote = cached
        if time.monotonic() - cached_at <= self._realtime_spot_ttl_seconds:
            return quote
        self._etf_quote_cache.pop((source, symbol), None)
        return None

    def _write_etf_quote_cache(
        self,
        source: str,
        symbol: str,
        quote: RealtimeQuote,
    ) -> None:
        if self._realtime_spot_ttl_seconds > 0:
            self._etf_quote_cache.pop((source, symbol), None)
            self._etf_quote_cache[(source, symbol)] = (time.monotonic(), quote)
            if len(self._etf_quote_cache) > self._cache_max_entries():
                self._etf_quote_cache.pop(next(iter(self._etf_quote_cache)))

    def _raise_if_source_cooling_down(
        self,
        source: str,
        failed_at: float | None,
        *,
        ttl_seconds: float,
    ) -> None:
        if failed_at is not None and (time.monotonic() - failed_at <= ttl_seconds):
            raise MarketDataFetchError(
                f"Recent {source} request failed; retry suppressed."
            )

    def _resolve_asset_type(self, asset_type: AssetType | str) -> AssetType:
        try:
            return AssetType(asset_type)
        except ValueError as exc:
            raise UnsupportedAssetTypeError(
                f"Unsupported asset type: {asset_type!r}"
            ) from exc

    def _resolve_price_basis(self, price_basis: PriceBasis | str) -> PriceBasis:
        try:
            return PriceBasis(price_basis)
        except ValueError as exc:
            raise ValueError(f"Unsupported price basis: {price_basis!r}") from exc

    @property
    def _akshare(self) -> Any:
        if self._ak_module is None:
            import akshare as ak

            self._ak_module = ak
        return self._ak_module
