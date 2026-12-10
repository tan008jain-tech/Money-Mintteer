from __future__ import annotations

import pytest
from copy import deepcopy
from datetime import datetime, timezone, timedelta, date as dt_date
from zoneinfo import ZoneInfo

from money_mintter.domain import Side
from money_mintter.strategy.candles import Candle
from money_mintter.strategy.ict.adapter import ICTAcquisitionResult, _create_verified_acquisition_result
from money_mintter.strategy.ict.thresholds import derive_equity_ict_thresholds
from money_mintter.strategy.ict.integration import (
    run_ict_integration,
    DiagnosticICTSignal,
    generate_production_ict_signals,
    ICTExecutionInstruction,
    ICTDeduplicationTracker,
    MAX_ICT_SIGNAL_AGE_SECONDS,
    select_opposing_liquidity_target,
)
import money_mintter.strategy.ict.backtest_entry_modes as bem
from money_mintter.strategy.ict.v106_dynamic_rr_zone_entry import _G, INST


def test_ict_integration_adapter_and_generation() -> None:
    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc) # 08:30 CDT

    b1_list = [
        Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0 + i*0.1, high=101.0 + i*0.1, low=99.0 + i*0.1, close=100.5 + i*0.1, volume=1000.0)
        for i in range(60)
    ]
    b5_list = [
        Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0 + i, high=102.0 + i, low=98.0 + i, close=101.0 + i, volume=5000.0)
        for i in range(12)
    ]

    acq = _create_verified_acquisition_result(
        symbol="AAPL",
        b1_candles=tuple(b1_list),
        b5_candles=tuple(b5_list),
        feed="sip",
        b1_success=True,
        b5_success=True,
    )

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=tz_utc)
    eval_dates = [dt_date(2026, 6, 2)]

    adapter_res, signals = run_ict_integration(
        acquisition_result=acq,
        as_of=as_of,
        evaluation_dates=eval_dates,
    )

    assert adapter_res.symbol == "AAPL"
    assert adapter_res.feed == "sip"
    assert len(adapter_res.b5) == 12
    for sig in signals:
        assert sig.symbol == "AAPL"
        assert sig.is_diagnostic is True


def test_ict_integration_state_restoration_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = {"sentinel": "original_state_object"}
    monkeypatch.setitem(_G, "NQ", sentinel)
    inst_before = deepcopy(INST)

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="SPY", timestamp=t_start + timedelta(minutes=i), open=500.0, high=501.0, low=499.0, close=500.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="SPY", timestamp=t_start + timedelta(minutes=i*5), open=500.0, high=502.0, low=498.0, close=501.0, volume=5000.0) for i in range(2)]

    acq = _create_verified_acquisition_result(
        symbol="SPY",
        b1_candles=tuple(b1_list),
        b5_candles=tuple(b5_list),
        feed="sip",
        b1_success=True,
        b5_success=True,
    )

    as_of = datetime(2026, 6, 2, 14, 0, tzinfo=tz_utc)
    run_ict_integration(acq, as_of, [dt_date(2026, 6, 2)])

    assert _G["NQ"] is sentinel
    assert INST == inst_before


def test_ict_integration_state_restoration_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = "original_sentinel_object"
    monkeypatch.setitem(_G, "NQ", sentinel)
    inst_before = deepcopy(INST)

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="MSFT", timestamp=t_start + timedelta(minutes=i), open=400.0, high=401.0, low=399.0, close=400.5, volume=1000.0) for i in range(5)]
    b5_list = [Candle(symbol="MSFT", timestamp=t_start + timedelta(minutes=i*5), open=400.0, high=402.0, low=398.0, close=401.0, volume=5000.0) for i in range(1)]

    acq = _create_verified_acquisition_result(
        symbol="MSFT",
        b1_candles=tuple(b1_list),
        b5_candles=tuple(b5_list),
        feed="sip",
        b1_success=True,
        b5_success=True,
    )

    def mock_generate_all(dates):
        raise RuntimeError("simulated strategy failure")

    monkeypatch.setattr("money_mintter.strategy.ict.integration.generate_all", mock_generate_all)

    as_of = datetime(2026, 6, 2, 14, 0, tzinfo=tz_utc)
    with pytest.raises(RuntimeError, match="simulated strategy failure"):
        run_ict_integration(acq, as_of, [dt_date(2026, 6, 2)])

    assert _G["NQ"] is sentinel
    assert INST == inst_before


