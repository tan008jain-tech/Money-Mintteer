from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from alpaca.data.enums import DataFeed
from alpaca.data.live import StockDataStream
from alpaca.data.requests import StockLatestQuoteRequest


@dataclass(frozen=True, slots=True)
class SIPQuote:
    symbol: str
    timestamp: datetime
    bid_price: float
    ask_price: float
    bid_size: float | None = None
    ask_size: float | None = None
    received: float | None = None
    source: str = "WebSocket"


class SIPQuoteStream:
    """Thread-owned Alpaca SIP WebSocket quote stream with a freshness-checked cache.

    A session can request a single same-feed snapshot on a stream miss.
    The standalone connection check still verifies the WebSocket alone.
    """

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        logger: logging.Logger,
        *,
        data_timeout_seconds: float = 60.0,
        max_future_skew_seconds: float = 2.0,
        snapshot_client: Any | None = None,
        stream_factory: Callable[..., Any] | None = None,
    ) -> None:
        if data_timeout_seconds <= 0 or not math.isfinite(data_timeout_seconds):
            raise ValueError("data_timeout_seconds must be finite and positive")
        if not math.isfinite(max_future_skew_seconds) or max_future_skew_seconds < 0:
            raise ValueError("invalid future quote skew")
        self.max_future_skew_seconds = max_future_skew_seconds
        self.snapshot_client = snapshot_client
        self._clock = None
        self._status: dict[str, str] = {}
        self._last_update: dict[str, datetime] = {}
        self.api_key = api_key
        self.secret_key = secret_key
        self.logger = logger
        self.data_timeout_seconds = float(data_timeout_seconds)
        self.stream_factory = stream_factory or StockDataStream
        self._subscription_lock = threading.Lock()
        self._condition = threading.Condition(threading.RLock())
        self._stream: Any | None = None
        self._thread: threading.Thread | None = None
        self._quotes: dict[str, SIPQuote] = {}
        self._subscribed: set[str] = set()
        self._last_error: BaseException | None = None
        self._run_finished = False
        self._stop_requested = False

    @staticmethod
    def _read(value: Any, field: str, default: Any = None) -> Any:
        if isinstance(value, dict):
            return value.get(field, default)
        return getattr(value, field, default)

    @staticmethod
    def _normalise_symbols(symbols: Iterable[str]) -> tuple[str, ...]:
        return tuple(sorted({str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()}))

    def observe_clock(self, stamp: datetime, started: float, received: float | None = None) -> None:
        """Bracket broker time between request and response. Never change OS time."""
        end = time.monotonic() if received is None else received
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            return
        offset = (stamp - datetime.now(timezone.utc)).total_seconds() + (time.monotonic() - end)
        rtt = end - started
        if not 0 <= rtt <= 2 or abs(offset) > 10:
            self.logger.warning("[SIP clock] sample ignored offset=%.3fs rtt=%.3fs", offset, rtt)
            return
        if self._clock is None or abs(offset) > 1:
            self.logger.info("[SIP clock] broker_minus_local=%.3fs rtt=%.3fs", offset, rtt)
        self._clock = (stamp, end, rtt)

    def broker_age_bounds(self, timestamp: datetime) -> tuple[float, float] | None:
        anchor = self._clock
        if anchor is not None:
            stamp, received, rtt = anchor
            elapsed = time.monotonic() - received
            if 0 <= elapsed < 90:
                youngest = (stamp - timestamp).total_seconds() + elapsed
                return youngest, youngest + rtt
        return None

    def age_bounds(self, timestamp: datetime) -> tuple[float, float]:
        bounds = self.broker_age_bounds(timestamp)
        if bounds is not None:
            return bounds
        age = (datetime.now(timezone.utc) - timestamp).total_seconds()
        return age, age

    async def _handle_quote(self, quote: Any) -> None:
        symbol = str(self._read(quote, "symbol", "") or "").strip().upper()
        timestamp = self._read(quote, "timestamp")
        if not symbol:
            return
        with self._condition:
            first = symbol not in self._status
            # Keep ordering even when the latest market is not executable.
            # Bad clocks must never advance the timestamp into the future.
            if (not isinstance(timestamp, datetime) or timestamp.tzinfo is None
                    or timestamp.utcoffset() is None
                    or self.age_bounds(timestamp)[0] < -self.max_future_skew_seconds):
                self._status[symbol] = "invalid_or_future_timestamp"
                self._quotes.pop(symbol, None)
                self._condition.notify_all()
                return
            timestamp = timestamp.astimezone(timezone.utc)
            last = self._last_update.get(symbol)
            if last is not None and timestamp < last:
                return
            self._last_update[symbol] = timestamp
            self._status[symbol] = "locked_crossed_or_invalid"
            if first:
                self.logger.info("[SIP stream] first update %s", symbol)
            self._quotes.pop(symbol, None)
            try:
                bid = float(self._read(quote, "bid_price"))
                ask = float(self._read(quote, "ask_price"))
                sizes = []
                for key in ("bid_size", "ask_size"):
                    raw = self._read(quote, key)
                    size = None if raw is None else float(raw)
                    sizes.append(size if size is not None and math.isfinite(size) and size >= 0 else None)
                if 0 < bid < ask and math.isfinite(ask):
                    self._status[symbol] = "received"
                    self._quotes[symbol] = SIPQuote(symbol, timestamp, bid, ask, *sizes, received=time.monotonic())
            except (ValueError, TypeError, OverflowError):
                pass  # The invalid update already cleared this symbol.
            self._condition.notify_all()

    def _run(self) -> None:
        try:
            self._stream.run()
        except BaseException as exc:
            with self._condition:
                self._last_error = exc
                self._run_finished = True
                self._condition.notify_all()
            self.logger.error("[SIP Quote Stream] WebSocket stopped with error: %s", exc)
            return
        with self._condition:
            self._run_finished = True
            self._condition.notify_all()

    def subscribe(self, symbols: Iterable[str]) -> None:
        requested = self._normalise_symbols(symbols)
        if not requested:
            return
        # The SDK waits synchronously on the loop that also invokes _handle_quote.
        # Serialize changes separately. Never hold the quote cache across that wait.
        with self._subscription_lock:
            with self._condition:
                if self._stop_requested or self._run_finished:
                    raise RuntimeError(f"SIP quote stream unavailable: {self._last_error or 'stopped'}")
                new_symbols = tuple(s for s in requested if s not in self._subscribed)
                if not new_symbols:
                    return
                first = self._stream is None
                if first:
                    self._stream = self.stream_factory(
                        self.api_key, self.secret_key, feed=DataFeed.SIP,
                        data_timeout=self.data_timeout_seconds,
                    )
                stream = self._stream

            failures = []

            def register():
                try:
                    stream.subscribe_quotes(self._handle_quote, *new_symbols)
                except Exception as exc:
                    failures.append(exc)

            worker = threading.Thread(target=register, name="sip-subscribe", daemon=True)
            worker.start()
            worker.join(timeout=min(self.data_timeout_seconds, 5.0))
            with self._condition:
                if worker.is_alive() or failures:
                    # A late SDK completion is ambiguous. Do not reuse this stream.
                    self._last_error = failures[0] if failures else TimeoutError("SIP subscription timed out")
                    self._run_finished = True
                    self._condition.notify_all()
                    raise RuntimeError("SIP subscription failed") from self._last_error
                if self._stop_requested or self._run_finished:
                    raise RuntimeError("SIP quote stream stopped during subscription")
                self._subscribed.update(new_symbols)
                if first:
                    self._thread = threading.Thread(
                        target=self._run, name="money-mintter-sip-quotes", daemon=True,
                    )
                    self._thread.start()
            self.logger.info("[SIP Quote Stream] Requested %s", ",".join(new_symbols))

    def get_latest_quote(
        self,
        symbol: str,
        *,
        max_age_seconds: float,
        max_future_skew_seconds: float = 2.0,
        wait_seconds: float = 5.0,
    ) -> SIPQuote | None:
        if max_age_seconds <= 0 or max_future_skew_seconds < 0 or wait_seconds < 0:
            raise ValueError("quote age/skew must be valid and wait_seconds must be nonnegative")
        normalized = str(symbol).strip().upper()
        if not normalized:
            return None
        try:
            self.subscribe((normalized,))
        except RuntimeError:
            if self.snapshot_client is None or not self._run_finished:
                raise
        # With a prewarmed stream, don't spend the whole signal budget waiting.
        timeout = min(wait_seconds, 1.0) if self.snapshot_client is not None else wait_seconds
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._run_finished and not self._stop_requested:
                quote = self._quotes.get(normalized)
                if quote is not None and quote.source == "REST":
                    # Ask SIP again at each decision instead of reusing an old
                    # snapshot as though a live stream were updating it.
                    break
                if quote is not None:
                    young, old = self.age_bounds(quote.timestamp)
                    residence = time.monotonic()-quote.received if quote.received is not None else 0
                    if young >= -max_future_skew_seconds and max(old, residence) <= max_age_seconds:
                        return quote
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=remaining)
            if self._stop_requested:
                return None
            reason = self._status.get(normalized, "no_update")
            if self._run_finished:
                reason = "stream_stopped"
            elif reason == "received":
                reason = "stale_or_skewed"
            self.logger.info("[SIP miss] %s reason=%s", normalized, reason)
        if self.snapshot_client is None:
            return None
        # Do network I/O outside the cache lock. Recheck the watermark afterwards
        # so REST cannot resurrect a quote invalidated while the request ran.
        request = StockLatestQuoteRequest(symbol_or_symbols=[normalized], feed=DataFeed.SIP)
        result = self.snapshot_client.get_stock_latest_quote(request)
        item = result.get(normalized) if isinstance(result, dict) else None
        stamp = self._read(item, "timestamp")
        if (self._read(item, "symbol") != normalized or not isinstance(stamp, datetime)
                or stamp.utcoffset() is None):
            self.logger.warning("[SIP snapshot] %s missing or mismatched", normalized)
            return None
        try:
            bid = float(self._read(item, "bid_price"))
            ask = float(self._read(item, "ask_price"))
        except (TypeError, ValueError, OverflowError):
            bid = ask = 0.0
        with self._condition:
            young, old = self.age_bounds(stamp)
            last = self._last_update.get(normalized)
            current = self._quotes.get(normalized)
            # A newer locked snapshot invalidates a slower WebSocket quote too.
            valid = 0 < bid < ask and math.isfinite(ask)
            if (not valid and young >= -max_future_skew_seconds
                    and (last is None or stamp >= last)):
                self._last_update[normalized] = stamp
                self._quotes.pop(normalized, None)
                self._status[normalized] = "locked_crossed_or_invalid"
                self.logger.warning("[SIP snapshot] %s invalid market", normalized)
                return None
            if current and not self._stop_requested:
                identical = current.timestamp == stamp
                if identical and (current.bid_price != bid or current.ask_price != ask):
                    self._quotes.pop(normalized, None)
                    self._status[normalized] = "conflicting_snapshot"
                    return None
                # A repeated snapshot confirms the same market. Preserve the
                # original receive time, including when the stream is down.
                newer_stream = (current.source=="WebSocket" and not self._run_finished
                                 and current.timestamp > stamp)
                if identical or newer_stream:
                    low, high = self.age_bounds(current.timestamp)
                    if (low >= -max_future_skew_seconds and high <= max_age_seconds
                            and time.monotonic()-current.received <= max_age_seconds):
                        return current
            if (self._stop_requested or not valid
                    or young < -max_future_skew_seconds or old > max_age_seconds
                    or (last is not None and stamp <= last)):
                self.logger.warning("[SIP snapshot] %s rejected age=[%.3f,%.3f] last=%s",
                                    normalized, young, old, last)
                return None
            self._last_update[normalized] = stamp
            self.logger.info("[SIP recovery] %s fresh SIP snapshot", normalized)
            result = SIPQuote(normalized, stamp, bid, ask, received=time.monotonic(), source="REST")
            self._quotes[normalized] = result
            return result

    @property
    def last_error(self) -> BaseException | None:
        with self._condition:
            return self._last_error

    @property
    def subscribed_symbols(self) -> tuple[str, ...]:
        with self._condition:
            return tuple(sorted(self._subscribed))

    def stop(self, *, join_timeout_seconds: float = 5.0) -> None:
        with self._condition:
            self._stop_requested = True
            stream = self._stream
            thread = self._thread
            self._condition.notify_all()
        if stream is not None:
            stop = getattr(stream, "stop", None)
            if callable(stop):
                try:
                    closer = threading.Thread(target=stop, daemon=True)
                    closer.start()
                    closer.join(timeout=max(0.0, float(join_timeout_seconds)))
                except Exception as exc:
                    self.logger.warning("[SIP Quote Stream] Stop signal failed: %s", exc)
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(join_timeout_seconds)))
            if thread.is_alive():
                self.logger.warning("[SIP Quote Stream] Stream thread did not stop within %.1fs", join_timeout_seconds)
