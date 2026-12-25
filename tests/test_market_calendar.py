from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
import pytest

from fund_alert_bot.market_data import MarketCalendarUnavailableError
from fund_alert_bot.market_data.calendar import CNMarketCalendar


class FakeAkshareCalendar:
    def __init__(
        self,
        raw_data: Any | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.raw_data = raw_data
        self.error = error
        self.calls = 0

    def calendar_trade_date_hist_sina(self) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.raw_data is None:
            return pd.DataFrame()
        return self.raw_data


class FakeAkshareWithoutCalendar:
    pass


def test_cn_market_calendar_uses_akshare_trade_dates_and_caches() -> None:
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2024-04-30", "2024-05-06"]})
    )
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 4, 30)) is True
    assert calendar.is_trading_day(date(2024, 5, 1)) is False
    assert calendar.is_trading_day(date(2024, 5, 6)) is True
    assert fake_ak.calls == 1


def test_cn_market_calendar_refreshes_once_when_local_day_changes() -> None:
    current_day = date(2024, 1, 2)
    fake_ak = FakeAkshareCalendar(pd.DataFrame({"trade_date": ["2024-01-02"]}))
    calendar = CNMarketCalendar(ak_module=fake_ak, today_factory=lambda: current_day)

    assert calendar.is_trading_day(date(2024, 1, 2)) is True
    assert calendar.is_trading_day(date(2024, 1, 2)) is True
    assert fake_ak.calls == 1

    current_day = date(2024, 1, 3)
    fake_ak.raw_data = pd.DataFrame({"trade_date": ["2024-01-02", "2024-01-03"]})
    assert calendar.is_trading_day(date(2024, 1, 3)) is True
    assert calendar.is_trading_day(date(2024, 1, 3)) is True
    assert fake_ak.calls == 2


def test_failed_coverage_refresh_preserves_cached_holiday_status() -> None:
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2024-01-01", "2024-01-03"]})
    )
    calendar = CNMarketCalendar(
        ak_module=fake_ak,
        today_factory=lambda: date(2024, 1, 3),
    )

    assert calendar.confirmed_status(date(2024, 1, 2)) is False
    fake_ak.error = RuntimeError("refresh unavailable")
    with pytest.raises(MarketCalendarUnavailableError):
        calendar.confirmed_status(date(2024, 1, 4))

    assert calendar.confirmed_status(date(2024, 1, 2)) is False
    assert fake_ak.calls == 2


def test_failed_daily_refresh_preserves_only_historical_cached_dates() -> None:
    current_day = date(2024, 1, 3)
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2024-01-01", "2024-01-03", "2024-01-05"]})
    )
    calendar = CNMarketCalendar(ak_module=fake_ak, today_factory=lambda: current_day)

    assert calendar.confirmed_status(date(2024, 1, 2)) is False
    current_day = date(2024, 1, 4)
    fake_ak.error = RuntimeError("daily refresh unavailable")

    assert calendar.confirmed_status(date(2024, 1, 2)) is False
    with pytest.raises(MarketCalendarUnavailableError, match="refresh is unavailable"):
        calendar.confirmed_status(current_day)
    assert calendar.is_trading_day(date(2024, 1, 2)) is False
    assert fake_ak.calls == 2


def test_cn_market_calendar_accepts_chinese_date_column() -> None:
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"\u65e5\u671f": ["2024-01-02", "2024-01-03"]})
    )
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 1, 2)) is True
    assert calendar.is_trading_day(date(2024, 1, 1)) is False


def test_cn_market_calendar_accepts_numeric_akshare_dates() -> None:
    fake_ak = FakeAkshareCalendar(pd.DataFrame({"trade_date": [20240102]}))
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 1, 2)) is True


def test_cn_market_calendar_falls_back_to_weekday_when_akshare_fails() -> None:
    fake_ak = FakeAkshareCalendar(error=RuntimeError("AKShare unavailable"))
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 5, 1)) is True
    assert calendar.is_trading_day(date(2024, 5, 4)) is False