def test_ict_integration_sequential_symbols() -> None:
    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)

    b1_aapl = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=200.0, high=201.0, low=199.0, close=200.5, volume=1000.0) for i in range(10)]
    b5_aapl = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=200.0, high=202.0, low=198.0, close=201.0, volume=5000.0) for i in range(2)]

    b1_spy = [Candle(symbol="SPY", timestamp=t_start + timedelta(minutes=i), open=500.0, high=501.0, low=499.0, close=500.5, volume=1000.0) for i in range(10)]
    b5_spy = [Candle(symbol="SPY", timestamp=t_start + timedelta(minutes=i*5), open=500.0, high=502.0, low=498.0, close=501.0, volume=5000.0) for i in range(2)]

    acq_aapl = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_aapl), b5_candles=tuple(b5_aapl), feed="sip", b1_success=True, b5_success=True)
    acq_spy = _create_verified_acquisition_result(symbol="SPY", b1_candles=tuple(b1_spy), b5_candles=tuple(b5_spy), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 14, 0, tzinfo=tz_utc)

    _, sigs_aapl = run_ict_integration(acq_aapl, as_of, [dt_date(2026, 6, 2)])
    _, sigs_spy = run_ict_integration(acq_spy, as_of, [dt_date(2026, 6, 2)])

    for s in sigs_aapl:
        assert s.symbol == "AAPL"
    for s in sigs_spy:
        assert s.symbol == "SPY"
    assert "NQ" not in _G


def test_ict_integration_mock_signal_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_raw_signal = {
        "sym": "NQ",
        "date": dt_date(2026, 6, 2),
        "side": "bull",
        "t": 1234567890000000,
        "e": 100.5,
        "sp": 98.0,
        "risk": 2.5,
        "score": 4,
        "zt": "ifvg",
        "rej": True,
        "hour": 9,
        "cisd": True,
        "struct_15m": True,
        "sw15": True,
    }

    def mock_generate_all(dates):
        return [mock_raw_signal]

    monkeypatch.setattr("money_mintter.strategy.ict.integration.generate_all", mock_generate_all)

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="TSLA", timestamp=t_start + timedelta(minutes=i), open=200.0, high=201.0, low=199.0, close=200.5, volume=1000.0) for i in range(5)]
    b5_list = [Candle(symbol="TSLA", timestamp=t_start + timedelta(minutes=i*5), open=200.0, high=202.0, low=198.0, close=201.0, volume=5000.0) for i in range(1)]
    acq = _create_verified_acquisition_result(symbol="TSLA", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 14, 0, tzinfo=tz_utc)

    _, signals = run_ict_integration(acq, as_of, [dt_date(2026, 6, 2)])

    assert len(signals) == 1
    sig = signals[0]
    assert sig.symbol == "TSLA"
    assert sig.date == dt_date(2026, 6, 2)
    assert sig.side == "bull"
    assert sig.timestamp_ns == 1234567890000000
    assert sig.entry_price == 100.5
    assert sig.stop_loss == 98.0
    assert sig.risk == 2.5
    assert sig.score == 4
    assert sig.zone_type == "ifvg"
    assert sig.rejection is True
    assert sig.hour == 9
    assert sig.cisd_passed is True
    assert sig.structure_15m_passed is True
    assert sig.sweep_15m is True
    assert sig.is_diagnostic is True

    with pytest.raises(Exception):
        sig.symbol = "EXCHANGE_ORDER"


def test_ict_diagnostic_signal_immutability_and_non_executable() -> None:
    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="GOOG", timestamp=t_start + timedelta(minutes=i), open=150.0, high=151.0, low=149.0, close=150.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="GOOG", timestamp=t_start + timedelta(minutes=i*5), open=150.0, high=152.0, low=148.0, close=151.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="GOOG", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 14, 0, tzinfo=tz_utc)
    _, signals = run_ict_integration(acq, as_of, [dt_date(2026, 6, 2)])

    for sig in signals:
        assert sig.is_diagnostic is True
        with pytest.raises(Exception):
            sig.symbol = "EXCHANGE_ORDER"


