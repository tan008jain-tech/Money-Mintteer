from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import pytest

from money_mintter.domain import Side
from money_mintter.config import Settings
from money_mintter.core.live_bot import LivePortfolioManager, LiveMarketBot, normalize_symbol
from money_mintter.strategy.ict.integration import ICTExecutionInstruction, ICTDeduplicationTracker



class FakeQuoteClient:
    def __init__(self, prices=None, *, age_seconds=0.0, quote_overrides=None):
        self.prices = prices or {}
        self.age_seconds = age_seconds
        self.quote_overrides = quote_overrides or {}

    def get_stock_latest_quote(self, request):
        timestamp = datetime.now(timezone.utc) - timedelta(seconds=self.age_seconds)
        quotes = {}
        for symbol in request.symbol_or_symbols:
            if symbol in self.quote_overrides:
                bid, ask = self.quote_overrides[symbol]
            else:
                mid = self.prices.get(symbol, 100.0)
                bid, ask = mid - 0.01, mid + 0.01
            quotes[symbol] = SimpleNamespace(
                timestamp=timestamp,
                bid_price=bid,
                ask_price=ask,
            )
        return quotes



class FakeExecutionTradingClient:
    """Minimal broker fake for terminal IOC entries and filled-quantity OCO protection."""

    def __init__(
        self,
        *,
        entry_status: str = "filled",
        filled_qty: str | None = None,
        filled_avg_price: str | None = None,
        protection_mode: str = "verified",
    ) -> None:
        self.entry_status = entry_status
        self.filled_qty = filled_qty
        self.filled_avg_price = filled_avg_price
        self.protection_mode = protection_mode
        self.requests = []
        self.orders = {}
        self.cancelled = []
        self.entry_count = 0
        self.oco_count = 0
        self.emergency_count = 0

    def get_asset(self, symbol):
        return SimpleNamespace(tradable=True, shortable=True, easy_to_borrow=True)

    def get_account(self):
        return SimpleNamespace(shorting_enabled=True)

    def submit_order(self, request):
        self.requests.append(request)
        order_class = getattr(request, "order_class", None)
        order_class_value = (
            order_class.value if hasattr(order_class, "value") else str(order_class or "")
        ).lower()
        client_order_id = str(getattr(request, "client_order_id", "") or "")

        if order_class_value == "oco":
            self.oco_count += 1
            order_id = f"oco-order-{self.oco_count}"
            group_id = f"oco-group-{self.oco_count}"
            if self.protection_mode == "reject":
                raise ValueError("Order rejected by broker: OCO not accepted")

            request_side = str(getattr(request.side, "value", request.side)).lower()
            child_side = request.side
            child_qty = float(request.qty)
            child_stop = float(request.stop_loss.stop_price)
            child_group_id = group_id
            child_role = "stop_loss"
            child_type = "stop"
            parent_role = "take_profit"
            parent_target = float(request.take_profit.limit_price)

            if self.protection_mode == "bad_child_side":
                child_side = "buy" if request_side == "sell" else "sell"
            elif self.protection_mode == "bad_child_qty":
                child_qty += 1.0
            elif self.protection_mode == "bad_group_id":
                child_group_id = f"{group_id}-mismatch"
            elif self.protection_mode == "bad_child_stop":
                child_stop += 0.01
            elif self.protection_mode == "bad_child_type":
                child_type = "limit"
            elif self.protection_mode == "bad_child_role":
                child_role = "take_profit"
            elif self.protection_mode == "bad_parent_role":
                parent_role = "stop_loss"
            elif self.protection_mode == "bad_parent_target":
                parent_target += 0.01

            legs = []
            if self.protection_mode != "unverified":
                legs = [
                    SimpleNamespace(
                        id=f"{order_id}-sl",
                        status="new",
                        group_id=child_group_id,
                        group_role=child_role,
                        symbol=request.symbol,
                        side=child_side,
                        type=child_type,
                        qty=str(child_qty),
                        stop_price=str(child_stop),
                        time_in_force=request.time_in_force,
                    )
                ]
            protection = SimpleNamespace(
                id=order_id,
                status="new",
                group_id=group_id,
                group_role=parent_role,
                symbol=request.symbol,
                side=request.side,
                type="limit",
                qty=str(request.qty),
                limit_price=str(parent_target),
                time_in_force=request.time_in_force,
                order_class="oco",
                legs=legs,
            )
            self.orders[order_id] = protection
            return protection

        if client_order_id.startswith("mm-ict-emergency-"):
            self.emergency_count += 1
            order_id = f"emergency-close-{self.emergency_count}"
            emergency = SimpleNamespace(
                id=order_id,
                status="accepted",
                filled_qty="0",
                order_class="simple",
                legs=None,
            )
            self.orders[order_id] = emergency
            return emergency

        self.entry_count += 1
        order_id = f"entry-order-{self.entry_count}"
        fill_qty = self.filled_qty
        if fill_qty is None:
            fill_qty = str(request.qty) if self.entry_status == "filled" else "0"
        avg_price = self.filled_avg_price
        if avg_price is None and float(fill_qty) > 0:
            avg_price = str(getattr(request, "limit_price", 100.0))
        entry = SimpleNamespace(
            id=order_id,
            status=self.entry_status,
            filled_qty=fill_qty,
            filled_avg_price=avg_price if float(fill_qty) > 0 else None,
            order_class="simple",
            legs=None,
        )
        self.orders[order_id] = entry
        return entry

    def get_order_by_id(self, order_id, filter=None):
        return self.orders[order_id]

    def cancel_order_by_id(self, order_id):
        self.cancelled.append(order_id)
        order = self.orders[order_id]
        order.status = "canceled"
        return order



def test_open_order_reconciliation_fails_closed_on_missing_symbol() -> None:
    logger = logging.getLogger("missing_open_order_symbol")
    client = SimpleNamespace(
        get_orders=lambda request: [
            SimpleNamespace(id="unknown-order", symbol=None)
        ]
    )
    pm = LivePortfolioManager(client, logger)

    with pytest.raises(RuntimeError, match="missing or invalid symbol"):
        pm.fetch_open_order_symbols()


def test_ict_instruction_capacity_block_recoverability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    logger = logging.getLogger("test")
    client = FakeExecutionTradingClient()
    pm = LivePortfolioManager(client, logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()

    inst = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=datetime.now(timezone.utc),
        timestamp_ns=1000000,
        zone_type="disp_fvg",
        score=4.0,
        zone_top=101.0,
        zone_bot=99.0,
        reason="ict_test",
        is_diagnostic=False,
    )

    tracker = ICTDeduplicationTracker()

    # Case 1: 5 positions locked -> capacity full (0 untraded slots) -> instruction blocked, not marked executed
    locked_full = {"S1", "S2", "S3", "S4", "S5"}
    sent_full = pm.submit_ict_instructions([inst], locked_full, 100000.0, settings, dedup_tracker=tracker)
    assert sent_full == 0
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)

    # Case 2: Slot opens up (4 positions locked) -> instruction is recoverable and successfully submitted
    locked_open = {"S1", "S2", "S3", "S4"}
    sent_open = pm.submit_ict_instructions([inst], locked_open, 100000.0, settings, dedup_tracker=tracker)
    assert sent_open == 1
    assert tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)

    # Case 3: Subsequent submission attempt is deduplicated (0 orders sent)
    sent_dup = pm.submit_ict_instructions([inst], locked_open, 100000.0, settings, dedup_tracker=tracker)
    assert sent_dup == 0


