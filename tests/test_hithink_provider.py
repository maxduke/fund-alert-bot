from __future__ import annotations

import logging
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import requests

import fund_alert_bot.market_data.hithink_provider as hithink_module
from fund_alert_bot import main
from fund_alert_bot.checks import (
    _history_with_persistent_cache,
    evaluate_position_profit_rules,
)
from fund_alert_bot.config import (
    NotificationSettings,
    Settings,
    load_settings,
)
from fund_alert_bot.db import (
    _apply_nav_purchase_to_position,
    add_enhanced_dca_rule,
    add_position_profit_rule,
    create_scheduled_dca_occurrence,
    initialize_database,
    load_market_history,
    open_connection,
    upsert_fund_nav,
    upsert_market_history,
    upsert_position_snapshot,
    write_transaction,
)
from fund_alert_bot.market_data import (
    AkshareMarketDataProvider,
    AssetType,
    EmptyMarketDataError,
    FundNav,
    HithinkMarketDataProvider,
    Instrument,
    MarketDataFetchError,
    PriceBasis,
    RealtimeQuote,
    UnsupportedAssetTypeError,
)
from fund_alert_bot.market_data.normalize import NORMALIZED_COLUMNS
from fund_alert_bot.pending_status import format_pending_work
from fund_alert_bot.rules.drawdown_plan import (
    DrawdownPlanConfig,
    DrawdownTier,
    evaluate_drawdown_plan,
    evaluate_drawdown_plan_realtime,
)

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _ms(day_str: str) -> int:
    dt = datetime.fromisoformat(day_str).replace(tzinfo=_CN_TZ)
    return int(dt.timestamp() * 1000)


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data: object | None = None,
        content: bytes = b"",
        error: Exception | None = None,
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._json_error = json_error
        self.content = content
        self.text = content.decode("gb18030") if content else ""
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    def json(self) -> object:
        if self._json_error is not None:
            raise self._json_error
        return self._json_data

    def iter_content(self, chunk_size: int = 65536):
        yield self.content

    def close(self) -> None:
        return None