def test_production_ict_rejects_iex_feed() -> None:
    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=timezone.utc)
    acquisition = _create_verified_acquisition_result(
        symbol="AAPL",
        b1_candles=(),
        b5_candles=(),
        feed="iex",
        b1_success=True,
        b5_success=True,
    )
    with pytest.raises(ValueError, match="requires SIP acquisition data"):
        generate_production_ict_signals(
            acquisition,
            as_of,
            evaluation_dates=[dt_date(2026, 6, 2)],
            _allow_historical_evaluation=True,
        )


def test_generate_production_ict_signals_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_raw_signal = {
        "side": "bull",
        "ns": 1780400000000000000,
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "disp_fvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": datetime(2026, 6, 2, 10, 0, tzinfo=ZoneInfo("America/Chicago")),
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }

    def mock_gen_sweep_entries(*args, **kwargs):
        return [mock_raw_signal]

    monkeypatch.setattr("money_mintter.strategy.ict.integration.gen_sweep_entries_enriched", mock_gen_sweep_entries)
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        lambda *args, **kwargs: [(104.0, "previous_session_high"), (106.0, "asia_high")],
    )

    mock_entry_signal = {
        "time": datetime(2026, 6, 2, 10, 0, tzinfo=ZoneInfo("America/Chicago")),
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "entry": 100.0,
        "stop": 98.0,
        "risk_pts": 2.0,
        "score": 3,
        "rr": 1.7,
    }
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.apply_entry_mode",
        lambda *args, **kwargs: dict(mock_entry_signal),
    )

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=tz_utc)
    adapter_res, instructions = generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], _allow_historical_evaluation=True)

    assert adapter_res.symbol == "AAPL"
    assert len(instructions) == 1
    inst = instructions[0]
    assert inst.symbol == "AAPL"
    assert inst.side == Side.BUY
    assert inst.entry_price == 100.0
    assert inst.stop_price == 98.0
    # The nearest opposing liquidity level is the target, not a synthetic R multiple.
    assert inst.target_price == pytest.approx(104.0)
    assert inst.target_source == "previous_session_high"
    assert inst.reward_risk == pytest.approx(2.0)
    assert "liquidity_target_previous_session_high" in inst.reason
    assert inst.risk_pts == 2.0
    assert inst.zone_type == "disp_fvg"
    assert inst.is_diagnostic is False



@pytest.mark.parametrize(
    ("age_seconds", "expected_instruction_count"),
    [
        (MAX_ICT_SIGNAL_AGE_SECONDS - 0.1, 1),
        (MAX_ICT_SIGNAL_AGE_SECONDS, 0),
        (MAX_ICT_SIGNAL_AGE_SECONDS + 60.0, 0),
    ],
)
def test_production_signal_generation_enforces_confirmation_expiry(
    monkeypatch: pytest.MonkeyPatch,
    age_seconds: float,
    expected_instruction_count: int,
) -> None:
    from money_mintter.strategy.ict.adapter import _create_verified_acquisition_result

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=timezone.utc)
    signal_time = (as_of - timedelta(seconds=age_seconds)).astimezone(
        ZoneInfo("America/Chicago")
    )
    raw = {
        "side": "bull",
        "ns": int(signal_time.timestamp() * 1_000_000_000),
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "disp_fvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": signal_time,
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.gen_sweep_entries_enriched",
        lambda *args, **kwargs: [raw],
    )
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.apply_entry_mode",
        lambda *args, **kwargs: {
            "time": signal_time,
            "zone_top": 101.0,
            "zone_bot": 99.0,
            "entry": 100.0,
            "stop": 98.0,
            "risk_pts": 2.0,
            "score": 3,
            "rr": 1.7,
        },
    )
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.bar_trading_date",
        lambda _moment: dt_date(2026, 6, 2),
    )
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        lambda *args, **kwargs: [(104.0, "test_opposing_high")],
    )

    t_start = as_of - timedelta(minutes=120)
    b1 = tuple(
        Candle(
            symbol="AAPL",
            timestamp=t_start + timedelta(minutes=i),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=1000.0,
        )
        for i in range(120)
    )
    b5 = tuple(
        Candle(
            symbol="AAPL",
            timestamp=t_start + timedelta(minutes=i * 5),
            open=100.0,
            high=102.0,
            low=98.0,
            close=101.0,
            volume=5000.0,
        )
        for i in range(24)
    )
    acq = _create_verified_acquisition_result(
        symbol="AAPL",
        b1_candles=b1,
        b5_candles=b5,
        feed="sip",
        b1_success=True,
        b5_success=True,
    )
    diagnostics: dict[str, int] = {}

    _, instructions = generate_production_ict_signals(
        acq,
        as_of,
        evaluation_dates=None,
        diagnostics=diagnostics,
    )

    assert len(instructions) == expected_instruction_count
    assert diagnostics["expired_signal_count"] == int(
        age_seconds >= MAX_ICT_SIGNAL_AGE_SECONDS
    )


