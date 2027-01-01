from __future__ import annotations

import pytest

from money_mintter.config import Settings


def test_settings_validation_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MIN_REWARD_RISK", raising=False)
    monkeypatch.delenv("MIN_TARGET_PCT", raising=False)
    s = Settings()
    assert s.min_reward_risk == 0.0
    assert s.min_target_pct == 0.0

    monkeypatch.setenv("MIN_REWARD_RISK", "-1.0")
    with pytest.raises(ValueError, match="min_reward_risk"):
        Settings()

    monkeypatch.delenv("MIN_REWARD_RISK", raising=False)
    monkeypatch.setenv("MIN_TARGET_PCT", "1.5")
    s2 = Settings()
    assert s2.min_target_pct == 1.5