class FakeAuxAkshare:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def fund_etf_hist_sina(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(("fund_etf_hist_sina", kwargs))
        return pd.DataFrame(
            {
                "date": ["2026-12-17", "2026-12-18"],
                "open": [4.0, 4.05],
                "high": [4.1, 4.12],
                "low": [3.98, 4.02],
                "close": [4.06, 4.08],
                "volume": [1000, 1200],
                "amount": [4060, 4896],
            }
        )

    def fund_individual_basic_info_xq(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(("fund_individual_basic_info_xq", kwargs))
        return pd.DataFrame(
            {"item": ["基金代码", "基金类型"], "value": ["011612", "指数型-股票"]}
        )


def _envelope(data: object, *, code: int = 0, message: str = "success") -> FakeResponse:
    return FakeResponse(
        status_code=200,
        json_data={
            "code": code,
            "message": message,
            "request_id": "req-test-1",
            "data": data,
        },
    )


def _etf_history_response(
    thscode: str = "510300.SH", dates: tuple[str, ...] = ("2026-12-17", "2026-12-18")
) -> FakeResponse:
    return _envelope(
        {
            "timestamp": _ms(dates[-1]),
            "thscode": thscode,
            "interval": "1d",
            "adjust": None,
            "item": [
                {
                    "date_ms": _ms(d),
                    "open_price": 4.0 + i * 0.01,
                    "high_price": 4.1 + i * 0.01,
                    "low_price": 3.9 + i * 0.01,
                    "close_price": 4.05 + i * 0.01,
                    "volume": 1000 + i * 100,
                    "turnover": 4050 + i * 500,
                }
                for i, d in enumerate(dates)
            ],
        }
    )


def _sina_quote_response(
    symbol: str = "sh510300",
    price: str = "4.04",
    prev_close: str = "4.06",
    day: str = "2026-12-21",
    clock: str = "14:50:08",
) -> FakeResponse:
    fields = [
        "沪深300ETF",
        "4.05",
        prev_close,
        price,
        "4.08",
        "4.01",
        "4.03",
        "4.04",
        "500000",
        "2020000",
    ]
    fields.extend(["0"] * 20)
    fields.extend([day, clock, "00"])
    payload = f'var hq_str_{symbol}="{",".join(fields)}";\n'.encode("gb18030")
    return FakeResponse(content=payload)


def test_etf_qfq_history_normalization_clamping_and_cache() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def http_get(url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, kwargs))
        return _etf_history_response(
            "510300.SH", ("2026-12-17", "2026-12-18", "2026-12-19")
        )

    provider = HithinkMarketDataProvider(
        api_key="secret-test-key",
        retry_delay_seconds=0,
        today_factory=lambda: date(2026, 12, 20),
        http_get=http_get,
    )
    instrument = Instrument("510300", "CSI 300 ETF", AssetType.CN_ETF)

    # Start older than 5 years should be clamped so Hithink does not return 1003.
    history = provider.get_history(
        instrument, "2018-01-01", "2026-12-19", price_basis=PriceBasis.QFQ
    )
    assert list(history.columns) == NORMALIZED_COLUMNS
    assert history["source"].tolist() == ["hithink"] * 3
    assert history.attrs == {
        "symbol": "510300",
        "source": "hithink",
        "price_basis": "qfq",
        "frequency": "daily",
    }
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == "https://fuyao.aicubes.cn/api/fund/market/historical"
    assert kwargs["headers"] == {"X-api-key": "secret-test-key"}
    sent_start_date = datetime.fromtimestamp(
        kwargs["params"]["start"] / 1000.0, tz=_CN_TZ
    ).date()
    assert sent_start_date == date(2021, 12, 21)

    # Narrower request hits the wider-range cache without another HTTP call.
    narrowed = provider.get_history(
        instrument, "2026-12-17", "2026-12-18", price_basis=PriceBasis.QFQ
    )
    assert len(narrowed) == 2
    assert len(calls) == 1

    # Clearing caches forces a refetch.
    provider.clear_caches()
    provider.get_history(
        instrument, "2026-12-17", "2026-12-18", price_basis=PriceBasis.QFQ
    )
    assert len(calls) == 2


def test_etf_qfq_rejects_mismatched_code_and_skips_incomplete_today_cache() -> None:
    calls = 0

    def bad_symbol(url: str, **kwargs: Any) -> FakeResponse:
        del url, kwargs
        return _etf_history_response("588000.SH")

    bad_provider = HithinkMarketDataProvider(
        api_key="k", retry_delay_seconds=0, http_get=bad_symbol
    )
    with pytest.raises(MarketDataFetchError, match="unexpected symbol"):
        bad_provider.get_history(
            Instrument("510300", "ETF", AssetType.CN_ETF),
            "2026-12-17",
            "2026-12-18",
            price_basis=PriceBasis.QFQ,
        )

    def incomplete_today(url: str, **kwargs: Any) -> FakeResponse:
        nonlocal calls
        del url, kwargs
        calls += 1
        return _etf_history_response("510300.SH", ("2026-12-17", "2026-12-18"))

    provider = HithinkMarketDataProvider(
        api_key="k",
        retry_delay_seconds=0,
        today_factory=lambda: date(2026, 12, 21),
        http_get=incomplete_today,
    )
    etf = Instrument("510300", "ETF", AssetType.CN_ETF)
    provider.get_history(etf, "2026-12-17", "2026-12-21", price_basis=PriceBasis.QFQ)
    provider.get_history(etf, "2026-12-17", "2026-12-21", price_basis=PriceBasis.QFQ)
    assert calls == 2


def test_etf_unadjusted_history_delegates_to_sina_only() -> None:
    def fail_if_called(url: str, **kwargs: Any) -> FakeResponse:
        raise AssertionError(f"Unexpected HTTP call: {url}")

    aux_ak = FakeAuxAkshare()
    provider = HithinkMarketDataProvider(
        api_key="k",
        retry_delay_seconds=0,
        http_get=fail_if_called,
        ak_module=aux_ak,
    )
    history = provider.get_history(
        Instrument("510300", "ETF", AssetType.CN_ETF),
        "2026-12-17",
        "2026-12-18",
        price_basis=PriceBasis.UNADJUSTED,
    )
    assert history.attrs["source"] == "sina_history"
    assert history["close"].tolist() == [4.06, 4.08]
    assert aux_ak.calls == [("fund_etf_hist_sina", {"symbol": "sh510300"})]
    assert (
        provider.expected_history_source(AssetType.CN_ETF, PriceBasis.UNADJUSTED)
        == "sina_history"
    )
    assert (
        provider.expected_history_source(AssetType.CN_ETF, PriceBasis.QFQ) == "hithink"
    )


def test_feeder_fund_nav_ranges_cache_and_validation() -> None:
    calls: list[dict[str, Any]] = []

    def http_get(url: str, **kwargs: Any) -> FakeResponse:
        assert url.endswith("/api/fund/performance/nav")
        calls.append(kwargs["params"])
        return _envelope(
            {
                "timestamp": _ms("2026-12-21"),
                "item": [
                    {"nav_date": _ms("2026-12-18"), "unit_nav": 1.5443},
                    {"nav_date": _ms("2026-12-21"), "unit_nav": 1.5433},
                    {"nav_date": _ms("2026-12-22"), "unit_nav": 9.9999},  # future
                ],
            }
        )

    provider = HithinkMarketDataProvider(
        api_key="k",
        retry_delay_seconds=0,
        today_factory=lambda: date(2026, 12, 21),
        http_get=http_get,
    )
    fund = Instrument("000051", "Feeder", AssetType.CN_OPEN_FUND)

    latest = provider.get_fund_nav(fund)
    assert latest == FundNav("000051", date(2026, 12, 21), 1.5433, "hithink")
    assert calls[-1] == {"thscode": "000051.OF", "range": "month", "nav_type": "unit"}

    # Positive cache hit for the same (symbol, range).
    assert provider.get_fund_nav(fund, nav_date="2026-12-18").value == 1.5443
    assert len(calls) == 1

    # Older date selects wider range.
    with pytest.raises(EmptyMarketDataError):
        provider.get_fund_nav(fund, nav_date="2026-07-15")
    assert calls[-1]["range"] == "hyear"

    # Older than 5 years raises EmptyMarketDataError without HTTP call.
    prev_calls = len(calls)
    with pytest.raises(EmptyMarketDataError, match="5-year"):
        provider.get_fund_nav(fund, nav_date="2020-01-01")
    assert len(calls) == prev_calls

    # Missing exact date fails closed.
    with pytest.raises(EmptyMarketDataError):
        provider.get_fund_nav(fund, nav_date="2026-12-19")


def test_stock_and_index_history_and_qfq_rejection() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def http_get(url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, kwargs["params"]))
        if url.endswith("/api/a-share/prices/historical"):
            return _etf_history_response("600519.SH")
        if url.endswith("/api/a-share-index/prices/historical"):
            if kwargs["params"]["thscode"] == "000510.SH":
                return _envelope(None, code=3001, message="Target not found")
            return _etf_history_response("000300.SH")
        raise AssertionError(url)

    provider = HithinkMarketDataProvider(
        api_key="k",
        retry_delay_seconds=0,
        today_factory=lambda: date(2026, 12, 20),
        http_get=http_get,
    )
    stock = Instrument("600519", "Moutai", AssetType.CN_STOCK)
    index = Instrument("000300", "CSI 300", AssetType.CN_INDEX)

    with pytest.raises(UnsupportedAssetTypeError):
        provider.get_history(
            stock, "2026-12-17", "2026-12-18", price_basis=PriceBasis.QFQ
        )
    with pytest.raises(UnsupportedAssetTypeError):
        provider.get_history(
            index, "2026-12-17", "2026-12-18", price_basis=PriceBasis.QFQ
        )

    stock_hist = provider.get_history(stock, "2026-12-17", "2026-12-18")
    assert stock_hist.attrs["source"] == "hithink"
    assert calls[0][1]["thscode"] == "600519.SH"
    assert calls[0][1]["adjust"] == "none"

    idx_hist = provider.get_history(index, "2026-12-17", "2026-12-18")
    assert idx_hist.attrs["source"] == "hithink"
    assert calls[1][1]["thscode"] == "000300.SH"

    # Unsupported non-exchange CSI index fails closed without retry.
    with pytest.raises(MarketDataFetchError, match="code=3001"):
        provider.get_history(
            Instrument("000510", "CSI A500", AssetType.CN_INDEX),
            "2026-12-17",
            "2026-12-18",
        )
    assert len(calls) == 3


