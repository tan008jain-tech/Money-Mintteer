from __future__ import annotations

from datetime import datetime, timezone
import pytest

from money_mintter.config import Settings
from money_mintter.core.suitability import DailySuitabilityEngine, SuitabilityResult


def test_fix_b_layer2_cache_reuse_and_fallback(tmp_path) -> None:
    """Comprehensive regression tests for FIX B: Layer 2 suitability cache reuse, fallback, and metadata validation."""
    cache_dir = str(tmp_path)
    settings = Settings()
    engine = DailySuitabilityEngine(settings=settings, cache_dir=cache_dir, historical_feed="iex")

    now_utc = datetime.now(timezone.utc)
    config_sig = engine._compute_config_signature()
    universe_sig = engine._compute_universe_signature(["AAPL", "MSFT"])

    # Mock stock client for tests where fresh cache is not reused
    class MockStockClient:
        def get_stock_bars(self, req):
            raise RuntimeError("Stock client should not be called during fresh cache reuse")

    engine.stock_client = MockStockClient()

    # 1. Valid fresh cache reuse (stale=False, non-empty pool, matching signatures)
    fresh_result = SuitabilityResult(
        pool=["AAPL", "MSFT"],
        quarantined=[],
        metrics={},
        exclusion_counts={},
        requested_feed="iex",
        actual_feed="iex",
        data_source="iex",
        generated_at=now_utc.isoformat(),
        stale=False,
        cached=False,
        config_signature=config_sig,
        universe_signature=universe_sig,
    )
    engine.save_persisted_pool(fresh_result)

    res_fresh = engine.evaluate_universe(["AAPL", "MSFT"], now_utc=now_utc, force_refresh=False)
    assert res_fresh is not None
    assert res_fresh.pool == ["AAPL", "MSFT"]
    assert res_fresh.stale is False
    assert res_fresh.cached is True
    assert res_fresh.config_signature == config_sig
    assert res_fresh.universe_signature == universe_sig

    # 2. Stale cache rejected from normal fresh reuse, but loaded via fallback with stale=True and meaningful metadata
    stale_result = SuitabilityResult(
        pool=["AAPL", "MSFT"],
        quarantined=[],
        metrics={},
        exclusion_counts={},
        requested_feed="iex",
        actual_feed="iex",
        data_source="iex",
        generated_at=now_utc.isoformat(),
        stale=True,
        cached=False,
        config_signature=config_sig,
        universe_signature=universe_sig,
    )
    engine.save_persisted_pool(stale_result)

    # Mock client that fails fetch so stale fallback is triggered
    class FailingStockClient:
        def get_stock_bars(self, req):
            raise RuntimeError("API fetch failure")

    engine.stock_client = FailingStockClient()

    res_stale_fallback = engine.evaluate_universe(["AAPL", "MSFT"], now_utc=now_utc, force_refresh=False)
    assert res_stale_fallback is not None
    assert res_stale_fallback.stale is True
    assert res_stale_fallback.cached is False
    assert res_stale_fallback.pool == ["AAPL", "MSFT"]
    assert res_stale_fallback.generated_at == now_utc.isoformat()
    assert res_stale_fallback.config_signature == config_sig
    assert res_stale_fallback.universe_signature == universe_sig

    # 3. Empty persisted pool rejected as fresh (rejection triggers fetch attempt -> fails -> fallback rejects empty pool -> raises RuntimeError)
    empty_pool_result = SuitabilityResult(
        pool=[],
        quarantined=[],
        metrics={},
        exclusion_counts={},
        requested_feed="iex",
        actual_feed="iex",
        data_source="iex",
        generated_at=now_utc.isoformat(),
        stale=False,
        cached=False,
        config_signature=config_sig,
        universe_signature=universe_sig,
    )
    engine.save_persisted_pool(empty_pool_result)

    with pytest.raises(RuntimeError, match="Layer 2 historical bar fetch failed"):
        engine.evaluate_universe(["AAPL", "MSFT"], now_utc=now_utc, force_refresh=False)

    # 4. Signature mismatch rejection (config signature mismatch rejects cache reuse and fallback, raising RuntimeError)
    bad_config_result = SuitabilityResult(
        pool=["AAPL", "MSFT"],
        quarantined=[],
        metrics={},
        exclusion_counts={},
        requested_feed="iex",
        actual_feed="iex",
        data_source="iex",
        generated_at=now_utc.isoformat(),
        stale=False,
        cached=False,
        config_signature="invalid_config_sig",
        universe_signature=universe_sig,
    )
    engine.save_persisted_pool(bad_config_result)

    with pytest.raises(RuntimeError, match="Layer 2 historical bar fetch failed"):
        engine.evaluate_universe(["AAPL", "MSFT"], now_utc=now_utc, force_refresh=False)

    # 5. Universe signature mismatch rejection
    bad_univ_result = SuitabilityResult(
        pool=["AAPL", "MSFT"],
        quarantined=[],
        metrics={},
        exclusion_counts={},
        requested_feed="iex",
        actual_feed="iex",
        data_source="iex",
        generated_at=now_utc.isoformat(),
        stale=False,
        cached=False,
        config_signature=config_sig,
        universe_signature="invalid_univ_sig",
    )
    engine.save_persisted_pool(bad_univ_result)

    with pytest.raises(RuntimeError, match="Layer 2 historical bar fetch failed"):
        engine.evaluate_universe(["AAPL", "MSFT"], now_utc=now_utc, force_refresh=False)
