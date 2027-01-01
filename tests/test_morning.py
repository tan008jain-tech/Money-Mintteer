from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from money_mintter.domain import Side
from money_mintter.strategy.morning import NY, Pattern, Signal

AT = datetime(2026, 12, 1, 10, tzinfo=NY)


def test_stable_key_across_restarts_and_distinct_sides():
    seen = set()
    for i in range(400):
        at = AT + timedelta(days=i)
        for side in Side:
            for family in Pattern:
                a = Signal("XYZ", at, family, side, 1)
                b = Signal("XYZ", at.astimezone(timezone.utc), family, side, 7)
                assert a.key == b.key and a.expires == b.expires
                assert a.key not in seen
                seen.add(a.key)
    with pytest.raises(ValueError):
        Signal('ABC', AT.replace(tzinfo=None), Pattern.PULLBACK, Side.BUY, 2)


@pytest.mark.parametrize("args", [[], ["--scan"], ["--reconcile"], ["--check"], ["--session"]])
def test_launch_has_one_explicit_writer(monkeypatch, args):
    import money_mintter.main as launcher
    monkeypatch.setattr("sys.argv", ["mm"] + args)
    for key in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.setenv(key, "offline")
    monkeypatch.setenv("MM_TRADING_MODE", "paper")
    monkeypatch.setenv("APCA_API_BASE_URL", "https://paper-api.alpaca.markets")
    read = Mock(return_value=0)
    write = Mock(return_value=0)
    validate = Mock(wraps=launcher.validate_paper)
    monkeypatch.setattr(launcher, "validate_paper", validate)
    monkeypatch.setattr(launcher, "check_connection", read)
    monkeypatch.setattr(launcher.live_bot, "main", write)
    assert launcher.main() == 0
    validated = validate.call_args.args[0]
    if args == ["--session"]:
        write.assert_called_once_with(settings=validated)
        assert write.call_args.kwargs["settings"] is validated
        read.assert_not_called()
    else:
        write.assert_not_called()
        read.assert_called_once()