def _tencent_quote_response(
    var_symbol: str = "sh510300",
    *,
    bare_symbol: str = "510300",
    price: str = "4.04",
    prev_close: str = "4.06",
    lots: str = "5000",
    timestamp: str = "20261222145008",
    summary: str = "4.04/5000/2020000",
    amount_wan: str = "202",
) -> FakeResponse:
    fields = [""] * 40
    fields[0] = "1" if var_symbol.startswith("sh") else "51"
    fields[1] = "沪深300ETF"
    fields[2] = bare_symbol
    fields[3] = price
    fields[4] = prev_close
    fields[5] = "4.05"
    fields[6] = lots
    fields[30] = timestamp
    fields[35] = summary
    fields[37] = amount_wan
    payload = f'v_{var_symbol}="{"~".join(fields)}";\n'.encode("gb18030")
    return FakeResponse(content=payload)


def test_realtime_quote_uses_tencent_with_per_symbol_cooldown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []

    def http_get(url: str, **kwargs: Any) -> FakeResponse:
        del kwargs
        calls.append(url)
        assert "fuyao.aicubes.cn" not in url
        assert "sinajs.cn" not in url
        if "sh588000" in url:
            raise requests.RequestException("boom-timeout")
        if "sz159915" in url:
            return _tencent_quote_response(
                "sz159915",
                bare_symbol="159915",
                price="2.300",
                prev_close="2.381",
                lots="1000",
                summary="invalid",
                amount_wan="230",
            )
        return _tencent_quote_response("sh510300")

    provider = HithinkMarketDataProvider(
        api_key="k",
        retry_delay_seconds=0,
        sina_failure_ttl_seconds=60,
        http_get=http_get,
    )
    quote = provider.get_etf_realtime_quote(
        Instrument("510300", "ETF", AssetType.CN_ETF)
    )
    assert calls[0] == "https://qt.gtimg.cn/q=sh510300"
    assert quote.source == "tencent"
    assert quote.price == 4.04
    assert quote.previous_close == 4.06
    assert quote.volume == 500000.0
    assert quote.amount == 2020000.0
    assert quote.fetched_at == datetime(2026, 12, 22, 14, 50, 8, tzinfo=_CN_TZ)

    # Falls back to field 37 (万元) when field 35 does not contain 3 slash parts.
    fallback_quote = provider.get_etf_realtime_quote(
        Instrument("159915", "ETF", AssetType.CN_ETF)
    )
    assert fallback_quote.volume == 100000.0
    assert fallback_quote.amount == 2300000.0

    # get_latest tags Tencent realtime quotes cleanly.
    latest = provider.get_latest(Instrument("510300", "ETF", AssetType.CN_ETF))
    assert latest is not None
    assert latest["source"] == "tencent_realtime"

    # Reject mismatched bare symbols and incomplete payloads.
    from fund_alert_bot.market_data._common import parse_tencent_etf_quote

    with pytest.raises(ValueError, match="bare symbol"):
        parse_tencent_etf_quote(
            _tencent_quote_response("sh510300", bare_symbol="588000"),
            "510300",
        )
    with pytest.raises(ValueError, match="incomplete"):
        parse_tencent_etf_quote(
            FakeResponse(content=b'v_sh510300="1~ETF~510300~4.04";\n'),
            "510300",
        )
    with pytest.raises(ValueError, match="symbol does not match"):
        parse_tencent_etf_quote(_tencent_quote_response("sh588000"), "510300")

    # evaluate_drawdown_plan_realtime accepts source="tencent".
    config = DrawdownPlanConfig(
        investment_fund_symbol="000051",
        lookback_days=30,
        tiers=(DrawdownTier(drawdown=0.05, amount=1000, key="0.05"),),
        sma_window=250,
        sma_slope_window=20,
        rearm_margin=0.02,
    )
    history = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-12-18", "2026-12-21"]),
            "open": [4.30, 4.10],
            "high": [4.35, 4.12],
            "low": [4.25, 4.02],
            "close": [4.30, 4.06],
            "volume": [1000.0, 1000.0],
            "amount": [4300.0, 4060.0],
            "source": ["hithink", "hithink"],
        }
    )
    history.attrs.update(
        {
            "symbol": "510300",
            "source": "hithink",
            "price_basis": "qfq",
            "frequency": "daily",
        }
    )
    confirmed = evaluate_drawdown_plan(
        history, config, reference_symbol="510300", expected_date=date(2026, 12, 21)
    )
    realtime = evaluate_drawdown_plan_realtime(
        confirmed,
        config,
        quote,
        reference_symbol="510300",
        market_date=date(2026, 12, 22),
    )
    assert realtime.source == "tencent"

    # Failing symbol logs underlying error and cools down independently.
    with caplog.at_level(logging.WARNING):
        with pytest.raises(MarketDataFetchError, match="Tencent realtime"):
            provider.get_etf_realtime_quote(
                Instrument("588000", "ETF", AssetType.CN_ETF)
            )
    assert "boom-timeout" in caplog.text
    with pytest.raises(MarketDataFetchError, match="retry suppressed"):
        provider.get_etf_realtime_quote(Instrument("588000", "ETF", AssetType.CN_ETF))
    assert calls.count("https://qt.gtimg.cn/q=sh588000") == 1