def test_run_cycle_uses_ict_exclusively_despite_legacy_strategy(monkeypatch: pytest.MonkeyPatch) -> None:
    from money_mintter.core.live_bot import LiveMarketBot, LivePortfolioManager, MarketScanner

    bot = LiveMarketBot.__new__(LiveMarketBot)
    bot.logger = logging.getLogger("test")
    bot.settings = Settings()
    bot.trading_client = type("FakeClient", (), {"fetch_account": lambda self: (100000.0, 100000.0), "fetch_positions": lambda self: [], "submit_order": lambda self, req: type("Ord", (), {"order_class": "bracket", "legs": [1, 2], "id": "123"})()})()
    bot.stock_client = type("StockClient", (), {})()
    bot.kill_switch = type("KillSwitch", (), {"tripped": False, "check_daily_loss": lambda *args: None})()
    bot.portfolio_manager = LivePortfolioManager(bot.trading_client, bot.logger)
    bot.global_universe = ["AAPL"]
    bot.latest_state = {}
    bot.processed_signals = set()
    bot.ict_dedup_tracker = ICTDeduplicationTracker()

    # Assign a legacy strategy attribute without use_legacy=True
    bot.strategy = object()

    ict_called = False
    legacy_called = False

    class MockScanner:
        last_scan_attempts = 1
        last_scan_errors = 0
        last_scan_connectivity_errors = 0
        def scan_universe(self, now_utc, locked_symbols, strategy=None, daily_pool=None, dedup_tracker=None, **kwargs):
            nonlocal ict_called, legacy_called
            if dedup_tracker is not None or strategy is None:
                ict_called = True
                return (), []
            else:
                legacy_called = True
                return [], []

    bot.scanner = MockScanner()
    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))
    monkeypatch.setattr(bot.portfolio_manager, "fetch_account_and_positions", lambda: (100000.0, 100000.0, 0.0, [], [], []))
    monkeypatch.setattr(bot.portfolio_manager, "fetch_open_order_symbols", lambda: set())
    monkeypatch.setattr(bot.portfolio_manager, "submit_ict_instructions", lambda *args, **kwargs: 0)

    now_utc = datetime(2026, 10, 18, 10, 10, 0, tzinfo=timezone.utc)
    bot.run_cycle(now_utc)

    assert ict_called, "Production run_cycle() must invoke ICT scanning path"
    assert not legacy_called, "Production run_cycle() must not invoke legacy strategy path even if self.strategy attribute exists"


def test_ict_ambiguous_submission_accepted() -> None:
    logger = logging.getLogger("test")
    client = FakeExecutionTradingClient()
    pm = LivePortfolioManager(client, logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    inst = ICTExecutionInstruction(
        symbol="AAPL", side=Side.BUY, entry_price=100.0, stop_price=98.0, target_price=105.0,
        risk_pts=2.0, timestamp=datetime.now(timezone.utc), timestamp_ns=1000, zone_type="disp_fvg",
        score=4.0, zone_top=101.0, zone_bot=99.0, reason="test"
    )

    sent = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker)
    assert sent == 1
    assert tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_ict_ambiguous_submission_explicit_rejection() -> None:
    logger = logging.getLogger("test")
    class RejectClient:
        def submit_order(self, req):
            raise ValueError("Order rejected by broker: insufficient funds")
    pm = LivePortfolioManager(RejectClient(), logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    inst = ICTExecutionInstruction(
        symbol="AAPL", side=Side.BUY, entry_price=100.0, stop_price=98.0, target_price=105.0,
        risk_pts=2.0, timestamp=datetime.now(timezone.utc), timestamp_ns=1000, zone_type="disp_fvg",
        score=4.0, zone_top=101.0, zone_bot=99.0, reason="test"
    )

    sent = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker)
    assert sent == 0
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_ict_ambiguous_submission_timeout_retains_pending() -> None:
    logger = logging.getLogger("test")
    class TimeoutClient:
        def submit_order(self, req):
            raise TimeoutError("Connection timed out")
    pm = LivePortfolioManager(TimeoutClient(), logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    inst = ICTExecutionInstruction(
        symbol="AAPL", side=Side.BUY, entry_price=100.0, stop_price=98.0, target_price=105.0,
        risk_pts=2.0, timestamp=datetime.now(timezone.utc), timestamp_ns=1000, zone_type="disp_fvg",
        score=4.0, zone_top=101.0, zone_bot=99.0, reason="test"
    )

    # Cycle 1: Timeout occurs -> retains pending and blocks further orders
    sent1 = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker)
    assert sent1 == 0
    assert tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)

    # Cycle 2: Even with no broker order visible yet, pending state is retained and blocks resubmission
    sent2 = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker, locked_normalized=set())
    assert sent2 == 0
    assert tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_ict_ambiguous_submission_reconciliation() -> None:
    logger = logging.getLogger("test")
    client = type("FakeClient", (), {})()
    pm = LivePortfolioManager(client, logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    # Simulate timeout placing symbol in pending
    tracker.mark_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)

    bot = LiveMarketBot.__new__(LiveMarketBot)
    bot.logger = logger
    bot.settings = settings
    bot.trading_client = client
    bot.portfolio_manager = pm
    bot.ict_dedup_tracker = tracker

    open_order_symbols = {"AAPL"}
    locked_normalized = {normalize_symbol("AAPL")} | open_order_symbols
    if bot.ict_dedup_tracker is not None:
        for p_sym in list(bot.ict_dedup_tracker.pending_symbols):
            if p_sym in locked_normalized:
                bot.ict_dedup_tracker.resolve_pending_to_executed_for_symbol(p_sym)

    assert not tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_ict_ambiguous_submission_generic_exception_retains_pending() -> None:
    logger = logging.getLogger("test")
    class GenericErrorClient:
        def submit_order(self, req):
            raise RuntimeError("Unexpected internal system error")
    pm = LivePortfolioManager(GenericErrorClient(), logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    inst = ICTExecutionInstruction(
        symbol="AAPL", side=Side.BUY, entry_price=100.0, stop_price=98.0, target_price=105.0,
        risk_pts=2.0, timestamp=datetime.now(timezone.utc), timestamp_ns=1000, zone_type="disp_fvg",
        score=4.0, zone_top=101.0, zone_bot=99.0, reason="test"
    )

    # Cycle 1: Generic unexpected exception occurs -> retains pending and blocks further submissions
    sent1 = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker)
    assert sent1 == 0
    assert tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)

    # Cycle 2: Pending state is retained, preventing resubmission
    sent2 = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker, locked_normalized=set())
    assert sent2 == 0
    assert tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_ict_ambiguous_submission_http_408_retains_pending() -> None:
    logger = logging.getLogger("test")
    from alpaca.common.exceptions import APIError
    class HTTP408Client:
        def submit_order(self, req):
            err = APIError("Request Timeout")
            err.status_code = 408
            raise err
    pm = LivePortfolioManager(HTTP408Client(), logger, stock_client=FakeQuoteClient({"AAPL": 100.0}))
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    inst = ICTExecutionInstruction(
        symbol="AAPL", side=Side.BUY, entry_price=100.0, stop_price=98.0, target_price=105.0,
        risk_pts=2.0, timestamp=datetime.now(timezone.utc), timestamp_ns=1000, zone_type="disp_fvg",
        score=4.0, zone_top=101.0, zone_bot=99.0, reason="test"
    )

    sent1 = pm.submit_ict_instructions([inst], set(), 100000.0, settings, dedup_tracker=tracker)
    assert sent1 == 0
    assert tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_market_scanner_ict_historical_lookback_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from money_mintter.core.live_bot import MarketScanner, HISTORY_DAYS
    from money_mintter.strategy import Candle

    logger = logging.getLogger("test")

    class FakeStockClient:
        def get_stock_bars(self, req):
            return type("Resp", (), {"data": {}, "next_page_token": None})()

    stock_client = FakeStockClient()
    scanner = MarketScanner(["AAPL"], stock_client, logger)

    now_utc = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)

    recent_ts = now_utc - timedelta(minutes=4)
    cached_candles = [
        Candle(timestamp=recent_ts - timedelta(minutes=i), open=100.0, high=101.0, low=99.0, close=100.0, volume=1000.0, symbol="AAPL")
        for i in range(5)
    ]
    scanner._candle_cache["AAPL"] = cached_candles

    mock_candidate = type("Candidate", (), {"symbol": "AAPL"})()
    monkeypatch.setattr("money_mintter.core.live_bot.select_layer4_candidates", lambda pool, bars, max_candidates, **kwargs: [mock_candidate])

    class CaptureStop(BaseException):
        pass

    captured_start = None
    captured_end = None
    def mock_fetch_ict(client, symbol, start_dt, end_dt, feed="sip", **kwargs):
        nonlocal captured_start, captured_end
        captured_start = start_dt
        captured_end = end_dt
        raise CaptureStop("Captured arguments successfully")

    monkeypatch.setattr("money_mintter.core.live_bot.fetch_ict_market_data", mock_fetch_ict)
    monkeypatch.setattr(MarketScanner, "is_session_open", lambda sym, now: (True, "Open"))

    with pytest.raises(CaptureStop):
        scanner.scan_universe(now_utc=now_utc, locked_symbols=set(), strategy=None)

    expected_start = now_utc - timedelta(days=HISTORY_DAYS)
    assert captured_start == expected_start, f"Expected start_dt {expected_start}, got {captured_start}"
    assert captured_start != recent_ts - timedelta(minutes=15)
    assert captured_end == now_utc


