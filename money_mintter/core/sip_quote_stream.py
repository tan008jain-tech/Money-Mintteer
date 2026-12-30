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


@dataclass(frozen=True, slots=True)
class SIPQuote:
    symbol: str
    timestamp: datetime
    bid_price: float
    ask_price: float
    bid_size: float | None = None
    ask_size: float | None = None
    received: float | None = None


class SIPQuoteStream:
    """Thread-owned Alpaca SIP WebSocket quote stream with a freshness-checked cache.

    The stream is started lazily when the first eligible execution symbols are
    known. A single connection is reused, and additional symbols are subscribed
    dynamically. There is deliberately no REST/IEX fallback: if SIP streaming
    is unavailable or stale, the caller receives no executable quote.
    """

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        logger: logging.Logger,
        *,
        data_timeout_seconds: float = 60.0,
        max_future_skew_seconds: float = 2.0,
        stream_factory: Callable[..., Any] | None = None,
    ) -> None:
        if data_timeout_seconds <= 0 or not math.isfinite(data_timeout_seconds):
            raise ValueError("data_timeout_seconds must be finite and positive")
        if not math.isfinite(max_future_skew_seconds) or max_future_skew_seconds < 0:
            raise ValueError("invalid future quote skew")
        self.max_future_skew_seconds = max_future_skew_seconds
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

    async def _handle_quote(self, quote: Any) -> None:
        symbol = str(self._read(quote, "symbol", "") or "").strip().upper()
        timestamp = self._read(quote, "timestamp")
        if not symbol:
            return
        now = datetime.now(timezone.utc)
        with self._condition:
            # Keep ordering even when the latest market is not executable.
            # Bad clocks must never advance the timestamp into the future.
            if (not isinstance(timestamp, datetime) or timestamp.tzinfo is None
                    or timestamp.utcoffset() is None
                    or (timestamp - now).total_seconds() > self.max_future_skew_seconds):
                self._quotes.pop(symbol, None)
                self._condition.notify_all()
                return
            timestamp = timestamp.astimezone(timezone.utc)
            last = self._last_update.get(symbol)
            if last is not None and timestamp < last:
                return
            self._last_update[symbol] = timestamp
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
            self.logger.info("[SIP Quote Stream] Subscribed %s", ",".join(new_symbols))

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
        self.subscribe((normalized,))
        deadline = time.monotonic() + wait_seconds
        with self._condition:
            while True:
                if self._run_finished or self._stop_requested:
                    return None
                quote = self._quotes.get(normalized)
                if quote is not None:
                    age = (
                        datetime.now(timezone.utc) - quote.timestamp
                    ).total_seconds()
                    # A slow wall clock must not extend the lifetime of a cached quote.
                    residence = time.monotonic()-quote.received if quote.received is not None else 0
                    if -max_future_skew_seconds <= age <= max_age_seconds and residence <= max_age_seconds:
                        return quote
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(timeout=remaining)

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