def test_cn_market_calendar_falls_back_when_akshare_tool_is_missing() -> None:
    calendar = CNMarketCalendar(ak_module=FakeAkshareWithoutCalendar())

    assert calendar.is_trading_day(date(2024, 5, 1)) is True
    assert calendar.is_trading_day(date(2024, 5, 4)) is False


def test_cn_market_calendar_falls_back_when_calendar_payload_is_unusable() -> None:
    fake_ak = FakeAkshareCalendar(pd.DataFrame({"not_a_date": ["2024-05-01"]}))
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 5, 1)) is True


def test_cn_market_calendar_handles_dataframe_like_payloads() -> None:
    fake_ak = FakeAkshareCalendar([{"trade_date": "2024-01-02"}])
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 1, 2)) is True


def test_confirmed_calendar_status_requires_date_inside_provider_coverage() -> None:
    calendar = CNMarketCalendar(
        ak_module=FakeAkshareCalendar(
            pd.DataFrame({"trade_date": ["2024-01-02", "2024-01-04"]})
        )
    )

    assert calendar.confirmed_status(date(2024, 1, 2)) is True
    assert calendar.confirmed_status(date(2024, 1, 3)) is False
    with pytest.raises(MarketCalendarUnavailableError, match="does not cover"):
        calendar.confirmed_status(date(2024, 1, 5))


def test_calendar_refreshes_when_cached_coverage_ends() -> None:
    class GrowingCalendar:
        def __init__(self) -> None:
            self.calls = 0

        def calendar_trade_date_hist_sina(self) -> pd.DataFrame:
            self.calls += 1
            end_date = "2024-01-05" if self.calls > 1 else "2024-01-04"
            return pd.DataFrame({"trade_date": ["2024-01-02", end_date]})

    fake_ak = GrowingCalendar()
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.confirmed_status(date(2024, 1, 2)) is True
    assert calendar.confirmed_status(date(2024, 1, 5)) is True
    assert fake_ak.calls == 2


def test_calendar_uses_weekday_fallback_when_refresh_fails() -> None:
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2024-01-02", "2024-01-04"]})
    )
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 1, 2)) is True
    fake_ak.error = RuntimeError("refresh unavailable")

    assert calendar.is_trading_day(date(2024, 1, 5)) is True
    assert fake_ak.calls == 2


def test_calendar_uses_weekday_fallback_when_refresh_stays_stale() -> None:
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2024-01-02", "2024-01-04"]})
    )
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.is_trading_day(date(2024, 1, 2)) is True
    assert calendar.is_trading_day(date(2024, 1, 5)) is True
    assert fake_ak.calls == 2


def test_confirmed_calendar_status_never_uses_weekday_fallback() -> None:
    calendar = CNMarketCalendar(
        ak_module=FakeAkshareCalendar(error=RuntimeError("unavailable"))
    )

    with pytest.raises(MarketCalendarUnavailableError, match="unavailable"):
        calendar.confirmed_status(date(2024, 1, 2))


_OFFICIAL_2027_WEEKDAY_HOLIDAYS = (
    date(2027, 1, 1),
    date(2027, 2, 5),
    date(2027, 2, 8),
    date(2027, 2, 9),
    date(2027, 2, 10),
    date(2027, 2, 11),
    date(2027, 2, 12),
    date(2027, 4, 5),
    date(2027, 5, 3),
    date(2027, 5, 4),
    date(2027, 5, 5),
    date(2027, 6, 9),
    date(2027, 9, 15),
    date(2027, 10, 1),
    date(2027, 10, 4),
    date(2027, 10, 5),
    date(2027, 10, 6),
    date(2027, 10, 7),
)


