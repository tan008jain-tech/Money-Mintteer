"""Configuration and command boundaries. These checks require no market or broker."""
from dataclasses import replace
import sys

import pytest

from money_mintter.config import Settings
from money_mintter.main import main, validate_paper


def test_paper_launch_policy():
    settings = replace(Settings(), trading_mode="paper", alpaca_base_url="https://paper-api.alpaca.markets",
                       alpaca_api_key="unused", alpaca_secret_key="unused",
                       alpaca_historical_feed="sip", alpaca_realtime_feed="sip",
                       alpaca_allow_historical_feed_fallback=False)
    validate_paper(settings)
    for edits in (dict(alpaca_api_key=" "), dict(alpaca_secret_key=""),
                  dict(trading_mode="live", alpaca_base_url="https://api.alpaca.markets"),
                  dict(alpaca_historical_feed="iex"), dict(alpaca_realtime_feed="iex"),
                  dict(alpaca_allow_historical_feed_fallback=True)):
        with pytest.raises(ValueError):
            validate_paper(replace(settings, **edits))


@pytest.mark.parametrize("args", [["--check", "--session"], ["--scan", "--session"], ["--sess"]])
def test_trading_requires_explicit_unambiguous_command(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["money_mintter.main", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