def test_fund_type_and_index_valuation_delegate_to_existing_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aux_ak = FakeAuxAkshare()
    captured: list[str] = []
    monkeypatch.setattr(
        hithink_module,
        "fetch_csindex_valuations",
        lambda idx, *, today, http_get: (captured.append(idx), ())[1],
    )
    provider = HithinkMarketDataProvider(api_key="k", ak_module=aux_ak)
    assert provider.get_fund_type("011612") == "指数型-股票"
    assert aux_ak.calls == [("fund_individual_basic_info_xq", {"symbol": "011612"})]
    assert provider.get_index_valuations("000510") == ()
    assert captured == ["000510"]


def test_rate_limit_and_error_classification_never_leaks_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "super-secret-fuyao-key-xyz"
    current_day = date(2026, 12, 21)

    # rate_limited retries and succeeds on second attempt.
    rl_calls = 0

    def rate_limited_then_ok(url: str, **kwargs: Any) -> FakeResponse:
        nonlocal rl_calls
        del url, kwargs
        rl_calls += 1
        if rl_calls == 1:
            return FakeResponse(
                status_code=429,
                json_data={
                    "code": 4001,
                    "message": "rate_limited",
                    "request_id": "rl1",
                    "data": None,
                },
            )
        return _etf_history_response()

    provider = HithinkMarketDataProvider(
        api_key=secret,
        retries=3,
        retry_delay_seconds=0,
        today_factory=lambda: current_day,
        http_get=rate_limited_then_ok,
    )
    assert (
        len(
            provider.get_history(
                Instrument("510300", "E", AssetType.CN_ETF),
                "2026-12-17",
                "2026-12-18",
                price_basis=PriceBasis.QFQ,
            )
        )
        == 2
    )
    assert rl_calls == 2

    # daily_limited stops immediately and suppresses calls until next CN date.
    dl_calls = 0

    def daily_limited(url: str, **kwargs: Any) -> FakeResponse:
        nonlocal dl_calls
        del url, kwargs
        dl_calls += 1
        if dl_calls == 1:
            return FakeResponse(
                status_code=429,
                json_data={
                    "code": 4001,
                    "message": "daily_limited",
                    "request_id": "dl1",
                    "data": None,
                },
            )
        return _etf_history_response()

    dl_provider = HithinkMarketDataProvider(
        api_key=secret,
        retries=3,
        retry_delay_seconds=0,
        today_factory=lambda: current_day,
        http_get=daily_limited,
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(MarketDataFetchError, match="daily_limited"):
            dl_provider.get_history(
                Instrument("510300", "E", AssetType.CN_ETF),
                "2026-12-17",
                "2026-12-18",
                price_basis=PriceBasis.QFQ,
            )
        with pytest.raises(MarketDataFetchError, match="suppressed"):
            dl_provider.get_history(
                Instrument("510300", "E", AssetType.CN_ETF),
                "2026-12-17",
                "2026-12-18",
                price_basis=PriceBasis.QFQ,
            )
    assert dl_calls == 1
    assert secret not in caplog.text

    current_day = date(2026, 12, 22)
    assert (
        len(
            dl_provider.get_history(
                Instrument("510300", "E", AssetType.CN_ETF),
                "2026-12-17",
                "2026-12-18",
                price_basis=PriceBasis.QFQ,
            )
        )
        == 2
    )
    assert dl_calls == 2

    # 3002 -> EmptyMarketDataError without retry.
    code3002_calls = 0

    def not_ready(url: str, **kwargs: Any) -> FakeResponse:
        nonlocal code3002_calls
        del url, kwargs
        code3002_calls += 1
        return _envelope(None, code=3002, message="Data not ready")

    p3002 = HithinkMarketDataProvider(
        api_key=secret, retries=3, retry_delay_seconds=0, http_get=not_ready
    )
    with pytest.raises(EmptyMarketDataError):
        p3002.get_history(
            Instrument("510300", "E", AssetType.CN_ETF),
            "2026-12-17",
            "2026-12-18",
            price_basis=PriceBasis.QFQ,
        )
    assert code3002_calls == 1

    # Non-retryable 1xxx/2xxx/3001/3004 do not retry.
    for code in (1001, 1002, 1003, 1004, 2001, 2003, 2004, 3001, 3004):
        count = 0

        def bad_code(url: str, _c: int = code, **kwargs: Any) -> FakeResponse:
            nonlocal count
            del url, kwargs
            count += 1
            return _envelope(None, code=_c, message="err")

        p = HithinkMarketDataProvider(
            api_key=secret, retries=3, retry_delay_seconds=0, http_get=bad_code
        )
        with pytest.raises(MarketDataFetchError) as exc_info:
            p.get_history(
                Instrument("510300", "E", AssetType.CN_ETF),
                "2026-12-17",
                "2026-12-18",
                price_basis=PriceBasis.QFQ,
            )
        assert count == 1
        assert secret not in str(exc_info.value)

    # 5xxx retries up to budget.
    c500 = 0

    def err500(url: str, **kwargs: Any) -> FakeResponse:
        nonlocal c500
        del url, kwargs
        c500 += 1
        return FakeResponse(
            status_code=503,
            json_data={
                "code": 5003,
                "message": "upstream",
                "request_id": "u1",
                "data": None,
            },
        )

    p500 = HithinkMarketDataProvider(
        api_key=secret, retries=2, retry_delay_seconds=0, http_get=err500
    )
    with pytest.raises(MarketDataFetchError):
        p500.get_history(
            Instrument("510300", "E", AssetType.CN_ETF),
            "2026-12-17",
            "2026-12-18",
            price_basis=PriceBasis.QFQ,
        )
    assert c500 == 2


def test_load_settings_validates_hithink_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MARKET_DATA_PROVIDER", raising=False)
    monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
    monkeypatch.delenv("HITHINK_BASE_URL", raising=False)
    default = load_settings(load_env_file=False)
    assert default.market_data_provider == "akshare"
    assert default.hithink_base_url == "https://fuyao.aicubes.cn"

    monkeypatch.setenv("MARKET_DATA_PROVIDER", "unknown")
    with pytest.raises(ValueError, match="MARKET_DATA_PROVIDER"):
        load_settings(load_env_file=False)

    monkeypatch.setenv("MARKET_DATA_PROVIDER", "hithink")
    with pytest.raises(ValueError, match="HITHINK_FINANCE_API_KEY"):
        load_settings(load_env_file=False)

    monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "test-key")
    monkeypatch.setenv("HITHINK_TIMEOUT_SECONDS", "20")
    monkeypatch.setenv("HITHINK_RETRIES", "2")
    monkeypatch.setenv("HITHINK_RETRY_DELAY_SECONDS", "0.25")
    loaded = load_settings(load_env_file=False)
    assert loaded.market_data_provider == "hithink"
    assert loaded.hithink_api_key == "test-key"
    assert loaded.hithink_timeout_seconds == 20
    assert loaded.hithink_retries == 2
    assert loaded.hithink_retry_delay_seconds == 0.25