@pytest.mark.parametrize(
    ("bar_age_minutes", "expected_symbols"),
    [(1, ["AAPL"]), (2, [])],
)
def test_scanner_filters_stale_bars_before_layer4(
    monkeypatch: pytest.MonkeyPatch,
    bar_age_minutes: int,
    expected_symbols: list[str],
) -> None:
    from money_mintter.core.live_bot import MarketScanner

    now_utc = datetime(2026, 10, 18, 12, 0, 20, tzinfo=timezone.utc)
    raw_bar = SimpleNamespace(
        timestamp=now_utc - timedelta(minutes=bar_age_minutes),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10_000.0,
    )

    class StockClient:
        def get_stock_bars(self, request):
            return SimpleNamespace(data={"AAPL": [raw_bar]}, next_page_token=None)

    scanner = MarketScanner(["AAPL"], StockClient(), logging.getLogger("layer4_freshness"))
    selector_inputs: list[list[str]] = []

    def selector_spy(pool, bars, max_candidates=8, **kwargs):
        selector_inputs.append(list(bars))
        return []

    monkeypatch.setattr("money_mintter.core.live_bot.select_layer4_candidates", selector_spy)
    monkeypatch.setattr(
        MarketScanner,
        "is_session_open",
        staticmethod(lambda symbol, now: (True, "Open")),
    )

    instructions, _ = scanner.scan_universe(now_utc, set(), strategy=None)

    assert instructions == ()
    assert selector_inputs == [expected_symbols]
    assert scanner.last_l4_selected == 0






def test_scanner_excludes_malformed_symbol_bars_without_aborting_other_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_mintter.core.live_bot import MarketScanner

    now_utc = datetime(2026, 10, 18, 12, 0, 20, tzinfo=timezone.utc)
    valid_bar = SimpleNamespace(
        timestamp=now_utc - timedelta(minutes=1),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10_000.0,
    )
    malformed_bar = SimpleNamespace(
        timestamp=now_utc - timedelta(minutes=1),
        open=float("nan"),
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10_000.0,
    )

    class StockClient:
        def get_stock_bars(self, request):
            return SimpleNamespace(
                data={"AAPL": [malformed_bar], "MSFT": [valid_bar]},
                next_page_token=None,
            )

    scanner = MarketScanner(
        ["AAPL", "MSFT"], StockClient(), logging.getLogger("malformed_bar_isolation")
    )
    selector_inputs: list[list[str]] = []

    def selector_spy(pool, bars, max_candidates=8, **kwargs):
        selector_inputs.append(list(bars))
        return []

    monkeypatch.setattr("money_mintter.core.live_bot.select_layer4_candidates", selector_spy)
    monkeypatch.setattr(
        MarketScanner,
        "is_session_open",
        staticmethod(lambda symbol, now: (True, "Open")),
    )

    instructions, _ = scanner.scan_universe(now_utc, set(), strategy=None)

    assert instructions == ()
    assert selector_inputs == [["MSFT"]]
    assert scanner.last_scan_attempts == 2
    assert scanner.last_scan_errors == 1


def _execution_instruction(
    symbol: str,
    *,
    side: Side = Side.BUY,
    entry: float = 100.0,
    stop: float = 98.0,
    target: float = 105.0,
    timestamp_ns: int = 1000,
    score: float = 4.0,
    layer4_score: float = 0.0,
    zone_top: float = 101.0,
    zone_bot: float = 99.0,
) -> ICTExecutionInstruction:
    return ICTExecutionInstruction(
        symbol=symbol,
        side=side,
        entry_price=entry,
        stop_price=stop,
        target_price=target,
        risk_pts=abs(entry - stop),
        timestamp=datetime.now(timezone.utc),
        timestamp_ns=timestamp_ns,
        zone_type="disp_fvg",
        score=score,
        zone_top=zone_top,
        zone_bot=zone_bot,
        reason="phase2c_test",
        layer4_score=layer4_score,
    )



def test_ict_position_notional_respects_stricter_configured_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_POSITION_PCT", "20")
    monkeypatch.setenv("MAX_SINGLE_POSITION_PCT", "90")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    logger = logging.getLogger("ict_position_cap")
    submitted: list[object] = []

    class RecordingBroker(FakeExecutionTradingClient):
        def submit_order(self, request):
            order_class = getattr(request, "order_class", None)
            order_class_value = (
                order_class.value if hasattr(order_class, "value") else str(order_class or "")
            ).lower()
            if order_class_value != "oco" and not str(getattr(request, "client_order_id", "")).startswith("mm-ict-emergency-"):
                submitted.append(request)
            return super().submit_order(request)

    equity = 100_000.0
    manager = LivePortfolioManager(
        RecordingBroker(),
        logger,
        stock_client=FakeQuoteClient({"AAPL": 100.0}),
    )
    settings = Settings()
    instruction = _execution_instruction(
        "AAPL",
        entry=100.0,
        stop=98.0,
        target=105.0,
    )

    sent = manager.submit_ict_instructions(
        [instruction],
        locked_symbols=set(),
        account_equity=equity,
        settings=settings,
        buying_power=equity,
    )

    assert sent == 1
    assert len(submitted) == 1
    # The 20% general cap is stricter than the 90% single-position cap.
    assert submitted[0].qty * 100.01 <= equity * 0.20


@pytest.mark.parametrize(
    ("b1_age_minutes", "b5_age_minutes", "expected_instruction_count"),
    [
        (1, 5, 1),   # latest completed 1m and 5m bars
        (2, 5, 0),   # 1m stream is stale even though 5m is fresh
        (1, 10, 0),  # 5m stream is stale even though 1m is fresh
    ],
)

def test_scanner_uses_timeframe_specific_ict_freshness_gates(
    monkeypatch: pytest.MonkeyPatch,
    b1_age_minutes: int,
    b5_age_minutes: int,
    expected_instruction_count: int,
) -> None:
    from money_mintter.core.live_bot import MarketScanner

    now_utc = datetime(2026, 10, 18, 12, 5, 20, tzinfo=timezone.utc)
    fresh_l1_bar = SimpleNamespace(
        timestamp=now_utc - timedelta(minutes=1),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10_000.0,
    )

    class StockClient:
        def get_stock_bars(self, request):
            return SimpleNamespace(data={"AAPL": [fresh_l1_bar]}, next_page_token=None)

    scanner = MarketScanner(
        ["AAPL"], StockClient(), logging.getLogger("timeframe_specific_ict_freshness")
    )
    candidate = SimpleNamespace(symbol="AAPL")
    monkeypatch.setattr(
        "money_mintter.core.live_bot.select_layer4_candidates",
        lambda pool, bars, max_candidates=8, **kwargs: [candidate],
    )
    monkeypatch.setattr(
        MarketScanner,
        "is_session_open",
        staticmethod(lambda symbol, now: (True, "Open")),
    )
    monkeypatch.setattr(
        "money_mintter.core.live_bot.fetch_ict_market_data",
        lambda *args, **kwargs: SimpleNamespace(
            b1_success=True, b5_success=True, higher_timeframes_success=True, error_message=None
        ),
    )

    b1_ns = int(
        (now_utc - timedelta(minutes=b1_age_minutes)).timestamp() * 1_000_000_000
    )
    b5_ns = int(
        (now_utc - timedelta(minutes=b5_age_minutes)).timestamp() * 1_000_000_000
    )
    adapter_result = SimpleNamespace(
        b1=({"time_ns": b1_ns},),
        b5=({"time_ns": b5_ns},),
        b15=(),
        b15_coverage=(),
    )
    monkeypatch.setattr(
        "money_mintter.core.live_bot.generate_production_ict_signals",
        lambda *args, **kwargs: (
            adapter_result,
            (_execution_instruction("AAPL"),),
        ),
    )

    instructions, _ = scanner.scan_universe(now_utc, set(), strategy=None)

    assert len(instructions) == expected_instruction_count
    assert scanner.ict_attempts == 1
    assert scanner.ict_acquisition_successes == 1
    assert scanner.ict_evaluation_successes == expected_instruction_count
    assert scanner.ict_instructions == expected_instruction_count