def test_production_ict_ifvg_time_restriction(monkeypatch: pytest.MonkeyPatch) -> None:
    # IFVG before 9:00 CT (e.g. 08:30 CT) should be excluded
    early_ns = int(datetime(2026, 6, 2, 8, 30, tzinfo=ZoneInfo("America/Chicago")).timestamp() * 1e9)
    late_ns = int(datetime(2026, 6, 2, 9, 30, tzinfo=ZoneInfo("America/Chicago")).timestamp() * 1e9)

    raw_early = {
        "side": "bull",
        "ns": early_ns,
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "ifvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": datetime(2026, 6, 2, 8, 30, tzinfo=ZoneInfo("America/Chicago")),
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }
    raw_late = {
        "side": "bull",
        "ns": late_ns,
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "ifvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": datetime(2026, 6, 2, 9, 30, tzinfo=ZoneInfo("America/Chicago")),
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }

    def mock_gen_sweep_entries(*args, **kwargs):
        return [raw_early, raw_late]

    monkeypatch.setattr("money_mintter.strategy.ict.integration.gen_sweep_entries_enriched", mock_gen_sweep_entries)
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        lambda *args, **kwargs: [(104.0, "test_opposing_high")],
    )

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="MSFT", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="MSFT", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="MSFT", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 16, 0, tzinfo=tz_utc)
    _, instructions = generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], _allow_historical_evaluation=True)

    # Only late_ns (9:30 CT) should be retained, early_ns (8:30 CT) excluded
    assert len(instructions) == 1
    assert instructions[0].timestamp_ns == late_ns


def test_persistent_deduplication_tracker(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_raw_signal = {
        "side": "bull",
        "ns": 1780400000000000000,
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "disp_fvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": datetime(2026, 6, 2, 10, 0, tzinfo=ZoneInfo("America/Chicago")),
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }

    def mock_gen_sweep_entries(*args, **kwargs):
        return [mock_raw_signal]

    monkeypatch.setattr("money_mintter.strategy.ict.integration.gen_sweep_entries_enriched", mock_gen_sweep_entries)
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        lambda *args, **kwargs: [(104.0, "test_opposing_high")],
    )

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=tz_utc)
    tracker = ICTDeduplicationTracker()

    _, instructions1 = generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], dedup_tracker=tracker, _allow_historical_evaluation=True)
    assert len(instructions1) == 1

    # Call again with same tracker without marking executed -> unsubmitted signal remains recoverable
    _, instructions2 = generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], dedup_tracker=tracker, _allow_historical_evaluation=True)
    assert len(instructions2) == 1

    # Mark zone as executed -> deduplicated (0 new instructions)
    tracker.mark_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    _, instructions3 = generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], dedup_tracker=tracker, _allow_historical_evaluation=True)
    assert len(instructions3) == 0


def test_deduplication_lifecycle_executed_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_raw_signal = {
        "side": "bull",
        "ns": 1780400000000000000,
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "disp_fvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": datetime(2026, 6, 2, 10, 0, tzinfo=ZoneInfo("America/Chicago")),
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }

    def mock_gen_sweep_entries(*args, **kwargs):
        return [mock_raw_signal]

    monkeypatch.setattr("money_mintter.strategy.ict.integration.gen_sweep_entries_enriched", mock_gen_sweep_entries)

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=tz_utc)
    tracker = ICTDeduplicationTracker()
    # Mark zone as executed prior to generation
    tracker.mark_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)

    _, instructions = generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], dedup_tracker=tracker, _allow_historical_evaluation=True)
    assert len(instructions) == 0