def test_main_uses_hithink_provider_and_skips_paid_proxy(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
) -> None:
    settings = Settings(
        sqlite_path=tmp_path / "bot.sqlite3",
        timezone="Asia/Shanghai",
        after_close_check_time="17:10",
        before_close_check_time="14:50",
        dca_reminder_time="09:30",
        fund_nav_process_time="08:30",
        bot_language="en",
        telegram_bot_token="token",
        telegram_allowed_user_ids=frozenset({123}),
        akshare_retries=3,
        akshare_retry_delay_seconds=0,
        akshare_request_timeout_seconds=30,
        akshare_latest_lookback_days=30,
        akshare_history_cache_ttl_seconds=60,
        akshare_proxy_enabled=True,
        akshare_proxy_auth_token="paid-token",
        akshare_proxy_retry=1,
        notifications=NotificationSettings(),
        market_data_provider="hithink",
        hithink_api_key="hithink-key",
    )
    created: dict[str, Any] = {}

    class DummyApp:
        def __init__(self, **kwargs: Any) -> None:
            created["provider"] = kwargs["market_data_provider"]

        def run_polling(self) -> None:
            return None

    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(
        main,
        "install_akshare_proxy",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("proxy must be skipped")),
    )
    monkeypatch.setattr(main, "install_default_requests_timeout", lambda timeout: None)
    monkeypatch.setattr(main, "CNMarketCalendar", object)
    monkeypatch.setattr(
        main, "create_scheduler", lambda **kwargs: SimpleNamespace(running=False)
    )
    monkeypatch.setattr(main, "create_application", lambda **kwargs: DummyApp(**kwargs))

    main.run()
    output = capsys.readouterr().out
    assert isinstance(created["provider"], HithinkMarketDataProvider)
    assert "Hithink retries 3, Hithink timeout 15s" in output
    assert "paid Eastmoney proxy" not in output
    assert "Eastmoney retry budget" not in output
    assert "hithink-key" not in output


