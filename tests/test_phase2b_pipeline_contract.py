from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
from alpaca.trading.enums import AssetClass, AssetStatus

from money_mintter.config import Settings
from money_mintter.core.eligibility import StructuralEligibilityEngine
from money_mintter.core.suitability import DailySuitabilityEngine, SuitabilityResult


class FakeAsset:
    def __init__(self, symbol: str, status: AssetStatus = AssetStatus.ACTIVE, tradable: bool = True):
        self.symbol = symbol
        self.status = status
        self.tradable = tradable
        self.asset_class = AssetClass.US_EQUITY
        self.name = f"{symbol} Common Stock"
        self.exchange = "NASDAQ"
        self.shortable = True
        self.fractionable = True
        self.marginable = True


class MockTradingClient:
    def __init__(self, assets: list[Any] | None = None, should_raise: bool = False, return_none: bool = False):
        self.assets = assets or []
        self.should_raise = should_raise
        self.return_none = return_none

    def get_all_assets(self, request=None):
        if self.should_raise:
            raise RuntimeError("API failure")
        if self.return_none:
            return None
        return self.assets


@pytest.fixture(autouse=True)
def _setup_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MM_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("MONEY_MINTTER_TEMP_DIR", str(tmp_path))
    monkeypatch.setenv("MIN_UNIVERSE_HEALTH", "1")
    monkeypatch.setenv("MAX_UNIVERSE_CACHE_AGE_HOURS", "24")
    monkeypatch.setenv("MAX_DAILY_POOL_SIZE", "50")
    monkeypatch.setenv("ALPACA_HISTORICAL_FEED", "sip")
    monkeypatch.setenv("ALPACA_REALTIME_FEED", "sip")
    monkeypatch.setenv("ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK", "false")
    monkeypatch.delenv("ALPACA_DATA_FEED", raising=False)


def _metadata(symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "name": f"{symbol} Common Stock",
        "exchange": "NASDAQ",
        "shortable": True,
        "fractionable": True,
        "marginable": True,
        "asset_class": "us_equity",
        "status": "active",
        "tradable": True,
    }


def test_layer2_cache_rejects_pool_symbols_outside_current_layer1_universe(tmp_path):
    eligible = ["SYM_A", "SYM_B"]
    now = datetime.now(timezone.utc)
    settings = Settings()
    stock_client = MagicMock()
    stock_client.get_stock_bars.return_value = MagicMock(data={}, next_page_token=None)
    engine = DailySuitabilityEngine(
        settings=settings,
        stock_client=stock_client,
        cache_dir=str(tmp_path),
        historical_feed="sip",
    )
    engine.save_persisted_pool(
        SuitabilityResult(
            pool=["SYM_A", "RAW_L1_BYPASS"],
            quarantined=[],
            metrics={},
            exclusion_counts={},
            requested_feed="SIP",
            actual_feed="SIP",
            data_source="SIP",
            generated_at=now.isoformat(),
            stale=False,
            cached=True,
            config_signature=engine._compute_config_signature(),
            universe_signature=engine._compute_universe_signature(eligible),
        )
    )

    assert engine.load_stale_fallback_pool(eligible_symbols=eligible) is None
    with pytest.raises(RuntimeError, match="no valid compatible cached pool"):
        engine.evaluate_universe(eligible, now_utc=now)
    stock_client.get_stock_bars.assert_called_once()


def test_layer2_cache_rejects_future_generation_timestamp(tmp_path):
    eligible = ["SYM_A", "SYM_B"]
    now = datetime.now(timezone.utc)
    stock_client = MagicMock()
    stock_client.get_stock_bars.return_value = MagicMock(data={}, next_page_token=None)
    engine = DailySuitabilityEngine(
        settings=Settings(),
        stock_client=stock_client,
        cache_dir=str(tmp_path),
        historical_feed="sip",
    )
    engine.save_persisted_pool(
        SuitabilityResult(
            pool=eligible,
            quarantined=[],
            metrics={},
            exclusion_counts={},
            requested_feed="SIP",
            actual_feed="SIP",
            data_source="SIP",
            generated_at=(now + timedelta(hours=1)).isoformat(),
            stale=False,
            cached=True,
            config_signature=engine._compute_config_signature(),
            universe_signature=engine._compute_universe_signature(eligible),
        )
    )

    assert engine.load_stale_fallback_pool(eligible_symbols=eligible) is None
    with pytest.raises(RuntimeError, match="no valid compatible cached pool"):
        engine.evaluate_universe(eligible, now_utc=now)
    stock_client.get_stock_bars.assert_called_once()


def test_layer2_universe_signature_covers_middle_symbols(tmp_path):
    engine = DailySuitabilityEngine(
        settings=Settings(),
        cache_dir=str(tmp_path),
        historical_feed="sip",
    )
    original = [f"SYM{i:02d}" for i in range(20)]
    changed_middle = list(original)
    changed_middle[10] = "SYM10X"

    assert original[:10] == changed_middle[:10]
    assert original[-1] == changed_middle[-1]
    assert engine._compute_universe_signature(original) != engine._compute_universe_signature(
        changed_middle
    )


def test_feed_split_defaults_and_layer2_pool_target(monkeypatch):
    for key in (
        "ALPACA_HISTORICAL_FEED",
        "ALPACA_REALTIME_FEED",
        "ALPACA_DATA_FEED",
        "ALPACA_ALLOW_HISTORICAL_FEED_FALLBACK",
        "MAX_DAILY_POOL_SIZE",
        "MIN_UNIVERSE_HEALTH",
    ):
        monkeypatch.delenv(key, raising=False)
    settings = Settings()
    assert settings.alpaca_historical_feed == "sip"
    assert settings.alpaca_realtime_feed == "sip"
    assert settings.alpaca_data_feed == "sip"
    assert settings.max_daily_pool_size == 50
    assert settings.min_universe_health == 50
    assert settings.max_universe_cache_age_hours == 24.0
    assert settings.alpaca_allow_historical_feed_fallback is False


def test_corrupt_layer1_cache_metadata_is_rejected(tmp_path):
    engine = StructuralEligibilityEngine(cache_dir=str(tmp_path))
    engine.save_persisted_cache(
        ["AAPL", "MSFT"],
        {"AAPL": {}, "MSFT": {}},
        datetime.now(timezone.utc),
    )
    cached, metadata, fetched = engine.load_validated_cache(datetime.now(timezone.utc), 24, 1)
    assert cached == []
    assert metadata == {}
    assert fetched is None
