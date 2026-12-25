"""CN market trading calendar helpers."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import pandas as pd

from fund_alert_bot.market_data.exceptions import MarketCalendarUnavailableError

LOGGER = logging.getLogger(__name__)

AKSHARE_TRADE_DATE_COLUMNS = ("trade_date", "\u65e5\u671f")
_CN_TIMEZONE = ZoneInfo("Asia/Shanghai")
DEFAULT_CALENDAR_FAILURE_COOLDOWN_SECONDS = 300.0

# Official SSE/SZSE weekday closures beyond upstream Sina calendar coverage
# (上证函〔2026〕4229号). Weekends are always treated as non-trading days.
_SUPPLEMENTAL_CN_HOLIDAYS_BY_YEAR: dict[int, frozenset[date]] = {
    2027: frozenset(
        {
            # 元旦 (Jan 1 Fri - Jan 3 Sun)
            date(2027, 1, 1),
            # 春节 (Feb 5 Fri - Feb 13 Sat)
            date(2027, 2, 5),
            date(2027, 2, 8),
            date(2027, 2, 9),
            date(2027, 2, 10),
            date(2027, 2, 11),
            date(2027, 2, 12),
            # 清明节 (Apr 3 Sat - Apr 5 Mon)
            date(2027, 4, 5),
            # 劳动节 (May 1 Sat - May 5 Wed)
            date(2027, 5, 3),
            date(2027, 5, 4),
            date(2027, 5, 5),
            # 端午节 (Jun 9 Wed)
            date(2027, 6, 9),
            # 中秋节 (Sep 15 Wed)
            date(2027, 9, 15),
            # 国庆节 (Oct 1 Fri - Oct 7 Thu)
            date(2027, 10, 1),
            date(2027, 10, 4),
            date(2027, 10, 5),
            date(2027, 10, 6),
            date(2027, 10, 7),
        }
    ),
}


def _cn_today() -> date:
    return datetime.now(_CN_TIMEZONE).date()


class MarketCalendar(Protocol):
    """Calendar interface used by scheduled market checks."""

    def is_trading_day(self, check_date: date) -> bool:
        """Return whether the market is expected to trade on check_date."""
        ...

    def confirmed_status(self, check_date: date) -> bool:
        """Return provider-confirmed status or fail when coverage is unavailable."""
        ...


class CNMarketCalendar:
    """CN trading calendar backed by AKShare with weekday fallback."""

    def __init__(
        self,
        *,
        ak_module: Any | None = None,
        today_factory: Callable[[], date] = _cn_today,
        failure_retry_cooldown_seconds: float = (
            DEFAULT_CALENDAR_FAILURE_COOLDOWN_SECONDS
        ),
    ) -> None:
        self._ak_module = ak_module
        self._today_factory = today_factory
        self._failure_retry_cooldown_seconds = failure_retry_cooldown_seconds
        self._trade_days: set[date] | None = None
        self._loaded_on: date | None = None
        self._load_attempted_on: date | None = None
        self._load_failed_at: float | None = None
        self._coverage_refresh_on: date | None = None
        self._coverage_refresh_failed = False
        self._coverage_refresh_failed_at: float | None = None

    def is_trading_day(self, check_date: date) -> bool:
        """Return True when check_date is a CN trading day."""

        was_cached = self._trade_days is not None
        trade_days = self._load_trade_days()
        if self._cache_is_stale_for(check_date):
            return _supplemental_or_weekday(check_date)
        if was_cached and trade_days is not None and check_date > max(trade_days):
            trade_days = self._load_trade_days(refresh=True)
        if trade_days is None or check_date > max(trade_days):
            return _supplemental_or_weekday(check_date)
        return check_date in trade_days

    def confirmed_status(self, check_date: date) -> bool:
        """Return status only when the loaded or supplemental calendar covers date."""

        was_cached = self._trade_days is not None
        trade_days = self._load_trade_days()
        if trade_days is None:
            supplemental = _supplemental_status(check_date)
            if supplemental is not None:
                return supplemental
            raise MarketCalendarUnavailableError("CN trade calendar is unavailable.")
        if self._cache_is_stale_for(check_date):
            supplemental = _supplemental_status(check_date)
            if supplemental is not None:
                return supplemental
            raise MarketCalendarUnavailableError(
                "CN trade calendar refresh is unavailable for the requested date."
            )
        if was_cached and not _covers(trade_days, check_date):
            trade_days = self._load_trade_days(refresh=True)
        if trade_days is not None and _covers(trade_days, check_date):
            return check_date in trade_days
        supplemental = _supplemental_status(check_date)
        if supplemental is not None:
            return supplemental
        raise MarketCalendarUnavailableError(
            f"CN trade calendar does not cover {check_date.isoformat()}."
        )

    def coverage_warning(
        self,
        *,
        warn_days: int = 30,
        today: date | None = None,
    ) -> str | None:
        """Return a warning when remaining calendar coverage is below warn_days."""

        current_day = today or self._today_factory()
        max_covered = _supplemental_coverage_end()
        if max_covered is None or (max_covered - current_day).days < warn_days:
            trade_days = self._load_trade_days()
            if trade_days:
                provider_max = max(trade_days)
                max_covered = (
                    provider_max
                    if max_covered is None
                    else max(max_covered, provider_max)
                )
        if max_covered is None:
            return (
                "CN trade calendar coverage could not be determined because "
                "no local supplemental schedule exists and Sina failed to load."
            )
        remaining = (max_covered - current_day).days
        if remaining < warn_days:
            return (
                f"CN trade calendar coverage ends on {max_covered.isoformat()} "
                f"({remaining} day(s) remaining). Update supplemental holidays "
                "or confirm upstream Sina calendar publication."
            )
        return None

    def _load_trade_days(self, *, refresh: bool = False) -> set[date] | None:
        today = self._today_factory()
        now = time.monotonic()
        if not refresh:
            if self._loaded_on == today:
                return self._trade_days
            if self._load_attempted_on == today and self._is_cooling_down(
                self._load_failed_at, now
            ):
                return self._trade_days
            self._load_attempted_on = today
        elif self._coverage_refresh_on == today:
            if not self._coverage_refresh_failed:
                return self._trade_days
            if self._is_cooling_down(self._coverage_refresh_failed_at, now):
                return None
        else:
            self._coverage_refresh_on = today
            self._coverage_refresh_failed = False
            self._coverage_refresh_failed_at = None

        try:
            raw_data = self._akshare.calendar_trade_date_hist_sina()
            trade_days = _extract_trade_days(raw_data)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "Failed to load CN trade calendar from AKShare; "
                "falling back to weekday logic: %s",
                exc,
            )
            if refresh:
                self._coverage_refresh_failed = True
                self._coverage_refresh_failed_at = now
            else:
                self._load_failed_at = now
            return None if refresh else self._trade_days

        if trade_days is None:
            LOGGER.warning(
                "AKShare CN trade calendar was empty or missing a date column; "
                "falling back to weekday logic."
            )
            if refresh:
                self._coverage_refresh_failed = True
                self._coverage_refresh_failed_at = now
            else:
                self._load_failed_at = now
            return None if refresh else self._trade_days

        self._trade_days = trade_days
        self._loaded_on = today
        self._load_failed_at = None
        self._coverage_refresh_failed = False
        self._coverage_refresh_failed_at = None
        return self._trade_days

    def _is_cooling_down(self, failed_at: float | None, now: float) -> bool:
        return (
            failed_at is not None
            and now - failed_at < self._failure_retry_cooldown_seconds
        )

    def _cache_is_stale_for(self, check_date: date) -> bool:
        today = self._today_factory()
        return (
            self._trade_days is not None
            and self._loaded_on != today
            and check_date >= today
        )

    @property
    def _akshare(self) -> Any:
        if self._ak_module is None:
            import akshare as ak

            self._ak_module = ak
        return self._ak_module


def _supplemental_status(check_date: date) -> bool | None:
    holidays = _SUPPLEMENTAL_CN_HOLIDAYS_BY_YEAR.get(check_date.year)
    if holidays is None:
        return None
    return check_date.weekday() < 5 and check_date not in holidays


def _supplemental_or_weekday(check_date: date) -> bool:
    supplemental = _supplemental_status(check_date)
    if supplemental is not None:
        return supplemental
    return is_cn_market_weekday(check_date)


def _supplemental_coverage_end() -> date | None:
    if not _SUPPLEMENTAL_CN_HOLIDAYS_BY_YEAR:
        return None
    return date(max(_SUPPLEMENTAL_CN_HOLIDAYS_BY_YEAR), 12, 31)


def is_cn_market_weekday(check_date: date) -> bool:
    """Return True for Monday-Friday fallback scheduling."""

    return check_date.weekday() < 5


def _covers(trade_days: set[date], check_date: date) -> bool:
    return min(trade_days) <= check_date <= max(trade_days)


def _extract_trade_days(raw_data: Any) -> set[date] | None:
    if raw_data is None:
        return None

    frame = pd.DataFrame(raw_data)
    if frame.empty:
        return None

    date_column = _find_trade_date_column(frame)
    if date_column is None:
        return None

    raw_dates = frame[date_column]
    if pd.api.types.is_numeric_dtype(raw_dates):
        parsed_dates = pd.to_datetime(
            raw_dates.astype(str),
            format="%Y%m%d",
            errors="coerce",
        )
    else:
        parsed_dates = pd.to_datetime(raw_dates, errors="coerce")

    trade_days = set(parsed_dates.dropna().dt.date.tolist())
    if not trade_days:
        return None
    return trade_days


def _find_trade_date_column(frame: pd.DataFrame) -> str | None:
    for column in AKSHARE_TRADE_DATE_COLUMNS:
        if column in frame.columns:
            return column
    return None