def test_pending_orders_consume_capacity_and_duplicate_symbols_are_filtered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    logger = logging.getLogger("phase2c_capacity")
    submitted: list[str] = []

    class RecordingBroker(FakeExecutionTradingClient):
        def submit_order(self, req):
            order_class = getattr(req, "order_class", None)
            order_class_value = (
                order_class.value if hasattr(order_class, "value") else str(order_class or "")
            ).lower()
            if order_class_value != "oco" and not str(getattr(req, "client_order_id", "")).startswith("mm-ict-emergency-"):
                submitted.append(req.symbol)
            return super().submit_order(req)

    pm = LivePortfolioManager(
        RecordingBroker(),
        logger,
        stock_client=FakeQuoteClient({
            "AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0,
            "EXPENSIVE": 1_000.0, "VALID": 100.0,
        }),
    )
    settings = Settings()
    tracker = ICTDeduplicationTracker()

    first_aapl = _execution_instruction("AAPL", timestamp_ns=1, zone_top=101.0, zone_bot=99.0)
    duplicate_aapl = _execution_instruction("AAPL", timestamp_ns=2, zone_top=102.0, zone_bot=100.0)
    msft = _execution_instruction("MSFT", timestamp_ns=3)
    nvda = _execution_instruction("NVDA", timestamp_ns=4)

    sent = pm.submit_ict_instructions(
        [first_aapl, duplicate_aapl, msft, nvda],
        locked_symbols={"HELD_POSITION"},
        account_equity=100_000.0,
        settings=settings,
        dedup_tracker=tracker,
        locked_normalized={"HELD_POSITION", "OPEN_ORDER_1", "OPEN_ORDER_2"},
        buying_power=100_000.0,
    )

    # One position + two different-symbol open orders occupy three slots.
    # Only two slots remain, and the second AAPL instruction cannot use another slot.
    assert sent == 2
    assert submitted == ["AAPL", "MSFT"]
    # The newest eligible AAPL setup is used; cross-symbol scanner order stays unchanged.
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert tracker.is_executed("AAPL", "bull", "disp_fvg", 102.0, 100.0)
    assert tracker.is_executed("MSFT", "bull", "disp_fvg", 101.0, 99.0)