def test_drawdown_plan_cache_isolation_and_trusted_nav_sources(tmp_path) -> None:
    sqlite_path = tmp_path / "integration.sqlite3"
    instrument = Instrument("510300", "CSI 300 ETF", AssetType.CN_ETF)

    def make_history(source: str, price_offset: float = 0.0) -> pd.DataFrame:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-12-16", "2026-12-17", "2026-12-18"]),
                "open": [4.1 + price_offset, 4.0 + price_offset, 3.8 + price_offset],
                "high": [4.2 + price_offset, 4.05 + price_offset, 3.9 + price_offset],
                "low": [4.0 + price_offset, 3.9 + price_offset, 3.7 + price_offset],
                "close": [4.2 + price_offset, 4.0 + price_offset, 3.78 + price_offset],
                "volume": [1000.0, 1000.0, 1000.0],
                "amount": [4200.0, 4000.0, 3780.0],
                "source": [source] * 3,
            }
        )
        frame.attrs.update(
            {
                "symbol": "510300",
                "source": source,
                "price_basis": "qfq",
                "frequency": "daily",
            }
        )
        return frame

    class StubProvider:
        def __init__(
            self, source: str, history: pd.DataFrame | None = None, fail: bool = False
        ) -> None:
            self.source = source
            self.history = history
            self.fail = fail

        def expected_history_source(
            self, asset_type: AssetType, price_basis: PriceBasis
        ) -> str | None:
            if asset_type is AssetType.CN_ETF and price_basis is PriceBasis.QFQ:
                return self.source
            return None

        def get_history(self, *args: Any, **kwargs: Any) -> pd.DataFrame:
            if self.fail:
                raise MarketDataFetchError("temporary failure")
            assert self.history is not None
            return self.history

        def get_fund_nav(self, instrument: Instrument, nav_date: Any = None) -> FundNav:
            return FundNav(instrument.symbol, date(2026, 12, 18), 1.5, "hithink")

    with open_connection(sqlite_path) as connection:
        initialize_database(connection)
        # Seed old Eastmoney rows (including an earlier date outside the new fetch).
        upsert_market_history(
            connection,
            symbol="510300",
            asset_type="cn_etf",
            price_basis="qfq",
            rows=[
                {
                    "date": "2026-12-10",
                    "open": 4.2,
                    "high": 4.2,
                    "low": 4.2,
                    "close": 4.2,
                    "volume": 100,
                    "amount": 420,
                    "source": "akshare_eastmoney",
                },
                {
                    "date": "2026-12-16",
                    "open": 4.1,
                    "high": 4.2,
                    "low": 4.0,
                    "close": 4.2,
                    "volume": 1000,
                    "amount": 4200,
                    "source": "akshare_eastmoney",
                },
            ],
        )

        # Failed switch fetch must preserve prior cached rows.
        with pytest.raises(MarketDataFetchError):
            _history_with_persistent_cache(
                connection,
                StubProvider("hithink", fail=True),
                instrument,
                start_date=date(2026, 12, 16),
                end_date=date(2026, 12, 18),
                price_basis=PriceBasis.QFQ,
                require_end_date=True,
            )
        rows_after_fail = load_market_history(
            connection,
            symbol="510300",
            asset_type="cn_etf",
            price_basis="qfq",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        assert {row["source"] for row in rows_after_fail} == {"akshare_eastmoney"}
        assert len(rows_after_fail) == 2

        # Successful switch replaces mismatched source rows atomically.
        switched = _history_with_persistent_cache(
            connection,
            StubProvider("hithink", history=make_history("hithink")),
            instrument,
            start_date=date(2026, 12, 16),
            end_date=date(2026, 12, 18),
            price_basis=PriceBasis.QFQ,
            require_end_date=True,
        )
        assert switched.attrs["source"] == "hithink"
        rows_after_switch = load_market_history(
            connection,
            symbol="510300",
            asset_type="cn_etf",
            price_basis="qfq",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        assert {row["source"] for row in rows_after_switch} == {"hithink"}
        assert [row["date"] for row in rows_after_switch] == [
            "2026-12-16",
            "2026-12-17",
            "2026-12-18",
        ]

        # Confirmed drawdown_plan evaluation and Sina realtime pre-alert accept hithink.
        config = DrawdownPlanConfig(
            investment_fund_symbol="000051",
            lookback_days=30,
            tiers=(DrawdownTier(drawdown=0.10, amount=1000, key="0.1"),),
            sma_window=250,
            sma_slope_window=20,
            rearm_margin=0.02,
        )
        confirmed = evaluate_drawdown_plan(
            switched,
            config,
            reference_symbol="510300",
            expected_date=date(2026, 12, 18),
        )
        assert confirmed.source == "hithink"
        assert len(confirmed.newly_crossed_tiers) == 1
        quote = RealtimeQuote(
            symbol="510300",
            price=3.70,
            previous_close=3.78,
            volume=10000,
            amount=37000,
            source="sina_fallback",
            fetched_at=datetime(2026, 12, 21, 14, 50, tzinfo=_CN_TZ),
        )
        realtime = evaluate_drawdown_plan_realtime(
            confirmed,
            config,
            quote,
            reference_symbol="510300",
            market_date=date(2026, 12, 21),
        )
        assert realtime.source == "sina_fallback"

        # Trusted NAV purchase, pending_status, and position_profit accept
        # hithink and reject untrusted sources.
        upsert_position_snapshot(
            connection, fund_symbol="000051", units=100, average_unit_cost=1.0
        )
        with write_transaction(connection):
            _apply_nav_purchase_to_position(
                connection,
                fund_symbol="000051",
                effective_date="2026-12-18",
                gross_amount=150,
                fee_mode="rate",
                fee_value=0,
                nav=FundNav("000051", date(2026, 12, 18), 1.5, "hithink"),
                mismatch_message="bad nav",
            )
        with pytest.raises(ValueError, match="bad nav"):
            with write_transaction(connection):
                _apply_nav_purchase_to_position(
                    connection,
                    fund_symbol="000051",
                    effective_date="2026-12-18",
                    gross_amount=150,
                    fee_mode="rate",
                    fee_value=0,
                    nav=FundNav("000051", date(2026, 12, 18), 1.5, "untrusted"),
                    mismatch_message="bad nav",
                )

        dca_id = add_enhanced_dca_rule(
            connection,
            fund_symbol="000051",
            name="Feeder",
            weekday="FRI",
            amount=100,
            fee_mode="rate",
            fee_value=0,
            holiday_policy="next",
            created_at="2026-12-01T00:00:00+00:00",
        )
        create_scheduled_dca_occurrence(
            connection,
            rule_id=dca_id,
            fund_symbol="000051",
            due_date="2026-12-18",
            effective_date="2026-12-18",
            gross_amount=100,
            holiday_policy="next",
            skipped=False,
        )
        upsert_fund_nav(
            connection,
            fund_symbol="000051",
            nav_date=date(2026, 12, 18),
            unit_nav=1.5,
            source="hithink",
        )
        pending_lines = "\n".join(
            format_pending_work(connection, zone=_CN_TZ, today=date(2026, 12, 21))
        )
        assert "Exact-date NAV unavailable locally" not in pending_lines

        class StubCalendar:
            def confirmed_status(self, check_date: date) -> bool:
                return check_date.weekday() < 5

        add_position_profit_rule(
            connection, fund_symbol="000051", name="Feeder", thresholds=(0.2,)
        )
        result = evaluate_position_profit_rules(
            connection,
            StubProvider("hithink"),
            StubCalendar(),
            processing_date=date(2026, 12, 21),
        )
        assert result.no_data_skips == []
        assert len(result.notifications) == 1


def test_source_switch_partial_history_preserves_existing_cache(tmp_path) -> None:
    sqlite_path = tmp_path / "partial_switch.sqlite3"
    instrument = Instrument("510300", "CSI 300 ETF", AssetType.CN_ETF)

    def make_history(source: str, dates: list[str]) -> pd.DataFrame:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(dates),
                "open": [4.0] * len(dates),
                "high": [4.1] * len(dates),
                "low": [3.9] * len(dates),
                "close": [4.05] * len(dates),
                "volume": [1000.0] * len(dates),
                "amount": [4050.0] * len(dates),
                "source": [source] * len(dates),
            }
        )
        frame.attrs.update(
            {
                "symbol": "510300",
                "source": source,
                "price_basis": "qfq",
                "frequency": "daily",
            }
        )
        return frame

    class PartialHithinkProvider:
        def __init__(self, history: pd.DataFrame) -> None:
            self._history = history

        def expected_history_source(
            self, asset_type: AssetType, price_basis: PriceBasis
        ) -> str | None:
            if asset_type is AssetType.CN_ETF and price_basis is PriceBasis.QFQ:
                return "hithink"
            return None

        def get_history(self, *args: Any, **kwargs: Any) -> pd.DataFrame:
            return self._history

    def load_all(connection: Any) -> list[Any]:
        return load_market_history(
            connection,
            symbol="510300",
            asset_type="cn_etf",
            price_basis="qfq",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )

    with open_connection(sqlite_path) as connection:
        initialize_database(connection)
        upsert_market_history(
            connection,
            symbol="510300",
            asset_type="cn_etf",
            price_basis="qfq",
            rows=[
                {
                    "date": day,
                    "open": 4.0,
                    "high": 4.1,
                    "low": 3.9,
                    "close": 4.05,
                    "volume": 1000.0,
                    "amount": 4050.0,
                    "source": "akshare_eastmoney",
                }
                for day in ("2026-12-16", "2026-12-17", "2026-12-18")
            ],
        )

        # Case 1a: partial tail with explicit required_end_date.
        with pytest.raises(EmptyMarketDataError):
            _history_with_persistent_cache(
                connection,
                PartialHithinkProvider(make_history("hithink", ["2026-12-16"])),
                instrument,
                start_date=date(2026, 12, 16),
                end_date=date(2026, 12, 18),
                price_basis=PriceBasis.QFQ,
                require_end_date=True,
                required_end_date=date(2026, 12, 18),
            )
        rows = load_all(connection)
        assert [row["date"] for row in rows] == [
            "2026-12-16",
            "2026-12-17",
            "2026-12-18",
        ]
        assert {row["source"] for row in rows} == {"akshare_eastmoney"}

        # Case 1b: partial tail with require_end_date=True and required_end_date=None.
        with pytest.raises(EmptyMarketDataError):
            _history_with_persistent_cache(
                connection,
                PartialHithinkProvider(make_history("hithink", ["2026-12-16"])),
                instrument,
                start_date=date(2026, 12, 16),
                end_date=date(2026, 12, 18),
                price_basis=PriceBasis.QFQ,
                require_end_date=True,
            )
        rows = load_all(connection)
        assert [row["date"] for row in rows] == [
            "2026-12-16",
            "2026-12-17",
            "2026-12-18",
        ]
        assert {row["source"] for row in rows} == {"akshare_eastmoney"}

        # Case 1c: partial head missing start_date.
        with pytest.raises(EmptyMarketDataError):
            _history_with_persistent_cache(
                connection,
                PartialHithinkProvider(make_history("hithink", ["2026-12-18"])),
                instrument,
                start_date=date(2026, 12, 16),
                end_date=date(2026, 12, 18),
                price_basis=PriceBasis.QFQ,
                require_end_date=True,
            )
        rows = load_all(connection)
        assert [row["date"] for row in rows] == [
            "2026-12-16",
            "2026-12-17",
            "2026-12-18",
        ]
        assert {row["source"] for row in rows} == {"akshare_eastmoney"}