def test_supplemental_2027_calendar_when_sina_stops_at_2026() -> None:
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2026-01-05", "2026-12-31"]})
    )
    calendar = CNMarketCalendar(
        ak_module=fake_ak,
        today_factory=lambda: date(2027, 1, 1),
    )

    for holiday in _OFFICIAL_2027_WEEKDAY_HOLIDAYS:
        assert calendar.is_trading_day(holiday) is False
        assert calendar.confirmed_status(holiday) is False

    for trading_day in (
        date(2027, 1, 4),
        date(2027, 2, 4),
        date(2027, 2, 15),
        date(2027, 10, 8),
        date(2027, 12, 31),
    ):
        assert calendar.is_trading_day(trading_day) is True
        assert calendar.confirmed_status(trading_day) is True

    # Makeup weekend workdays remain closed for SSE/SZSE.
    for weekend in (
        date(2027, 1, 31),
        date(2027, 2, 14),
        date(2027, 5, 8),
        date(2027, 9, 26),
        date(2027, 10, 9),
    ):
        assert calendar.is_trading_day(weekend) is False
        assert calendar.confirmed_status(weekend) is False

    day = date(2027, 1, 1)
    trading_count = 0
    while day.year == 2027:
        if calendar.confirmed_status(day):
            trading_count += 1
        day += timedelta(days=1)
    assert trading_count == 243


def test_supplemental_2027_calendar_works_when_sina_fails() -> None:
    calendar = CNMarketCalendar(
        ak_module=FakeAkshareCalendar(error=RuntimeError("Sina down")),
        today_factory=lambda: date(2027, 1, 1),
    )

    assert calendar.is_trading_day(date(2027, 1, 1)) is False
    assert calendar.confirmed_status(date(2027, 1, 1)) is False
    assert calendar.is_trading_day(date(2027, 1, 4)) is True
    assert calendar.confirmed_status(date(2027, 1, 4)) is True


def test_sina_takes_precedence_over_supplemental_2027_calendar() -> None:
    # Synthetic upstream schedule where 2027-01-04 is closed and 2027-01-05 is open.
    fake_ak = FakeAkshareCalendar(
        pd.DataFrame({"trade_date": ["2026-12-31", "2027-01-05"]})
    )
    calendar = CNMarketCalendar(
        ak_module=fake_ak,
        today_factory=lambda: date(2027, 1, 4),
    )

    assert calendar.confirmed_status(date(2027, 1, 4)) is False
    assert calendar.confirmed_status(date(2027, 1, 5)) is True


def test_uncovered_2028_still_fails_confirmed_and_falls_back_to_weekday() -> None:
    fake_ak = FakeAkshareCalendar(pd.DataFrame({"trade_date": ["2026-12-31"]}))
    calendar = CNMarketCalendar(
        ak_module=fake_ak,
        today_factory=lambda: date(2028, 1, 3),
    )

    assert calendar.is_trading_day(date(2028, 1, 3)) is True
    with pytest.raises(MarketCalendarUnavailableError, match="does not cover"):
        calendar.confirmed_status(date(2028, 1, 3))


def test_coverage_warning_uses_supplemental_then_sina() -> None:
    fake_ak = FakeAkshareCalendar(pd.DataFrame({"trade_date": ["2026-12-31"]}))
    calendar = CNMarketCalendar(ak_module=fake_ak)

    assert calendar.coverage_warning(warn_days=30, today=date(2027, 6, 1)) is None
    assert fake_ak.calls == 0

    warning = calendar.coverage_warning(warn_days=30, today=date(2027, 12, 15))
    assert warning is not None and "2027-12-31" in warning
    assert fake_ak.calls == 1

    fake_ak_2028 = FakeAkshareCalendar(pd.DataFrame({"trade_date": ["2028-12-29"]}))
    calendar_2028 = CNMarketCalendar(ak_module=fake_ak_2028)
    assert (
        calendar_2028.coverage_warning(warn_days=30, today=date(2027, 12, 15)) is None
    )
    assert fake_ak_2028.calls == 1