def test_open_slots_prioritize_ict_confluence_then_layer4_score() -> None:
    submitted_symbols: list[str] = []

    class RecordingBroker(FakeExecutionTradingClient):
        def submit_order(self, request):
            order_class = getattr(request, "order_class", None)
            order_class_value = (
                order_class.value if hasattr(order_class, "value") else str(order_class or "")
            ).lower()
            client_order_id = str(getattr(request, "client_order_id", "") or "")
            if order_class_value != "oco" and not client_order_id.startswith("mm-ict-emergency-"):
                submitted_symbols.append(request.symbol)
            return super().submit_order(request)

    manager = LivePortfolioManager(
        RecordingBroker(),
        logging.getLogger("ict_cross_symbol_priority"),
        stock_client=FakeQuoteClient({"AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0}),
    )
    settings = Settings(max_open_positions=1)
    instructions = [
        _execution_instruction("AAPL", score=4.0, layer4_score=0.99, timestamp_ns=1),
        _execution_instruction("MSFT", score=7.0, layer4_score=0.60, timestamp_ns=2),
        _execution_instruction("NVDA", score=7.0, layer4_score=0.85, timestamp_ns=3),
    ]

    sent = manager.submit_ict_instructions(
        instructions,
        locked_symbols=set(),
        account_equity=100_000.0,
        settings=settings,
    )

    assert sent == 1
    # ICT confluence wins first; Layer 4 score breaks the tie between MSFT and NVDA.
    assert submitted_symbols == ["NVDA"]


def test_risk_or_capital_rejection_backfills_next_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_OPEN_POSITIONS", "1")
    monkeypatch.setenv("MAX_PORTFOLIO_RISK_PCT", "3")
    logger = logging.getLogger("phase2c_backfill")
    submitted: list[str] = []

    class RecordingBroker(FakeExecutionTradingClient):
        def submit_order(self, req):
            order_class = getattr(req, "order_class", None)
            order_class_value = (
                order_class.value if hasattr(order_class, "value") else str(order_class or "")
            ).lower()
            if order_class_value != "oco" and not str(getattr(req, "client_order_id", "")).startswith("mm-ict-emergency-"):
                submitted.append(req.symbol)
            return super().submit_order(req)

    pm = LivePortfolioManager(
        RecordingBroker(),
        logger,
        stock_client=FakeQuoteClient({
            "AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0,
            "EXPENSIVE": 1_000.0, "VALID": 100.0,
        }),
    )
    settings = Settings()
    assert settings.max_open_positions == 1

    too_expensive = _execution_instruction("EXPENSIVE", entry=1_000.0, stop=980.0, target=1_050.0)
    valid = _execution_instruction("VALID", entry=100.0, stop=98.0, target=105.0, timestamp_ns=2)

    sent = pm.submit_ict_instructions(
        [too_expensive, valid],
        locked_symbols=set(),
        account_equity=100_000.0,
        settings=settings,
        open_exposure=99_500.0,
        buying_power=500.0,
    )

    # EXPENSIVE cannot fit the available $500 allocation. It must not consume the
    # only slot; VALID is evaluated and submitted instead.
    assert sent == 1
    assert submitted == ["VALID"]


def test_max_open_positions_setting_is_enforced_against_positions_and_orders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_OPEN_POSITIONS", "2")
    logger = logging.getLogger("phase2c_capacity_config")
    submitted: list[str] = []

    class RecordingBroker(FakeExecutionTradingClient):
        def submit_order(self, req):
            order_class = getattr(req, "order_class", None)
            order_class_value = (
                order_class.value if hasattr(order_class, "value") else str(order_class or "")
            ).lower()
            if order_class_value != "oco":
                submitted.append(req.symbol)
            return super().submit_order(req)

    pm = LivePortfolioManager(
        RecordingBroker(),
        logger,
        stock_client=FakeQuoteClient({
            "AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0,
            "EXPENSIVE": 1_000.0, "VALID": 100.0,
        }),
    )
    settings = Settings()
    assert settings.max_open_positions == 2

    sent = pm.submit_ict_instructions(
        [_execution_instruction("AAPL")],
        locked_symbols={"POSITION_1"},
        account_equity=100_000.0,
        settings=settings,
        locked_normalized={"POSITION_1", "OPEN_ORDER_1"},
    )

    assert sent == 0
    assert submitted == []


@pytest.mark.parametrize(
    ("stop", "expected_orders"),
    [
        (341.90, 0),  # Reproduces the rejected AVGO stop from the Dec 3 session.
        (342.03, 0),  # Exactly at the ask is still inside the required one-cent buffer.
        (342.04, 1),  # One cent above the fresh ask passes the quote-side preflight.
    ],
)
def test_short_bracket_stop_respects_alpaca_market_price_buffer(
    stop: float,
    expected_orders: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("short_bracket_stop_price_buffer")
    submitted = []

    class Broker(FakeExecutionTradingClient):
        def submit_order(self, request):
            submitted.append(request)
            return super().submit_order(request)

    pm = LivePortfolioManager(
        Broker(),
        logger,
        stock_client=FakeQuoteClient(
            {"AVGO": 340.0},
            quote_overrides={"AVGO": (340.00, 342.03)},
        ),
    )
    instruction = _execution_instruction(
        "AVGO",
        side=Side.SELL,
        entry=338.03,
        stop=stop,
        target=333.77,
    )

    with caplog.at_level(logging.INFO):
        sent = pm.submit_ict_instructions(
            [instruction],
            locked_symbols=set(),
            account_equity=100_000.0,
            settings=Settings(),
        )

    assert sent == expected_orders
    assert len(submitted) == expected_orders * 2
    if expected_orders == 0:
        assert "REJECTED_SHORT_STOP_PRICE_DISTANCE" in caplog.text
    else:
        assert submitted[0].limit_price == pytest.approx(340.00)
        assert submitted[1].order_class.value == "oco"
        assert submitted[1].stop_loss.stop_price == pytest.approx(342.04)


def test_execution_preflight_rejects_stale_quote() -> None:
    logger = logging.getLogger("phase2c_stale_quote")
    submitted: list[str] = []

    class Broker:
        def submit_order(self, req):
            submitted.append(req.symbol)
            return type("Order", (), {"order_class": "bracket", "legs": [1, 2], "id": "stale"})()

    tracker = ICTDeduplicationTracker()
    pm = LivePortfolioManager(
        Broker(),
        logger,
        stock_client=FakeQuoteClient({"AAPL": 100.0}, age_seconds=30.0),
    )
    inst = _execution_instruction("AAPL")

    sent = pm.submit_ict_instructions([inst], set(), 100_000.0, Settings(), dedup_tracker=tracker)

    assert sent == 0
    assert submitted == []
    assert not tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_execution_preflight_rechecks_reward_risk_at_executable_ask() -> None:
    logger = logging.getLogger("phase2c_quote_rr")
    submitted: list[str] = []

    class Broker:
        def submit_order(self, req):
            submitted.append(req.symbol)
            return type("Order", (), {"order_class": "bracket", "legs": [1, 2], "id": "rr"})()

    # Signal R/R is 1.10 at 100.00. A valid but higher ask at 100.50
    # reduces executable R/R below 1.10 and must be rejected.
    pm = LivePortfolioManager(
        Broker(),
        logger,
        stock_client=FakeQuoteClient(
            {"AAPL": 100.0},
            quote_overrides={"AAPL": (100.49, 100.50)},
        ),
    )
    inst = _execution_instruction("AAPL", entry=100.0, stop=99.0, target=101.1)

    sent = pm.submit_ict_instructions([inst], set(), 100_000.0, Settings())

    assert sent == 0
    assert submitted == []



def test_ict_execution_rejects_target_profit_below_commission_gate() -> None:
    logger = logging.getLogger("ict_commission_cost_gate")
    submitted: list[str] = []

    class Broker:
        def submit_order(self, request):
            submitted.append(request.symbol)
            return type(
                "Order",
                (),
                {"order_class": "bracket", "legs": [1, 2], "id": "cost-gate"},
            )()

    pm = LivePortfolioManager(
        Broker(),
        logger,
        stock_client=FakeQuoteClient({"AAPL": 10.0}),
    )
    settings = Settings()
    instruction = _execution_instruction(
        "AAPL",
        entry=10.0,
        stop=9.51,
        target=10.57,
    )

    sent = pm.submit_ict_instructions([instruction], set(), 100.0, settings)

    assert sent == 0
    assert submitted == []
    assert pm.last_submit_failures == 0


def test_execution_preflight_fails_closed_without_quote_client() -> None:
    logger = logging.getLogger("phase2c_missing_quote")
    submitted: list[str] = []

    class Broker:
        def submit_order(self, req):
            submitted.append(req.symbol)
            return type("Order", (), {"order_class": "bracket", "legs": [1, 2], "id": "missing"})()

    pm = LivePortfolioManager(Broker(), logger)
    sent = pm.submit_ict_instructions([_execution_instruction("AAPL")], set(), 100_000.0, Settings())

    assert sent == 0
    assert submitted == []



def test_executable_quote_is_side_aware_and_uses_configured_feed() -> None:
    logger = logging.getLogger("phase2c_side_aware_quote")
    pm = LivePortfolioManager(
        object(),
        logger,
        stock_client=FakeQuoteClient({"AAPL": 100.0}),
    )
    settings = Settings()

    buy_price = pm._get_executable_price("AAPL", Side.BUY, 100.0, settings)
    sell_price = pm._get_executable_price("AAPL", Side.SELL, 100.0, settings)

    assert buy_price == pytest.approx(100.01)
    assert sell_price == pytest.approx(99.99)


def test_execution_preflight_rejects_excessive_quote_deviation() -> None:
    logger = logging.getLogger("phase2c_quote_deviation")
    submitted: list[str] = []

    class Broker:
        def submit_order(self, req):
            submitted.append(req.symbol)
            return type("Order", (), {"order_class": "bracket", "legs": [1, 2], "id": "deviation"})()

    pm = LivePortfolioManager(
        Broker(),
        logger,
        stock_client=FakeQuoteClient(
            {"AAPL": 100.0},
            quote_overrides={"AAPL": (101.00, 101.02)},
        ),
    )
    sent = pm.submit_ict_instructions([_execution_instruction("AAPL")], set(), 100_000.0, Settings())

    assert sent == 0
    assert submitted == []


def test_scanner_defers_ict_until_first_regular_session_five_minute_bar_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_mintter.core.live_bot import MarketScanner

    now_utc = datetime(2026, 11, 23, 14, 34, 20, tzinfo=timezone.utc)
    fresh_l1_bar = SimpleNamespace(
        timestamp=datetime(2026, 11, 23, 14, 33, 0, tzinfo=timezone.utc),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10_000.0,
    )

    class StockClient:
        def __init__(self):
            self.calls = 0

        def get_stock_bars(self, request):
            self.calls += 1
            return SimpleNamespace(data={"AAPL": [fresh_l1_bar]}, next_page_token=None)

    stock_client = StockClient()
    scanner = MarketScanner(
        ["AAPL"], stock_client, logging.getLogger("ict_opening_warmup")
    )
    candidate = SimpleNamespace(symbol="AAPL")
    monkeypatch.setattr(
        "money_mintter.core.live_bot.select_layer4_candidates",
        lambda pool, bars, max_candidates=8, **kwargs: [candidate],
    )
    monkeypatch.setattr(
        "money_mintter.core.live_bot.fetch_ict_market_data",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("ICT acquisition must be deferred before 09:35 ET")
        ),
    )

    instructions, dashboard = scanner.scan_universe(now_utc, set(), strategy=None)

    assert instructions == ()
    assert dashboard == []
    assert stock_client.calls == 1  # Layer 4 only; no dedicated ICT acquisition
    assert scanner.last_l4_selected == 1
    assert scanner.ict_attempts == 0
    assert scanner.ict_deferred == 1
    assert scanner.ict_acquisition_successes == 0
    assert scanner.ict_evaluation_successes == 0
    assert scanner.ict_errors == 0


def test_scanner_resumes_ict_acquisition_at_or_after_first_five_minute_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_mintter.core.live_bot import MarketScanner

    now_utc = datetime(2026, 11, 23, 14, 35, 20, tzinfo=timezone.utc)
    fresh_l1_bar = SimpleNamespace(
        timestamp=datetime(2026, 11, 23, 14, 34, 0, tzinfo=timezone.utc),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10_000.0,
    )

    class StockClient:
        def get_stock_bars(self, request):
            return SimpleNamespace(data={"AAPL": [fresh_l1_bar]}, next_page_token=None)

    scanner = MarketScanner(
        ["AAPL"], StockClient(), logging.getLogger("ict_after_opening_warmup")
    )
    candidate = SimpleNamespace(symbol="AAPL", score=0.73)
    monkeypatch.setattr(
        "money_mintter.core.live_bot.select_layer4_candidates",
        lambda pool, bars, max_candidates=8, **kwargs: [candidate],
    )

    acquisition_calls = []

    def fetch_ict(*args, **kwargs):
        acquisition_calls.append((args, kwargs))
        return SimpleNamespace(
            b1_success=True,
            b5_success=True,
            higher_timeframes_success=True,
            error_message=None,
        )

    monkeypatch.setattr(
        "money_mintter.core.live_bot.fetch_ict_market_data", fetch_ict
    )

    b1_ns = int(datetime(2026, 11, 23, 14, 34, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
    b5_ns = int(datetime(2026, 11, 23, 14, 30, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
    adapter_result = SimpleNamespace(
        b1=({"time_ns": b1_ns},),
        b5=({"time_ns": b5_ns},),
        b15=(),
        b15_coverage=(),
    )
    instruction = _execution_instruction("AAPL")
    generation_kwargs = []
    monkeypatch.setattr(
        "money_mintter.core.live_bot.generate_production_ict_signals",
        lambda *args, **kwargs: (
            generation_kwargs.append(kwargs) or (adapter_result, (instruction,))
        ),
    )

    instructions, _ = scanner.scan_universe(now_utc, set(), strategy=None)

    assert instructions == (instruction,)
    assert generation_kwargs[0]["layer4_score"] == pytest.approx(0.73)
    assert len(acquisition_calls) == 1
    assert scanner.ict_attempts == 1
    assert scanner.ict_deferred == 0
    assert scanner.ict_acquisition_successes == 1
    assert scanner.ict_evaluation_successes == 1
    assert scanner.ict_errors == 0



def test_ict_signal_score_floor_rejects_weak_setup_before_quote_request() -> None:
    now = datetime.now(timezone.utc)

    class CountingQuoteClient(FakeQuoteClient):
        def __init__(self):
            super().__init__({"AAPL": 100.0}, age_seconds=999.0)
            self.calls = 0

        def get_stock_latest_quote(self, request):
            self.calls += 1
            return super().get_stock_latest_quote(request)

    quote_client = CountingQuoteClient()
    manager = LivePortfolioManager(
        SimpleNamespace(),
        logging.getLogger("ict_score_floor_test"),
        stock_client=quote_client,
    )
    settings = Settings()

    weak = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=104.0,
        risk_pts=2.0,
        timestamp=now - timedelta(seconds=10),
        timestamp_ns=1,
        zone_type="disp_fvg",
        score=3.0,
        zone_top=101.0,
        zone_bot=99.0,
        reason="weak test signal",
    )
    sent_weak = manager.submit_ict_instructions(
        [weak],
        set(),
        100_000.0,
        settings,
        execution_time_utc=now,
    )
    assert sent_weak == 0
    assert quote_client.calls == 0

    strong = ICTExecutionInstruction(
        symbol="MSFT",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=104.0,
        risk_pts=2.0,
        timestamp=now - timedelta(seconds=10),
        timestamp_ns=2,
        zone_type="disp_fvg",
        score=4.0,
        zone_top=101.0,
        zone_bot=99.0,
        reason="strong test signal",
    )
    sent_strong = manager.submit_ict_instructions(
        [strong],
        set(),
        100_000.0,
        settings,
        execution_time_utc=now,
    )
    # Score 4 passes the score gate and proceeds to quote validation. The
    # deliberately stale quote then fails closed, so no order is submitted.
    assert sent_strong == 0
    assert quote_client.calls == 1



def test_ict_marketable_limit_ioc_partial_fill_gets_oco_for_actual_quantity() -> None:
    from alpaca.trading.requests import LimitOrderRequest
    from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce

    client = FakeExecutionTradingClient(
        entry_status="canceled",
        filled_qty="2",
        filled_avg_price="100.00",
    )
    pm = LivePortfolioManager(
        client,
        logging.getLogger("ict_partial_fill_oco"),
        stock_client=FakeQuoteClient({"AAPL": 100.0}),
    )
    inst = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=datetime.now(timezone.utc),
        timestamp_ns=9001,
        zone_type="disp_fvg",
        score=4.0,
        zone_top=101.0,
        zone_bot=99.0,
        reason="partial fill test",
    )

    sent = pm.submit_ict_instructions([inst], set(), 100_000.0, Settings())

    assert sent == 1
    assert len(client.requests) == 2
    entry_request, protection_request = client.requests
    assert isinstance(entry_request, LimitOrderRequest)
    assert entry_request.side is OrderSide.BUY
    assert entry_request.time_in_force is TimeInForce.IOC
    assert entry_request.limit_price == pytest.approx(100.01)
    assert protection_request.order_class is OrderClass.OCO
    assert protection_request.time_in_force is TimeInForce.DAY
    assert protection_request.side is OrderSide.SELL
    assert float(protection_request.qty) == pytest.approx(2.0)
    assert protection_request.take_profit.limit_price == pytest.approx(105.0)
    assert protection_request.stop_loss.stop_price == pytest.approx(98.0)


@pytest.mark.parametrize(
    "protection_mode",
    [
        "unverified",
        "bad_child_side",
        "bad_child_qty",
        "bad_group_id",
        "bad_child_stop",
        "bad_child_type",
        "bad_child_role",
        "bad_parent_role",
        "bad_parent_target",
    ],
)
def test_ict_oco_response_must_match_parent_and_child_protection(
    protection_mode: str,
) -> None:
    unprotected_reasons: list[str] = []
    client = FakeExecutionTradingClient(
        entry_status="filled",
        protection_mode=protection_mode,
    )
    manager = LivePortfolioManager(
        client,
        logging.getLogger(f"ict_oco_mismatch_{protection_mode}"),
        stock_client=FakeQuoteClient({"AAPL": 100.0}),
    )
    manager.on_unprotected = unprotected_reasons.append

    instruction = _execution_instruction("AAPL", score=5.0)
    sent = manager.submit_ict_instructions(
        [instruction],
        locked_symbols=set(),
        account_equity=100_000.0,
        settings=Settings(),
    )

    assert sent == 0
    assert manager.last_submit_failures == 1
    assert len(client.requests) == 2
    assert unprotected_reasons


def test_ict_ioc_zero_fill_does_not_consume_slot_or_submit_exits() -> None:
    client = FakeExecutionTradingClient(entry_status="canceled", filled_qty="0")
    tracker = ICTDeduplicationTracker()
    pm = LivePortfolioManager(
        client,
        logging.getLogger("ict_ioc_no_fill"),
        stock_client=FakeQuoteClient({"AAPL": 100.0}),
    )
    inst = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=datetime.now(timezone.utc),
        timestamp_ns=9002,
        zone_type="disp_fvg",
        score=4.0,
        zone_top=101.0,
        zone_bot=99.0,
        reason="no fill test",
    )

    sent = pm.submit_ict_instructions(
        [inst],
        set(),
        100_000.0,
        Settings(),
        dedup_tracker=tracker,
    )

    assert sent == 0
    assert len(client.requests) == 1
    assert not tracker.is_pending("AAPL", "bull", "disp_fvg", 101.0, 99.0)
    assert not tracker.is_executed("AAPL", "bull", "disp_fvg", 101.0, 99.0)


def test_ict_oco_rejection_triggers_emergency_flatten_for_filled_quantity() -> None:
    from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest

    client = FakeExecutionTradingClient(protection_mode="reject")
    unprotected_reasons = []
    pm = LivePortfolioManager(
        client,
        logging.getLogger("ict_oco_rejection"),
        stock_client=FakeQuoteClient({"AAPL": 100.0}),
    )
    pm.on_unprotected = unprotected_reasons.append
    inst = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=datetime.now(timezone.utc),
        timestamp_ns=9003,
        zone_type="disp_fvg",
        score=4.0,
        zone_top=101.0,
        zone_bot=99.0,
        reason="OCO rejection test",
    )

    sent = pm.submit_ict_instructions([inst], set(), 100_000.0, Settings())

    assert sent == 0
    assert len(client.requests) == 3
    assert isinstance(client.requests[0], LimitOrderRequest)
    assert isinstance(client.requests[1], LimitOrderRequest)
    assert isinstance(client.requests[2], MarketOrderRequest)
    assert float(client.requests[2].qty) == pytest.approx(float(client.requests[0].qty))
    assert unprotected_reasons


@pytest.mark.parametrize("mode,expected_quotes", [("paper", 1), ("live", 0)])
def test_only_live_pauses_after_three_realized_gross_losses(tmp_path, mode, expected_quotes):
    from money_mintter.core.order_journal import OrderLifecycleJournal

    now = datetime.now(timezone.utc)
    journal = OrderLifecycleJournal(tmp_path / "loss-streak.jsonl")
    for index, closed_at in enumerate(
        [now - timedelta(minutes=20), now - timedelta(minutes=10), now - timedelta(minutes=2)]
    ):
        entry_id = f"entry-{index}"
        exit_id = f"exit-{index}"
        client_id = f"mm-ict-loss-{index}"
        journal.append(
            "entry_intent",
            client_order_id=client_id,
            estimated_round_trip_cost_per_share_usd=0.05,
            strategy="ict_v106",
        )
        journal.append(
            "entry_order_finalized",
            client_order_id=client_id,
            entry_order={
                "order_id": entry_id,
                "client_order_id": client_id,
                "symbol": f"LOS{index}",
                "side": "buy",
                "order_type": "limit",
                "time_in_force": "ioc",
                "status": "filled",
                "qty": "1",
                "filled_qty": "1",
                "order_role": "entry",
            },
        )
        journal.append(
            "protective_order_submitted",
            client_order_id=f"mm-ict-oco-loss-{index}",
            entry_order={
                "order_id": entry_id,
                "client_order_id": client_id,
                "symbol": f"LOS{index}",
                "side": "buy",
                "time_in_force": "ioc",
                "status": "filled",
                "qty": "1",
                "filled_qty": "1",
                "order_role": "entry",
            },
            protective_order={
                "order_id": f"oco-{index}",
                "client_order_id": f"mm-ict-oco-loss-{index}",
                "time_in_force": "day",
            },
            child_orders=[{
                "order_id": exit_id,
                "symbol": f"LOS{index}",
                "side": "sell",
                "order_type": "stop",
                "order_role": "stop_loss",
                "time_in_force": "day",
                "qty": "1",
                "filled_qty": "1",
            }],
        )
        journal.append(
            "fill",
            fill_id=f"entry-fill-{index}",
            order_id=entry_id,
            symbol=f"LOS{index}",
            side="buy",
            qty="1",
            price="100",
            transaction_time=(closed_at - timedelta(minutes=1)).isoformat(),
        )
        journal.append(
            "fill",
            fill_id=f"exit-fill-{index}",
            order_id=exit_id,
            symbol=f"LOS{index}",
            side="sell",
            qty="1",
            price="99",
            transaction_time=closed_at.isoformat(),
        )

    class QuoteClient:
        calls = 0

        def get_stock_latest_quote(self, request):
            self.calls += 1
            return {}

    class Broker:
        def submit_order(self, request):
            raise AssertionError("cooldown must reject before broker submission")

    manager = LivePortfolioManager(
        Broker(),
        logging.getLogger("ict_loss_streak_cooldown"),
        stock_client=QuoteClient(),
        order_journal=journal,
    )
    instruction = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=now,
        timestamp_ns=1,
        zone_type="disp_fvg",
        score=4,
        zone_top=101.0,
        zone_bot=99.0,
        reason="loss streak cooldown test",
    )

    sent = manager.submit_ict_instructions(
        [instruction],
        set(),
        100_000.0,
        Settings(trading_mode=mode, max_consecutive_losses=3, loss_streak_cooldown_minutes=60,
                 alpaca_base_url="https://paper-api.alpaca.markets" if mode == "paper"
                 else "https://api.alpaca.markets"),
        execution_time_utc=now,
    )
    assert sent == 0
    assert manager.stock_client.calls == expected_quotes


def test_estimated_cost_losses_do_not_override_positive_realized_gross_pnl(tmp_path):
    from money_mintter.core.order_journal import OrderLifecycleJournal

    now = datetime.now(timezone.utc)
    journal = OrderLifecycleJournal(tmp_path / "positive-gross-trades.jsonl")
    for index, closed_at in enumerate(
        [now - timedelta(minutes=20), now - timedelta(minutes=10), now - timedelta(minutes=2)]
    ):
        entry_id = f"positive-entry-{index}"
        exit_id = f"positive-exit-{index}"
        client_id = f"mm-ict-positive-{index}"
        journal.append(
            "entry_intent",
            client_order_id=client_id,
            estimated_round_trip_cost_per_share_usd=2.0,
            strategy="ict_v106",
        )
        journal.append(
            "entry_order_finalized",
            client_order_id=client_id,
            entry_order={
                "order_id": entry_id,
                "client_order_id": client_id,
                "symbol": f"POS{index}",
                "side": "buy",
                "order_type": "limit",
                "time_in_force": "ioc",
                "status": "filled",
                "qty": "1",
                "filled_qty": "1",
                "order_role": "entry",
            },
        )
        journal.append(
            "protective_order_submitted",
            client_order_id=f"mm-ict-oco-positive-{index}",
            entry_order={
                "order_id": entry_id,
                "client_order_id": client_id,
                "symbol": f"POS{index}",
                "side": "buy",
                "time_in_force": "ioc",
                "status": "filled",
                "qty": "1",
                "filled_qty": "1",
                "order_role": "entry",
            },
            protective_order={
                "order_id": f"oco-positive-{index}",
                "client_order_id": f"mm-ict-oco-positive-{index}",
                "time_in_force": "day",
            },
            child_orders=[{
                "order_id": exit_id,
                "symbol": f"POS{index}",
                "side": "sell",
                "order_type": "stop",
                "order_role": "stop_loss",
                "time_in_force": "day",
                "qty": "1",
                "filled_qty": "1",
            }],
        )
        journal.append(
            "fill",
            fill_id=f"positive-entry-fill-{index}",
            order_id=entry_id,
            symbol=f"POS{index}",
            side="buy",
            qty="1",
            price="100",
            transaction_time=(closed_at - timedelta(minutes=1)).isoformat(),
        )
        journal.append(
            "fill",
            fill_id=f"positive-exit-fill-{index}",
            order_id=exit_id,
            symbol=f"POS{index}",
            side="sell",
            qty="1",
            price="101",
            transaction_time=closed_at.isoformat(),
        )

    class EmptyQuoteClient:
        calls = 0

        def get_stock_latest_quote(self, request):
            self.calls += 1
            return {}

    class NoSubmitBroker:
        def submit_order(self, request):
            raise AssertionError("No order should be submitted without a valid quote")

    quote_client = EmptyQuoteClient()
    manager = LivePortfolioManager(
        NoSubmitBroker(),
        logging.getLogger("gross_pnl_loss_streak"),
        stock_client=quote_client,
        order_journal=journal,
    )
    instruction = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=now,
        timestamp_ns=1,
        zone_type="disp_fvg",
        score=4,
        zone_top=101.0,
        zone_bot=99.0,
        reason="positive gross pnl test",
    )

    sent = manager.submit_ict_instructions(
        [instruction],
        set(),
        100_000.0,
        Settings(max_consecutive_losses=3, loss_streak_cooldown_minutes=60),
        execution_time_utc=now,
    )
    assert sent == 0
    # All three estimated net figures are losses, but actual matched-fill gross
    # P&L is positive. The gross-loss cooldown must not reject before quote checks.
    assert quote_client.calls == 1