def test_switch_back_to_akshare_replaces_unadjusted_etf_stock_index_caches(
    tmp_path,
) -> None:
    sqlite_path = tmp_path / "switch_back.sqlite3"
    dates = ["2026-12-01", "2026-12-10", "2026-12-18"]

    class FakeAkHistory:
        def _cn_frame(self) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "日期": dates,
                    "开盘": [4.0, 4.1, 4.2],
                    "最高": [4.1, 4.2, 4.3],
                    "最低": [3.9, 4.0, 4.1],
                    "收盘": [4.05, 4.15, 4.25],
                    "成交量": [1000, 1100, 1200],
                    "成交额": [4050, 4565, 5100],
                }
            )

        def _en_frame(self) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "date": dates,
                    "open": [3900.0, 3950.0, 4000.0],
                    "high": [3920.0, 3970.0, 4020.0],
                    "low": [3880.0, 3930.0, 3980.0],
                    "close": [3910.0, 3960.0, 4010.0],
                    "volume": [10000, 11000, 12000],
                    "amount": [39100000, 43560000, 48120000],
                }
            )

        def fund_etf_hist_em(self, **kwargs: Any) -> pd.DataFrame:
            return self._cn_frame()

        def stock_zh_a_hist_em(self, **kwargs: Any) -> pd.DataFrame:
            return self._cn_frame()

        def index_zh_daily_em(self, **kwargs: Any) -> pd.DataFrame:
            return self._en_frame()

    provider = AkshareMarketDataProvider(
        ak_module=FakeAkHistory(),
        retry_delay_seconds=0,
        today_factory=lambda: date(2026, 12, 21),
    )
    assert (
        provider.expected_history_source(AssetType.CN_ETF, PriceBasis.UNADJUSTED)
        == "akshare"
    )
    assert (
        provider.expected_history_source(AssetType.CN_STOCK, PriceBasis.UNADJUSTED)
        == "akshare"
    )
    assert (
        provider.expected_history_source(AssetType.CN_INDEX, PriceBasis.UNADJUSTED)
        == "akshare"
    )
    assert (
        provider.expected_history_source(AssetType.CN_ETF, PriceBasis.QFQ)
        == "akshare_eastmoney"
    )
    assert (
        provider.expected_history_source(AssetType.CN_OPEN_FUND, PriceBasis.UNADJUSTED)
        == "akshare_eastmoney"
    )

    series = (
        (Instrument("510300", "ETF", AssetType.CN_ETF), "sina_history"),
        (Instrument("600519", "Stock", AssetType.CN_STOCK), "hithink"),
        (Instrument("000300", "Index", AssetType.CN_INDEX), "hithink"),
    )

    with open_connection(sqlite_path) as connection:
        initialize_database(connection)
        for instrument, old_source in series:
            upsert_market_history(
                connection,
                symbol=instrument.symbol,
                asset_type=instrument.asset_type.value,
                price_basis="unadjusted",
                rows=[
                    {
                        "date": day,
                        "open": 1.0,
                        "high": 1.1,
                        "low": 0.9,
                        "close": 1.0,
                        "volume": 100.0,
                        "amount": 100.0,
                        "source": old_source,
                    }
                    for day in dates
                ],
            )
            result = _history_with_persistent_cache(
                connection,
                provider,
                instrument,
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 18),
                price_basis=PriceBasis.UNADJUSTED,
                require_end_date=True,
            )
            assert result.attrs["source"] == "akshare"
            stored = load_market_history(
                connection,
                symbol=instrument.symbol,
                asset_type=instrument.asset_type.value,
                price_basis="unadjusted",
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 31),
            )
            assert {row["source"] for row in stored} == {"akshare"}
            assert [row["date"] for row in stored] == dates

    assert provider.request_counts()["eastmoney:history"] == 3


def test_hithink_cache_max_entries_monkeypatch_bounds_shared_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hithink_module, "_CACHE_MAX_ENTRIES", 1)

    def http_get(url: str, **kwargs: Any) -> FakeResponse:
        del url
        return _etf_history_response(kwargs["params"]["thscode"])

    provider = HithinkMarketDataProvider(
        api_key="k",
        retry_delay_seconds=0,
        today_factory=lambda: date(2026, 12, 20),
        http_get=http_get,
    )
    provider.get_history(
        Instrument("510300", "CSI 300 ETF", AssetType.CN_ETF),
        "2026-12-17",
        "2026-12-18",
        price_basis=PriceBasis.QFQ,
    )
    provider.get_history(
        Instrument("588000", "STAR 50 ETF", AssetType.CN_ETF),
        "2026-12-17",
        "2026-12-18",
        price_basis=PriceBasis.QFQ,
    )
    assert len(provider._history_cache) == 1
