from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from money_mintter.core.opportunity import assess, profit_objective
from money_mintter.core.profit_review import review
from money_mintter.domain import Side
from money_mintter.strategy.ict.thresholds import _atr14


def test_flat_print_contributes_zero_without_truncating_window():
    bars = [dict(high=11, low=9, close=10) for _ in range(15)]
    bars[-1] = dict(high=10, low=10, close=10)
    assert _atr14(bars) == pytest.approx(26/14)
    assert _atr14([bars[-1]] * 15) is None
    bars[-1]["low"] = 12
    assert _atr14(bars) is None


@pytest.mark.parametrize("d", [1, -1])
def test_reversal_uses_intervening_vwap_and_revalidates_spread(d):
    context = dict(close=100, open=100+d, vwap=100+2*d, atr5=1, stock=.01*d, rs=.5+.1*d)
    inst = SimpleNamespace(side=Side.BUY if d == 1 else Side.SELL, entry_price=100,
                           stop_price=100-d, target_price=100+8*d, confirmations=("struct",), context=tuple(context.items()))
    target = profit_objective(inst, 100, 100+8*d, 45)
    assert target == 100+2*d
    assert not assess(inst, 100, 100-d, target, .02, 45)[1]
    assert assess(inst, 100, 100-d, target, .51, 45)[1]
    inst.confirmations = ()
    assert assess(inst, 100, 100-d, target, .02, 45)[1]


@pytest.mark.parametrize("d", [1, -1])
def test_trail_decides_only_on_later_completed_close(d):
    start = datetime(2026, 12, 29, 16, tzinfo=timezone.utc)
    step = timedelta(minutes=1)
    bars = [SimpleNamespace(timestamp=start+i*step, high=100+d*x+.1,
                            low=100+d*x-.1, close=100+d*x)
            for i, x in enumerate([.5, .8, 1.2, .2, 5])]
    args = (100, 100-d, d, start)
    assert review(bars, *args, start+3*step)["shadow_exit"] is None
    result = review(bars, *args, start+4*step)
    assert result["shadow_exit"]["close_r"] == .2
    assert result["mfe_r"] == 1.3
    assert review(bars[1:], *args, start+4*step)["shadow_exit"] is None