@pytest.mark.parametrize("minutes", [0, 60])
def test_unresolved_protection_blocks_paper_even_without_cooldown(tmp_path, minutes):
    from money_mintter.core.order_journal import OrderLifecycleJournal

    journal = OrderLifecycleJournal(tmp_path / "unresolved-protection.jsonl")
    journal.append(
        "protective_order_intent",
        client_order_id="mm-ict-oco-unresolved",
        symbol="AAPL",
        entry_order_id="entry-unresolved",
        requested_qty=1,
    )

    class NoQuoteClient:
        calls = 0

        def get_stock_latest_quote(self, request):
            self.calls += 1
            return {}

    class NoSubmitBroker:
        def submit_order(self, request):
            raise AssertionError("Unresolved protection must block entries before submission")

    quote_client = NoQuoteClient()
    manager = LivePortfolioManager(
        NoSubmitBroker(),
        logging.getLogger("unresolved_protection_loss_streak"),
        stock_client=quote_client,
        order_journal=journal,
    )
    instruction = ICTExecutionInstruction(
        symbol="AAPL",
        side=Side.BUY,
        entry_price=100.0,
        stop_price=98.0,
        target_price=105.0,
        risk_pts=2.0,
        timestamp=datetime.now(timezone.utc),
        timestamp_ns=1,
        zone_type="disp_fvg",
        score=4,
        zone_top=101.0,
        zone_bot=99.0,
        reason="unresolved protection must fail closed",
    )

    sent = manager.submit_ict_instructions(
        [instruction],
        set(),
        100_000.0,
        Settings(trading_mode="paper", max_consecutive_losses=3, loss_streak_cooldown_minutes=minutes),
    )
    assert sent == 0
    assert quote_client.calls == 0
    assert manager.order_journal_healthy is False


