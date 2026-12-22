"""Market data providers and normalization helpers."""

from fund_alert_bot.market_data.akshare_provider import AkshareMarketDataProvider
from fund_alert_bot.market_data.calendar import CNMarketCalendar, MarketCalendar
from fund_alert_bot.market_data.exceptions import (
    EmptyMarketDataError,
    MarketCalendarUnavailableError,
    MarketDataFetchError,
    MarketDataNormalizeError,
    MarketDataProviderError,
    UnsupportedAssetTypeError,
)
from fund_alert_bot.market_data.hithink_provider import HithinkMarketDataProvider
from fund_alert_bot.market_data.models import (
    CONFIRMED_HISTORY_SOURCES,
    REALTIME_QUOTE_SOURCES,
    TRUSTED_FUND_NAV_SOURCES,
    AssetType,
    FundNav,
    Instrument,
    PriceBasis,
    RealtimeQuote,
)
from fund_alert_bot.market_data.provider import MarketDataProvider
from fund_alert_bot.market_data.proxy import (
    install_akshare_proxy,
    install_default_requests_timeout,
)

__all__ = [
    "AkshareMarketDataProvider",
    "AssetType",
    "CNMarketCalendar",
    "CONFIRMED_HISTORY_SOURCES",
    "EmptyMarketDataError",
    "FundNav",
    "HithinkMarketDataProvider",
    "Instrument",
    "install_akshare_proxy",
    "install_default_requests_timeout",
    "MarketCalendar",
    "MarketCalendarUnavailableError",
    "MarketDataFetchError",
    "MarketDataNormalizeError",
    "MarketDataProvider",
    "MarketDataProviderError",
    "PriceBasis",
    "REALTIME_QUOTE_SOURCES",
    "RealtimeQuote",
    "TRUSTED_FUND_NAV_SOURCES",
    "UnsupportedAssetTypeError",
]
