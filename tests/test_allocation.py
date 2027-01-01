from __future__ import annotations

import pytest

from money_mintter.config import Settings


def test_allocation_f_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAX_SINGLE_POSITION_PCT", raising=False)
    monkeypatch.delenv("COMMISSION_PER_ORDER_USD", raising=False)
    monkeypatch.delenv("COMMISSION_PER_SHARE_USD", raising=False)
    monkeypatch.delenv("MIN_GROSS_TO_COST_MULTIPLE", raising=False)

    s = Settings()
    assert s.max_single_position_pct == 0.90
    assert s.commission_per_order_usd == 0.35
    assert s.commission_per_share_usd == 0.0035
    assert s.min_gross_to_cost_multiple == 3.0

    monkeypatch.setenv("MAX_SINGLE_POSITION_PCT", "90")
    s2 = Settings()
    assert s2.max_single_position_pct == 0.90

    monkeypatch.setenv("MAX_SINGLE_POSITION_PCT", "0")
    with pytest.raises(ValueError, match="MAX_SINGLE_POSITION_PCT"):
        Settings()

    monkeypatch.delenv("MAX_SINGLE_POSITION_PCT", raising=False)
    monkeypatch.setenv("COMMISSION_PER_ORDER_USD", "-1")
    with pytest.raises(ValueError, match="COMMISSION_PER_ORDER_USD"):
        Settings()