def test_no_global_nq_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    slip_before = bem.SLIP
    max_risk_before = bem.MAX_RISK

    mock_raw_signal = {
        "side": "bull",
        "ns": 1780400000000000000,
        "ep_close": 100.0,
        "ep_zone": 100.0,
        "sp": 98.0,
        "sp_struct": 98.0,
        "score": 3,
        "zt": "disp_fvg",
        "zone_top": 101.0,
        "zone_bot": 99.0,
        "time": datetime(2026, 6, 2, 10, 0, tzinfo=ZoneInfo("America/Chicago")),
        "close_confirmed": True,
        "c1_b1_idx": 0,
        "bar_idx": 0,
        "c1_close": 100.0,
        "c1_high": 101.0,
        "c1_low": 99.0,
        "c1_open": 99.5,
    }

    def mock_gen_sweep_entries(*args, **kwargs):
        return [mock_raw_signal]

    monkeypatch.setattr("money_mintter.strategy.ict.integration.gen_sweep_entries_enriched", mock_gen_sweep_entries)

    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=tz_utc)
    generate_production_ict_signals(acq, as_of, [dt_date(2026, 6, 2)], _allow_historical_evaluation=True)

    assert bem.SLIP == slip_before
    assert bem.MAX_RISK == max_risk_before


def test_current_session_resolution_and_fail_closed() -> None:
    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 5, 15, 0, tzinfo=tz_utc)
    with pytest.raises(ValueError, match="Current session date .* cannot be resolved or validated"):
        generate_production_ict_signals(acq, as_of, evaluation_dates=None)


def test_production_historical_override_rejection() -> None:
    tz_utc = timezone.utc
    t_start = datetime(2026, 6, 2, 13, 30, tzinfo=tz_utc)
    b1_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0) for i in range(10)]
    b5_list = [Candle(symbol="AAPL", timestamp=t_start + timedelta(minutes=i*5), open=100.0, high=102.0, low=98.0, close=101.0, volume=5000.0) for i in range(2)]
    acq = _create_verified_acquisition_result(symbol="AAPL", b1_candles=tuple(b1_list), b5_candles=tuple(b5_list), feed="sip", b1_success=True, b5_success=True)

    as_of = datetime(2026, 6, 2, 15, 0, tzinfo=tz_utc)
    with pytest.raises(ValueError, match="Historical multi-date evaluation .* restricted to testing-only"):
        generate_production_ict_signals(acq, as_of, evaluation_dates=[dt_date(2026, 6, 2)], _allow_historical_evaluation=False)