def test_unverified_protection_blocks_second_symbol_immediately():
    client = FakeExecutionTradingClient(entry_status="filled", protection_mode="unverified")
    manager = LivePortfolioManager(client, logging.getLogger("halt"),
                                   stock_client=FakeQuoteClient({"AAPL": 100., "MSFT": 100.}))
    alarms = []
    manager.on_unprotected = alarms.append
    manager.submit_ict_instructions([_execution_instruction("AAPL"), _execution_instruction("MSFT")],
                                    set(), 100000., Settings())
    assert alarms
    assert [request.symbol for request in client.requests] == ["AAPL", "AAPL"]


@pytest.mark.parametrize("status", [None, "accepted", "pending_new", "pending_cancel", "filled", "unknown", "suspended"])
@pytest.mark.parametrize("child", [True, False])
def test_inactive_protection_rejected(status, child):
    from money_mintter.core.live_bot import _verify_oco_protection_order
    common = dict(symbol="AAPL", side="sell", qty=1, time_in_force="day", group_id="oco")
    stop = dict(**common, id="sl", group_role="stop_loss", type="stop", stop_price=98, status="new")
    parent = dict(**common, id="tp", group_role="take_profit", order_class="oco",
                  type="limit", limit_price=105, status="new", legs=[stop])
    (stop if child else parent)["status"] = status
    assert not _verify_oco_protection_order(parent, symbol="AAPL", side="sell", quantity=1,
                                             take_profit_price=105, stop_loss_price=98)[0]


def test_price_rejected_front_loses_priority():
    broker = FakeExecutionTradingClient()
    pm = LivePortfolioManager(broker, logging.getLogger(), FakeQuoteClient(quote_overrides={
        "AAA": (99.98, 100), "BBB": (99.98, 100)
    }))
    fallback = _execution_instruction("AAA", score=4)
    valid = _execution_instruction("BBB", score=7)
    rejected = _execution_instruction("AAA", entry=99.60, stop=99, target=100.30, score=8)
    count = pm.submit_ict_instructions([rejected, fallback, valid], set(), 2600, Settings(max_open_positions=1))
    assert count == 1 and broker.requests[0].symbol == "BBB"


