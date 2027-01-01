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


@pytest.mark.parametrize("args", [[], ["--scan"], ["--reconcile"], ["--check"], ["--observe"], ["--session"]])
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


def test_pattern_boundaries_and_occupancy():
    from dataclasses import replace
    from money_mintter.core.panel import Observation
    from money_mintter.strategy.morning import on_grid, ranked_signals, reference_slots
    assert sum(on_grid(AT + timedelta(minutes=i)) for i in range(-60, 360)) == 8
    assert not on_grid(AT, AT+timedelta(hours=1))
    for d in (1, -1):
        a = Observation("A", AT, d, d*150, -d*10, 200, d*12, d*15, d*1,
                        .65 if d==1 else .35, True)
        b = replace(a, symbol="B", move15=d*201, spy=-d*30)
        seen = set()
        ranked = ranked_signals([a,b], seen)
        assert [s.symbol for s in ranked] == ["B","A"]
        assert [s.sign for s in ranked]==[-d,d]
        assert not ranked_signals([b], seen)
        for row in [replace(a, proxy=None), replace(a, spy=0), replace(b, move15=d*200),
                    replace(a, move5=0), replace(a, breadth=.5), replace(a, vwap_distance=0)]:
            assert not ranked_signals([row], set())
        earlier = set()
        ranked_signals([replace(b, spy=None)], earlier)
        assert not ranked_signals([replace(b, at=AT+timedelta(minutes=15))], earlier)
        busy = {}
        assert list(reference_slots(ranked, busy, 1)) == ranked[:1]
        assert not list(reference_slots(ranked, busy, 1))
        later = replace(ranked[1], at=AT+timedelta(minutes=30))
        assert list(reference_slots([later], busy, 1)) == [later]


def test_deterministic_across_input_order():
    from money_mintter.core.panel import Observation
    from money_mintter.strategy.morning import ranked_signals
    import random
    rng = random.Random(22)
    rows = [Observation(str(i),AT,1,75,-1,1,1,2,3,.75,True) for i in range(500)]
    for _ in range(25):
        rng.shuffle(rows)
        assert [s.symbol for s in ranked_signals(rows,set())] == sorted(r.symbol for r in rows)