def test_production_passes_prior_session_higher_timeframe_levels_into_v106(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        lambda *args, **kwargs: [],
    )

    def capture_entries(b5, b1, ds5, de5, d, liq_levels, *args, **kwargs):
        captured["b5"] = tuple(b5)
        captured["b1"] = tuple(b1)
        captured["liquidity"] = tuple(liq_levels)
        return []

    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.gen_sweep_entries_enriched",
        capture_entries,
    )

    def candle(
        timestamp: datetime,
        high: float,
        low: float,
        *,
        close: float | None = None,
        volume: float = 1000.0,
    ) -> Candle:
        return Candle(
            symbol="AAPL",
            timestamp=timestamp,
            open=(high + low) / 2.0,
            high=high,
            low=low,
            close=(high + low) / 2.0 if close is None else close,
            volume=volume,
        )

    b1_start = datetime(2026, 6, 2, 13, 30, tzinfo=timezone.utc)
    b1 = tuple(
        candle(b1_start + timedelta(minutes=i), 101.0, 99.0, volume=1000.0)
        for i in range(12)
    )
    b5 = (
        candle(datetime(2026, 6, 2, 13, 30, tzinfo=timezone.utc), 102.0, 98.0, volume=5000.0),
        candle(datetime(2026, 6, 2, 13, 35, tzinfo=timezone.utc), 103.0, 97.0, volume=5000.0),
    )
    daily = (
        candle(datetime(2026, 6, 1, 13, 30, tzinfo=timezone.utc), 105.0, 95.0),
    )
    four_hour = (
        candle(datetime(2026, 6, 1, 7, 0, tzinfo=timezone.utc), 105.0, 95.0),
        candle(datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc), 110.0, 90.0),
        candle(datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc), 106.0, 94.0),
        # A completed current-session bar is still excluded from the prior-day
        # liquidity map, even though its close is not in the future.
        candle(datetime(2026, 6, 2, 8, 0, tzinfo=timezone.utc), 999.0, 1.0),
    )
    one_hour = (
        candle(datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc), 108.0, 92.0),
        candle(datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc), 112.0, 88.0),
        candle(datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc), 109.0, 91.0),
        candle(datetime(2026, 6, 2, 12, 0, tzinfo=timezone.utc), 888.0, 2.0),
    )

    acquisition = _create_verified_acquisition_result(
        symbol="AAPL",
        b1_candles=b1,
        b5_candles=b5,
        feed="sip",
        b1_success=True,
        b5_success=True,
        daily_candles=daily,
        four_hour_candles=four_hour,
        one_hour_candles=one_hour,
        higher_timeframes_requested=True,
        higher_timeframes_success=True,
    )

    as_of = datetime(2026, 6, 2, 13, 42, tzinfo=timezone.utc)
    adapter_result, instructions = generate_production_ict_signals(
        acquisition,
        as_of,
        evaluation_dates=[dt_date(2026, 6, 2)],
        _allow_historical_evaluation=True,
    )

    liquidity = set(captured["liquidity"])
    assert (105.0, "daily_high") in liquidity
    assert (95.0, "daily_low") in liquidity
    assert (110.0, "4h_swing_high") in liquidity
    assert (90.0, "4h_swing_low") in liquidity
    assert (112.0, "1h_swing_high") in liquidity
    assert (88.0, "1h_swing_low") in liquidity
    assert not any(price in {999.0, 1.0, 888.0, 2.0} for price, _ in liquidity)
    assert adapter_result.higher_timeframes_available is True
    assert instructions == ()


def test_production_uses_completed_five_minute_setup_data_and_later_one_minute_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, tuple[dict, ...]] = {}

    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        lambda *args, **kwargs: [],
    )

    def capture_entries(b5, b1, ds5, de5, d, liq_levels, *args, **kwargs):
        captured["b5"] = tuple(b5)
        captured["b1"] = tuple(b1)
        return []

    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.gen_sweep_entries_enriched",
        capture_entries,
    )

    start = datetime(2026, 6, 2, 13, 30, tzinfo=timezone.utc)
    b1 = tuple(
        Candle(
            "AAPL", start + timedelta(minutes=i),
            100.0, 101.0, 99.0, 100.5, 1000.0,
        )
        for i in range(12)
    )
    b5 = tuple(
        Candle(
            "AAPL", start + timedelta(minutes=i * 5),
            100.0, 102.0, 98.0, 101.0, 5000.0,
        )
        for i in range(3)
    )
    acquisition = _create_verified_acquisition_result(
        symbol="AAPL",
        b1_candles=b1,
        b5_candles=b5,
        feed="sip",
        b1_success=True,
        b5_success=True,
    )

    as_of = datetime(2026, 6, 2, 13, 42, tzinfo=timezone.utc)
    generate_production_ict_signals(
        acquisition,
        as_of,
        evaluation_dates=[dt_date(2026, 6, 2)],
        _allow_historical_evaluation=True,
    )

    completed_5m = captured["b5"]
    one_minute = captured["b1"]
    assert len(completed_5m) == 2
    latest_5m_close = datetime.fromtimestamp(
        completed_5m[-1]["time_ns"] / 1_000_000_000,
        tz=timezone.utc,
    ) + timedelta(minutes=5)
    latest_1m_close = datetime.fromtimestamp(
        one_minute[-1]["time_ns"] / 1_000_000_000,
        tz=timezone.utc,
    ) + timedelta(minutes=1)
    assert latest_5m_close == datetime(2026, 6, 2, 13, 40, tzinfo=timezone.utc)
    assert latest_5m_close <= as_of
    assert latest_1m_close == as_of
    assert latest_1m_close >= latest_5m_close