@pytest.mark.parametrize("confirmed", [False, True])
def test_small_fill_requires_proven_symbol_cleanup(confirmed):
    class Broker(FakeExecutionTradingClient):
        def submit_order(self, req):
            order = super().submit_order(req)
            if self.emergency_count and confirmed:
                order.symbol, order.status, order.filled_qty, order.side = req.symbol, "filled", req.qty, req.side
            return order

        def get_all_positions(self):
            return [SimpleNamespace(symbol="OTHER", qty=2)]

        def get_orders(self, request):
            return []

    broker = Broker(entry_status="canceled", filled_qty="1", filled_avg_price="100")
    pm = LivePortfolioManager(broker, logging.getLogger(), FakeQuoteClient(quote_overrides={"AAA": (99.98, 100)}))
    alarms = []
    pm.on_unprotected = alarms.append
    pm.submit_ict_instructions([_execution_instruction("AAA", stop=99.5, target=101)], {"OTHER"}, 2600, Settings())
    assert broker.emergency_count == 1
    assert bool(alarms) == (not confirmed)


def test_bid_side_long_stop_and_unborrowable_short():
    broker = FakeExecutionTradingClient()
    broker.get_asset = lambda sym: SimpleNamespace(tradable=True, shortable=True, easy_to_borrow=False)
    broker.get_account = lambda: SimpleNamespace(shorting_enabled=True)
    pm = LivePortfolioManager(broker, logging.getLogger(), FakeQuoteClient(quote_overrides={"AAA": (99.98, 100)}))
    pm.submit_ict_instructions([_execution_instruction("AAA", stop=99.99),
                                _execution_instruction("BBB", side=Side.SELL, stop=102, target=95)],
                               set(), 2600, Settings())
    assert not broker.requests


def test_fresh_sweep_after_restart_and_slow_scan_revalidation():
    from dataclasses import replace
    broker = FakeExecutionTradingClient()
    pm = LivePortfolioManager(broker, logging.getLogger(), FakeQuoteClient(quote_overrides={"AAA": (99.98, 100)}))
    pm.filled_sweeps.add(("AAA", 10))
    inst = replace(_execution_instruction("AAA"), sweep_ns=10)
    assert pm.submit_ict_instructions([inst], set(), 2600, Settings()) == 0
    fresh = replace(inst, sweep_ns=20, checked_through=inst.timestamp-timedelta(seconds=60))
    assert pm.submit_ict_instructions([fresh], set(), 2600, Settings()) == 0
    assert not broker.requests
    fresh = replace(fresh, checked_through=inst.timestamp)
    assert pm.submit_ict_instructions([fresh], set(), 2600, Settings()) == 1
    assert ("AAA", 20) in pm.filled_sweeps


@pytest.mark.parametrize("limits", [{"min_reward_risk": 3}, {"min_target_pct": 6}])
def test_stricter_configured_economics_block_entry(limits):
    broker = FakeExecutionTradingClient()
    pm = LivePortfolioManager(broker, logging.getLogger(), FakeQuoteClient(quote_overrides={"AAA": (99.98, 100)}))
    assert pm.submit_ict_instructions([_execution_instruction("AAA")], set(), 2600, Settings(**limits)) == 0
    assert not broker.requests


@pytest.mark.parametrize("d", [1, -1])
@pytest.mark.parametrize("qty,expected_distance", [("1", 4), ("3", 1.5)])
def test_paper_nearer_target_uses_actual_fill_economics(d, qty, expected_distance):
    now = datetime(2026, 12, 30, 17, 5, 10, tzinfo=timezone.utc)
    broker = FakeExecutionTradingClient(filled_avg_price="100", filled_qty=qty)
    client = FakeQuoteClient(quote_overrides={"ABC": (99.98, 100) if d > 0 else (100, 100.02)})
    manager = LivePortfolioManager(broker, logging.getLogger(), stock_client=client)
    ctx = dict(open=100-d, vwap=100-d, close=100, stock=0, rs=.5, sector_rs=.5,
               atr5=.6, spy=0, qqq=0, sector=0, recent_high=101.5, recent_low=98.5)
    inst = ICTExecutionInstruction(
        symbol="ABC", side=Side.BUY if d > 0 else Side.SELL, entry_price=100,
        stop_price=100-d, target_price=100+4*d, risk_pts=1, reward_risk=4,
        timestamp=now, timestamp_ns=int(now.timestamp()*1e9), zone_type="disp_fvg",
        score=4, zone_top=101, zone_bot=99, reason="test", context=tuple(ctx.items()))
    settings = Settings(trading_mode="paper", commission_per_order_usd=.35,
                        min_gross_to_cost_multiple=3, paper_slippage_bps=5)
    assert manager.submit_ict_instructions([inst], set(), 2500, settings, execution_time_utc=now) == 1
    assert broker.entry_count == broker.oco_count == 1 and broker.emergency_count == 0
    oco = broker.requests[-1]
    assert oco.take_profit.limit_price == 100+d*expected_distance
    assert oco.stop_loss.stop_price == 100-d and oco.qty == float(qty)


def test_paper_broker_clock_prevents_submission_on_expired_bar():
    import asyncio
    import time
    from money_mintter.core.sip_quote_stream import SIPQuoteStream

    now = datetime.now(timezone.utc)
    broker = FakeExecutionTradingClient()
    stamp = now+timedelta(seconds=3)
    stream = SIPQuoteStream("x", "y", logging.getLogger())
    stream._subscribed.add("ABC")
    stream.observe_clock(stamp, time.monotonic())
    asyncio.run(stream._handle_quote(dict(symbol="ABC", timestamp=stamp, bid_price=99.98, ask_price=100)))
    manager = LivePortfolioManager(broker, logging.getLogger(), quote_stream=stream)
    checked = now-timedelta(seconds=58)
    inst = ICTExecutionInstruction(
        symbol="ABC", side=Side.BUY, entry_price=100, stop_price=99, target_price=104,
        risk_pts=1, reward_risk=4, timestamp=checked, timestamp_ns=int(checked.timestamp()*1e9),
        checked_through=checked, zone_type="disp_fvg", score=4, zone_top=101, zone_bot=99, reason="test")
    assert manager.submit_ict_instructions([inst], set(), 2500, Settings(trading_mode="paper"),
                                           execution_time_utc=now) == 0
    assert not broker.requests


@pytest.mark.parametrize("d", [1, -1])
@pytest.mark.parametrize("offset,qty,expected", [
    (.01, "4", 4),     # VWAP fails minimum RR
    (1.5, "1", 4),     # VWAP fails costs on a partial fill
    (1.5, "4", 1.5),   # viable nearer VWAP
])
def test_paper_reversal_cannot_lose_valid_structure_to_vwap(d, offset, qty, expected):
    now = datetime(2026, 12, 30, 20, 28, tzinfo=timezone.utc)
    broker = FakeExecutionTradingClient(filled_qty=qty, filled_avg_price="100")
    quote = (99.99, 100) if d > 0 else (100, 100.01)
    pm = LivePortfolioManager(broker, logging.getLogger(),
                              stock_client=FakeQuoteClient(quote_overrides={"ABC": quote}))
    pm.flatten_at = now + timedelta(minutes=27)
    ctx = dict(open=100+d, vwap=100+d*offset, close=100, stock=.01*d,
               rs=.5+.1*d, sector_rs=.5, atr5=.8, spy=0, qqq=0, sector=0)
    inst = ICTExecutionInstruction(
        symbol="ABC", side=Side.BUY if d > 0 else Side.SELL, entry_price=100,
        stop_price=100-d, target_price=100+4*d, risk_pts=1, reward_risk=4,
        timestamp=now, timestamp_ns=int(now.timestamp()*1e9), zone_type="ifvg",
        score=5, zone_top=101, zone_bot=99, reason="reversal", confirmations=("cisd",),
        context=tuple(ctx.items()))
    assert pm.submit_ict_instructions([inst], set(), 2500, Settings(trading_mode="paper"),
                                      execution_time_utc=now) == 1
    assert broker.entry_count == broker.oco_count == 1 and broker.emergency_count == 0
    oco = broker.requests[-1]
    assert oco.take_profit.limit_price == 100+d*expected
    assert oco.stop_loss.stop_price == 100-d and oco.qty == float(qty)
