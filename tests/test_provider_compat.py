"""Offline provider compatibility smoke tests for AKShare APIs."""

from __future__ import annotations

import ast
import inspect
import subprocess
import sys
from pathlib import Path

import akshare as ak
import akshare_proxy_patch

ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_KWARGS: dict[str, tuple[str, ...]] = {
    "calendar_trade_date_hist_sina": (),
    "index_zh_daily_em": ("symbol",),
    "stock_zh_a_hist_em": (
        "symbol",
        "period",
        "start_date",
        "end_date",
        "adjust",
    ),
    "fund_individual_basic_info_xq": ("symbol",),
    "fund_open_fund_info_em": ("symbol", "indicator"),
    "fund_etf_hist_em": (
        "symbol",
        "period",
        "start_date",
        "end_date",
        "adjust",
    ),
    "fund_etf_hist_sina": ("symbol",),
}


def _collect_referenced_akshare_apis() -> set[str]:
    names: set[str] = set()
    market_data_dir = ROOT / "src" / "fund_alert_bot" / "market_data"
    for path in sorted(market_data_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            target = node.value
            if isinstance(target, ast.Name) and target.id == "ak_module":
                names.add(node.attr)
            elif (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                and target.attr == "_akshare"
            ):
                names.add(node.attr)
    return names


def test_all_referenced_akshare_apis_exist_and_are_callable() -> None:
    referenced = _collect_referenced_akshare_apis()
    assert referenced == set(_EXPECTED_KWARGS)
    missing = [
        name for name in sorted(referenced) if not callable(getattr(ak, name, None))
    ]
    assert missing == [], f"Missing or non-callable AKShare APIs: {missing}"


def test_akshare_called_signatures_accept_expected_kwargs() -> None:
    for func_name, kwargs in _EXPECTED_KWARGS.items():
        func = getattr(ak, func_name)
        sig = inspect.signature(func)
        bound = sig.bind_partial(**{key: "dummy" for key in kwargs})
        assert set(bound.arguments) == set(kwargs)
        unfulfilled = [
            param.name
            for param in sig.parameters.values()
            if param.name not in kwargs
            and param.default is inspect.Parameter.empty
            and param.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        ]
        assert unfulfilled == [], f"{func_name} requires unpassed args: {unfulfilled}"


def test_akshare_proxy_patch_imports_and_matches_proxy_helper() -> None:
    sig = inspect.signature(akshare_proxy_patch.install_patch)
    sig.bind_partial(
        "101.201.173.125",
        auth_token="dummy",
        retry=1,
        timeout=5,
        hook_domains=["push2.eastmoney.com"],
        fast=False,
    )

    script = (
        "import akshare_proxy_patch\n"
        "akshare_proxy_patch.install_patch("
        "'101.201.173.125', auth_token='dummy', retry=1, timeout=5, "
        "hook_domains=['push2.eastmoney.com'], fast=False)\n"
        "import akshare as ak\n"
        "assert callable(ak.stock_zh_a_hist_em)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