def _threshold_mapping_bars(bars: tuple[Candle, ...]) -> tuple[dict[str, float], ...]:
    return tuple(
        {"high": bar.high, "low": bar.low, "close": bar.close}
        for bar in bars
    )


def _threshold_bars(
    symbol: str,
    start: datetime,
    count: int,
    step: timedelta,
    amplitude: float,
) -> tuple[Candle, ...]:
    bars = []
    previous_close = 100.0
    for index in range(count):
        close = 100.0 + (amplitude if index % 2 else -amplitude)
        high = max(previous_close, close) + amplitude
        low = min(previous_close, close) - amplitude
        bars.append(
            Candle(
                symbol,
                start + step * index,
                previous_close,
                high,
                low,
                close,
                1000.0,
            )
        )
        previous_close = close
    return tuple(bars)


def test_equity_threshold_profile_scales_with_instrument_volatility() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    low_vol_1m = _threshold_bars("LOW", start, 20, timedelta(minutes=1), 0.02)
    low_vol_5m = _threshold_bars("LOW", start, 20, timedelta(minutes=5), 0.05)
    high_vol_1m = _threshold_bars("HIGH", start, 20, timedelta(minutes=1), 0.50)
    high_vol_5m = _threshold_bars("HIGH", start, 20, timedelta(minutes=5), 1.50)

    low_profile = derive_equity_ict_thresholds(
        _threshold_mapping_bars(low_vol_1m),
        _threshold_mapping_bars(low_vol_5m),
    )
    high_profile = derive_equity_ict_thresholds(
        _threshold_mapping_bars(high_vol_1m),
        _threshold_mapping_bars(high_vol_5m),
    )

    assert low_profile is not None
    assert high_profile is not None
    assert high_profile.atr_1m > low_profile.atr_1m
    assert high_profile.atr_5m > low_profile.atr_5m
    assert high_profile.structural_stop_buffer > low_profile.structural_stop_buffer
    assert high_profile.maximum_fvg_width > low_profile.maximum_fvg_width
    assert high_profile.level_dedup_distance > low_profile.level_dedup_distance
    assert high_profile.minimum_structural_risk > low_profile.minimum_structural_risk


def test_equity_threshold_profile_requires_sufficient_completed_history() -> None:
    start = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    short_1m = _threshold_bars("AAPL", start, 14, timedelta(minutes=1), 0.2)
    short_5m = _threshold_bars("AAPL", start, 14, timedelta(minutes=5), 0.5)

    assert derive_equity_ict_thresholds(
        _threshold_mapping_bars(short_1m),
        _threshold_mapping_bars(short_5m),
    ) is None


def test_production_derives_and_passes_equity_threshold_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def capture_liquidity(*args, **kwargs):
        captured["liquidity_kwargs"] = kwargs
        return []

    def capture_entries(*args, **kwargs):
        captured["entry_thresholds"] = kwargs.get("thresholds")
        captured["entry_slip"] = kwargs.get("slip")
        captured["entry_max_risk"] = kwargs.get("max_risk")
        return [{
            "ns": int(datetime(2026, 6, 2, 15, 0, tzinfo=timezone.utc).timestamp() * 1e9),
            "zt": "disp_fvg",
            "side": "bull",
        }]

    def capture_entry_mode(*args, **kwargs):
        captured["mode_thresholds"] = kwargs.get("thresholds")
        return None

    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.get_liquidity_levels",
        capture_liquidity,
    )
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.gen_sweep_entries_enriched",
        capture_entries,
    )
    monkeypatch.setattr(
        "money_mintter.strategy.ict.integration.apply_entry_mode",
        capture_entry_mode,
    )

    start = datetime(2026, 6, 2, 13, 30, tzinfo=timezone.utc)
    b1 = _threshold_bars("AAPL", start, 120, timedelta(minutes=1), 0.20)
    b5 = _threshold_bars("AAPL", start, 24, timedelta(minutes=5), 0.60)
    acquisition = _create_verified_acquisition_result(
        symbol="AAPL",
        b1_candles=b1,
        b5_candles=b5,
        feed="sip",
        b1_success=True,
        b5_success=True,
    )
    as_of = datetime(2026, 6, 2, 15, 31, tzinfo=timezone.utc)

    diagnostics: dict = {}
    generate_production_ict_signals(
        acquisition,
        as_of,
        evaluation_dates=[dt_date(2026, 6, 2)],
        _allow_historical_evaluation=True,
        diagnostics=diagnostics,
    )

    expected = derive_equity_ict_thresholds(
        tuple(
            {
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
            }
            for bar in b1
        ),
        tuple(
            {
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
            }
            for bar in b5
        ),
    )
    assert captured["entry_thresholds"] == expected
    assert captured["mode_thresholds"] == expected
    assert captured["entry_slip"] == 0.0
    assert captured["entry_max_risk"] == float("inf")
    assert captured["liquidity_kwargs"]["dedup_distance"] == expected.level_dedup_distance
    assert diagnostics["equity_threshold_profile"] == expected.as_dict()



