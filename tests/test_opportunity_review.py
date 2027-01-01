from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from money_mintter.core.profit_review import review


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