def test_1m_fvg_zone_proximity_is_configurable() -> None:
    bars = [
        {"low": 110.0, "high": 111.0, "close": 110.5},
        {"low": 110.0, "high": 111.0, "close": 110.5},
        {"low": 121.0, "high": 122.0, "close": 121.5},
        {"low": 121.5, "high": 122.5, "close": 122.0},
        {"low": 121.2, "high": 122.2, "close": 121.7},
        {"low": 120.5, "high": 121.5, "close": 121.0},
    ]

    legacy = bem.find_1m_fvg(
        bars,
        touch_idx=0,
        direction="bull",
        zone_top=101.0,
        zone_bot=99.0,
    )
    equity_scaled = bem.find_1m_fvg(
        bars,
        touch_idx=0,
        direction="bull",
        zone_top=101.0,
        zone_bot=99.0,
        max_zone_distance=12.0,
    )

    assert legacy == (None, None)
    assert equity_scaled == (121.25, 5)



def test_nearest_opposing_liquidity_target_for_long_and_short() -> None:
    long_target = select_opposing_liquidity_target(
        [(97.0, "below"), (103.0, "nearest_high"), (105.0, "farther_high")],
        "bull",
        entry_price=100.0,
        stop_price=98.0,
    )
    short_target = select_opposing_liquidity_target(
        [(95.0, "farther_low"), (97.0, "nearest_low"), (103.0, "above")],
        "bear",
        entry_price=100.0,
        stop_price=102.0,
    )

    assert long_target is not None
    assert long_target[0] == pytest.approx(103.0)
    assert long_target[1] == "nearest_high"
    assert long_target[2] == pytest.approx(1.5)
    assert short_target is not None
    assert short_target[0] == pytest.approx(97.0)
    assert short_target[1] == "nearest_low"
    assert short_target[2] == pytest.approx(1.5)


def test_liquidity_target_rejects_nearest_level_with_insufficient_reward_risk() -> None:
    selected = select_opposing_liquidity_target(
        [(100.75, "near_high"), (105.0, "farther_high")],
        "bull",
        entry_price=100.0,
        stop_price=98.0,
        minimum_reward_risk=1.10,
    )

    # Do not jump past the nearest opposing liquidity to manufacture a better RR.
    assert selected is None


def test_liquidity_target_rejects_missing_or_invalid_opposing_levels() -> None:
    assert select_opposing_liquidity_target(
        [(98.0, "below"), (float("nan"), "bad")],
        "bull",
        entry_price=100.0,
        stop_price=98.0,
    ) is None
    assert select_opposing_liquidity_target(
        [(101.0, "above")],
        "bear",
        entry_price=100.0,
        stop_price=102.0,
    ) is None


def test_liquidity_target_uses_nearest_level_even_when_farther_level_has_better_rr() -> None:
    selected = select_opposing_liquidity_target(
        [(103.0, "nearest_high"), (110.0, "farther_high")],
        "bull",
        entry_price=100.0,
        stop_price=98.0,
    )

    assert selected is not None
    assert selected[0] == pytest.approx(103.0)
    assert selected[1] == "nearest_high"
    assert selected[2] == pytest.approx(1.5)
