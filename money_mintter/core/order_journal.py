from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4


TERMINAL_ORDER_STATUSES = {"filled", "canceled", "expired", "rejected", "replaced"}
EXIT_ROLES = {"take_profit", "stop_loss", "eod_liquidation", "emergency_cleanup"}

# Alpaca TradeActivitySide is distinct from OrderSide. These values are returned
# by /account/activities/FILL and must be normalized to their signed share effect.
# Ambiguous activity sides (for example "undisclosed" and "cross") deliberately
# remain unsupported so inventory reconciliation fails closed rather than guessing.
TRADE_ACTIVITY_SIDE_SIGNS = {
    "buy": Decimal("1"),
    "buy_minus": Decimal("1"),
    "sell": Decimal("-1"),
    "sell_plus": Decimal("-1"),
    "sell_short": Decimal("-1"),
    "sell_short_exempt": Decimal("-1"),
    "cross_short": Decimal("-1"),
}
MONEY_MINTTER_CLIENT_ORDER_PREFIX = ("mm-morning-", "mm-ict-")  # Includes pre-migration records.
PROTECTION_RESOLUTIONS = {
    "protective_order_submitted", "protective_order_rejected",
    "protective_order_closed_by_emergency",
}


def _value(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _plain(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    # Alpaca's enums inherit from str, so extract Enum.value before the
    # primitive-string check. Otherwise str(enum_member) is "OrderType.LIMIT".
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _normalized_text(value: Any) -> str:
    plain = _plain(value)
    return str(plain).strip().lower() if plain is not None else ""


def _infer_bracket_child_role(parent: dict[str, Any], child: dict[str, Any]) -> str:
    """Recover a missing role only from a fully linked, structurally valid bracket leg."""
    parent_id = str(parent.get("order_id") or "").strip()
    child_parent_id = str(child.get("parent_order_id") or "").strip()
    if not parent_id or child_parent_id != parent_id:
        return "unknown"

    if (
        _normalized_text(parent.get("order_class")) != "bracket"
        or _normalized_text(child.get("order_class")) != "bracket"
    ):
        return "unknown"

    parent_symbol = _normalized_text(parent.get("symbol"))
    child_symbol = _normalized_text(child.get("symbol"))
    if not parent_symbol or child_symbol != parent_symbol:
        return "unknown"

    parent_side = _normalized_text(parent.get("side"))
    child_side = _normalized_text(child.get("side"))
    expected_child_side = {"buy": "sell", "sell": "buy"}.get(parent_side)
    if expected_child_side is None or child_side != expected_child_side:
        return "unknown"

    child_type = _normalized_text(child.get("order_type"))
    limit_price = child.get("limit_price")
    stop_price = child.get("stop_price")
    if child_type == "limit" and limit_price is not None and stop_price is None:
        return "take_profit"
    if child_type == "stop" and stop_price is not None and limit_price is None:
        return "stop_loss"
    return "unknown"


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def snapshot_order(
    order: Any,
    *,
    role_hint: str = "unknown",
    client_order_id: str | None = None,
    parent_order_id: str | None = None,
) -> dict[str, Any]:
    """Extract only stable, auditable fields from an Alpaca order or order leg."""
    fields = {
        "order_id": _value(order, "id"),
        "client_order_id": _value(order, "client_order_id") or client_order_id,
        "symbol": _value(order, "symbol"),
        "side": _value(order, "side"),
        "order_type": _value(order, "type") or _value(order, "order_type"),
        "order_class": _value(order, "order_class"),
        "status": _value(order, "status"),
        "time_in_force": _value(order, "time_in_force"),
        "qty": _value(order, "qty"),
        "filled_qty": _value(order, "filled_qty"),
        "filled_avg_price": _value(order, "filled_avg_price"),
        "submitted_at": _value(order, "submitted_at"),
        "replaces": _value(order, "replaces"),
        "replaced_by": _value(order, "replaced_by"),
        "filled_at": _value(order, "filled_at"),
        "group_id": _value(order, "group_id"),
        "group_role": _value(order, "group_role"),
        "limit_price": _value(order, "limit_price"),
        "stop_price": _value(order, "stop_price"),
    }
    role = _plain(fields["group_role"])
    role = str(role).strip().lower() if role is not None else ""
    order_type = _plain(fields["order_type"])
    order_type = str(order_type).strip().lower() if order_type is not None else ""

    if role not in {"entry", "take_profit", "stop_loss"}:
        if role_hint in {"entry", *EXIT_ROLES}:
            role = role_hint
        elif "stop" in order_type:
            role = "stop_loss"
        elif order_type == "limit":
            role = "take_profit"
        else:
            role = "unknown"

    snapshot = {
        key: _plain(value)
        for key, value in fields.items()
        if value is not None
    }
    if snapshot.get("order_id") is not None:
        snapshot["order_id"] = str(snapshot["order_id"])
    if snapshot.get("client_order_id") is not None:
        snapshot["client_order_id"] = str(snapshot["client_order_id"])
    if snapshot.get("group_id") is not None:
        snapshot["group_id"] = str(snapshot["group_id"])
    if parent_order_id is not None:
        snapshot["parent_order_id"] = str(parent_order_id)
    snapshot["order_role"] = role
    return snapshot


class FillReportingLag(ValueError):
    """Broker execution reported before the matching activity has arrived."""


class OrderLifecycleJournal:
    """Append-only JSONL journal for broker order and fill lifecycle events."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()

    def append(self, event_type: str, **payload: Any) -> dict[str, Any]:
        if not event_type or not isinstance(event_type, str):
            raise ValueError("event_type must be a non-empty string")
        event = {
            "schema_version": 1,
            "event_id": str(uuid4()),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            **payload,
        }
        encoded = json.dumps(event, ensure_ascii=False, default=_plain, separators=(",", ":"))
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        return event

    def read_events(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.path.exists():
                return []
            content = self.path.read_text(encoding="utf-8")
        if not content:
            return []
        lines = content.splitlines(keepends=True)
        events: list[dict[str, Any]] = []
        for index, line in enumerate(lines):
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                # A process may stop mid-write. Ignore only an incomplete final line;
                # malformed complete records are corruption and must not be hidden.
                if index == len(lines) - 1 and not line.endswith("\n"):
                    break
                raise ValueError(
                    f"Order journal contains invalid JSON at line {index + 1}"
                ) from exc
            if not isinstance(event, dict) or event.get("schema_version") != 1:
                raise ValueError(f"Order journal has an unsupported event at line {index + 1}")
            events.append(event)
        return events

    def compact_expired_events(
        self,
        retention_days: int = 30,
        *,
        now: datetime | None = None,
    ) -> int | None:
        """Atomically retain recent events only when journal state is safely flat.

        Returns the number of removed events. Returns None when unresolved intents,
        legacy close orders, non-terminal MM orders, or unreconciled MM inventory
        make pruning unsafe. Historical records are never pruned on an uncertain
        broker/journal state.
        """
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1")
        now_utc = now or datetime.now(timezone.utc)
        if now_utc.tzinfo is None or now_utc.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        cutoff = now_utc.astimezone(timezone.utc) - timedelta(days=retention_days)

        with self._lock:
            if not self.path.exists():
                return 0
            events = self.read_events()
            if not events:
                return 0

            # Preserve the journal in full whenever its state cannot be proven safe.
            if (
                self.has_unresolved_entry_intents()
                or self.has_unresolved_protection_intents()
                or self.unowned_legacy_close_order_ids()
            ):
                return None
            if self.owned_position_quantities():
                return None

            terminal_statuses = TERMINAL_ORDER_STATUSES | {"done_for_day"}
            for record in self.owned_order_records().values():
                status = str(record.get("status") or "").strip().lower()
                if status not in terminal_statuses:
                    return None

            retained: list[dict[str, Any]] = []
            expired_count = 0
            for event in events:
                event_time = self._event_time(event)
                # An event without a trustworthy timestamp is retained rather than
                # guessed to be old and discarded.
                if event_time is None or event_time >= cutoff:
                    retained.append(event)
                else:
                    expired_count += 1

            if expired_count == 0:
                return 0

            fd, temporary_path = tempfile.mkstemp(
                dir=str(self.path.parent),
                prefix=f".{self.path.name}.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    for event in retained:
                        handle.write(
                            json.dumps(
                                event,
                                ensure_ascii=False,
                                default=_plain,
                                separators=(",", ":"),
                            )
                        )
                        handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary_path, self.path)
            except Exception:
                try:
                    if os.path.exists(temporary_path):
                        os.remove(temporary_path)
                except OSError:
                    pass
                raise

            return expired_count

    @staticmethod
    def _order_role_index(events: list[dict[str, Any]]) -> dict[str, str]:
        """Map broker order IDs to entry/exit roles across legacy and IOC/OCO flows."""
        order_roles: dict[str, str] = {}
        recognized_roles = {"entry", *EXIT_ROLES}

        def _store(snapshot: Any, role_hint: str | None = None) -> None:
            if not isinstance(snapshot, dict) or not snapshot.get("order_id"):
                return
            order_id = str(snapshot["order_id"])
            role = str(role_hint or snapshot.get("order_role") or "unknown").strip().lower()
            if role not in recognized_roles:
                role = "unknown"
            if role == "unknown":
                order_type = _normalized_text(snapshot.get("order_type") or snapshot.get("type"))
                if "stop" in order_type:
                    role = "stop_loss"
                elif order_type == "limit":
                    role = "take_profit"
            previous_role = order_roles.get(order_id, "unknown")
            if role in recognized_roles or previous_role == "unknown":
                order_roles[order_id] = role

        for event in events:
            event_type = event.get("event_type")

            if event_type in {"entry_order_submitted", "entry_order_recovered"}:
                parent = event.get("parent_order")
                if not isinstance(parent, dict):
                    parent = {}
                children = event.get("child_orders")
                if not isinstance(children, list):
                    children = []
                _store(parent, "entry")
                for child in children:
                    role = (
                        str(child.get("order_role") or "unknown").strip().lower()
                        if isinstance(child, dict)
                        else "unknown"
                    )
                    if role == "unknown":
                        role = _infer_bracket_child_role(
                            parent, child if isinstance(child, dict) else {}
                        )
                    _store(child, role)

            elif event_type in {"entry_order_finalized", "entry_order_status_uncertain"}:
                _store(event.get("entry_order"), "entry")

            elif event_type in {"protective_order_submitted", "protective_order_status_uncertain"}:
                parent = event.get("protective_order") or {}
                if parent.get("group_role") == "take_profit":
                    _store(parent, "take_profit")
                _store(event.get("entry_order"), "entry")
                for child in event.get("child_orders") or []:
                    _store(child)

            elif event_type == "unprotected_position_emergency_flatten_submitted":
                _store(event.get("emergency_close_order"), "emergency_cleanup")

            elif event_type == "order_state":
                snapshot = event.get("order")
                if not isinstance(snapshot, dict) or not snapshot.get("order_id"):
                    continue
                order_id = str(snapshot["order_id"])
                reported_role = str(snapshot.get("order_role") or "unknown").strip().lower()
                if reported_role not in recognized_roles:
                    reported_role = order_roles.get(order_id, "unknown")
                order_roles[order_id] = reported_role

            elif event_type in {"eod_close_order_submitted", "flatten_close_order_submitted"}:
                if not event.get("order_id"):
                    continue
                role = event.get("order_role") or (
                    "eod_liquidation"
                    if event_type == "eod_close_order_submitted"
                    else "emergency_cleanup"
                )
                order_roles[str(event["order_id"])] = str(role).strip().lower()

        return order_roles

    @staticmethod
    def _event_time(event: dict[str, Any]) -> datetime | None:
        raw = (
            event.get("transaction_time")
            or event.get("created_at")
            or event.get("date")
            or event.get("recorded_at")
        )
        if raw is None:
            return None
        if isinstance(raw, datetime):
            value = raw
        else:
            text = str(raw).strip()
            try:
                value = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                try:
                    value = datetime.fromisoformat(text[:10]).replace(tzinfo=timezone.utc)
                except ValueError:
                    return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


    def owned_order_records(
        self,
        client_order_prefix: str | tuple[str, ...] = MONEY_MINTTER_CLIENT_ORDER_PREFIX,
    ) -> dict[str, dict[str, Any]]:
        """Return broker orders proven to belong to Money Mintter.

        Legacy entries are DAY brackets. Current morning entries are IOC limit orders;
        their protective OCO child legs are DAY orders. OCO grouping parents are
        intentionally excluded from position inventory.
        """
        records: dict[str, dict[str, Any]] = {}
        excluded_client_ids: set[str] = set()

        def _add(
            snapshot: Any,
            *,
            role: str,
            client_order_id: Any,
            default_tif: str,
            parent_order_id: str | None = None,
        ) -> None:
            if not isinstance(snapshot, dict) or not snapshot.get("order_id"):
                return
            client_id = str(snapshot.get("client_order_id") or client_order_id or "").strip()
            if not client_id.startswith(client_order_prefix):
                return
            time_in_force = str(snapshot.get("time_in_force") or default_tif).strip().lower()
            normalized_role = str(role or snapshot.get("order_role") or "unknown").strip().lower()
            if normalized_role not in {"entry", *EXIT_ROLES, "unknown"}:
                normalized_role = "unknown"
            if normalized_role == "entry":
                if time_in_force not in {"day", "ioc"}:
                    excluded_client_ids.add(client_id)
                    return
            elif time_in_force != "day":
                excluded_client_ids.add(client_id)
                return

            order_id = str(snapshot["order_id"])
            records[order_id] = {
                **records.get(order_id, {}),
                **snapshot,
                "order_id": order_id,
                "order_role": normalized_role,
                "time_in_force": time_in_force,
                "client_order_id": client_id,
                **(
                    {"parent_order_id": str(parent_order_id)}
                    if parent_order_id is not None
                    else {}
                ),
            }

        for event in self.read_events():
            event_type = event.get("event_type")

            if event_type in {"entry_order_submitted", "entry_order_recovered"}:
                parent = event.get("parent_order") or {}
                client_order_id = (
                    event.get("client_order_id")
                    or (parent.get("client_order_id") if isinstance(parent, dict) else None)
                )
                if (
                    not isinstance(client_order_id, str)
                    or not client_order_id.startswith(client_order_prefix)
                ):
                    continue

                parent_tif = str(parent.get("time_in_force") or "day").strip().lower()
                if parent_tif != "day":
                    excluded_client_ids.add(client_order_id)
                    continue
                _add(
                    parent,
                    role="entry",
                    client_order_id=client_order_id,
                    default_tif="day",
                )
                for child in event.get("child_orders") or []:
                    child_role = (
                        str(child.get("order_role") or "unknown").strip().lower()
                        if isinstance(child, dict)
                        else "unknown"
                    )
                    if child_role == "unknown":
                        child_role = _infer_bracket_child_role(
                            parent, child if isinstance(child, dict) else {}
                        )
                    _add(
                        child,
                        role=child_role,
                        client_order_id=client_order_id,
                        default_tif=parent_tif,
                        parent_order_id=(
                            str(parent.get("order_id"))
                            if parent.get("order_id") is not None
                            else None
                        ),
                    )

            elif event_type in {"entry_order_finalized", "entry_order_status_uncertain"}:
                entry_order = event.get("entry_order") or {}
                client_order_id = event.get("client_order_id") or (
                    entry_order.get("client_order_id")
                    if isinstance(entry_order, dict)
                    else None
                )
                _add(
                    entry_order,
                    role="entry",
                    client_order_id=client_order_id,
                    default_tif="ioc",
                )

            elif event_type in {"protective_order_submitted", "protective_order_status_uncertain"}:
                entry_order = event.get("entry_order") or {}
                entry_client_id = (
                    entry_order.get("client_order_id")
                    if isinstance(entry_order, dict)
                    else None
                )
                _add(
                    entry_order,
                    role="entry",
                    client_order_id=entry_client_id,
                    default_tif="ioc",
                )

                protective_parent = event.get("protective_order") or {}
                protective_client_id = (
                    protective_parent.get("client_order_id")
                    if isinstance(protective_parent, dict)
                    else None
                )
                protective_parent_id = (
                    str(protective_parent.get("order_id"))
                    if isinstance(protective_parent, dict)
                    and protective_parent.get("order_id") is not None
                    else None
                )
                # Current OCOs have a tradable TP parent. Legacy grouping
                # records lack this role and retain their two child orders.
                linked_oco = protective_parent.get("group_role") == "take_profit"
                if linked_oco:
                    _add(protective_parent, role="take_profit",
                         client_order_id=protective_client_id, default_tif="day")
                for child in event.get("child_orders") or []:
                    child_role = (
                        str(child.get("order_role") or "unknown").strip().lower()
                        if isinstance(child, dict)
                        else "unknown"
                    )
                    if child_role == "unknown" and isinstance(child, dict):
                        child_type = _normalized_text(
                            child.get("order_type") or child.get("type")
                        )
                        if "stop" in child_type:
                            child_role = "stop_loss"
                        elif child_type == "limit":
                            child_role = "take_profit"
                    # The broker may assign the linked stop its own client ID.
                    if (linked_oco and child_role == "stop_loss"
                            and protective_parent.get("group_id")
                            and child.get("group_id") == protective_parent["group_id"]):
                        child = {**child, "client_order_id": protective_client_id}
                    _add(
                        child,
                        role=child_role,
                        client_order_id=protective_client_id,
                        default_tif="day",
                        # Reconstruct the OCO relationship from its enclosing event.
                        # Older snapshots incorrectly referenced the entry-order ID.
                        parent_order_id=protective_parent_id,
                    )

            elif event_type == "unprotected_position_emergency_flatten_submitted":
                _add(
                    event.get("emergency_close_order"),
                    role="emergency_cleanup",
                    client_order_id=None,
                    default_tif="day",
                )

            elif event_type == "order_state":
                snapshot = event.get("order")
                if not isinstance(snapshot, dict) or not snapshot.get("order_id"):
                    continue
                order_id = str(snapshot["order_id"])
                if order_id not in records:
                    continue
                previous = records[order_id]
                previous_role = previous.get("order_role", "unknown")
                reported_role = str(snapshot.get("order_role") or "unknown").strip().lower()
                time_in_force = str(
                    snapshot.get("time_in_force") or previous.get("time_in_force") or "day"
                ).strip().lower()
                client_order_id = previous.get("client_order_id") or snapshot.get("client_order_id")
                allowed_tif = {"day", "ioc"} if previous_role == "entry" else {"day"}
                if time_in_force not in allowed_tif and client_order_id:
                    excluded_client_ids.add(str(client_order_id))
                records[order_id] = {
                    **previous,
                    **snapshot,
                    "order_id": order_id,
                    "order_role": (
                        reported_role
                        if reported_role in {"entry", *EXIT_ROLES}
                        else previous_role
                    ),
                    "time_in_force": time_in_force,
                    "client_order_id": client_order_id,
                }

            elif event_type in {"eod_close_order_submitted", "flatten_close_order_submitted"}:
                if event.get("owner") != "money_mintter":
                    continue
                time_in_force = str(event.get("time_in_force") or "day").strip().lower()
                if time_in_force != "day":
                    continue
                raw_order_id = event.get("order_id")
                if not raw_order_id:
                    continue
                order_id = str(raw_order_id)
                records[order_id] = {
                    **records.get(order_id, {}),
                    "order_id": order_id,
                    "symbol": event.get("symbol") or records.get(order_id, {}).get("symbol"),
                    "order_role": str(
                        event.get("order_role")
                        or (
                            "eod_liquidation"
                            if event_type == "eod_close_order_submitted"
                            else "emergency_cleanup"
                        )
                    ),
                    "status": event.get("broker_status") or records.get(order_id, {}).get("status", "unknown"),
                    "time_in_force": time_in_force,
                    "filled_qty": records.get(order_id, {}).get("filled_qty", "0"),
                }

        return {
            order_id: record
            for order_id, record in records.items()
            if record.get("client_order_id") not in excluded_client_ids
            and (
                str(record.get("time_in_force") or "day").strip().lower() in {"day", "ioc"}
                if record.get("order_role") == "entry"
                else str(record.get("time_in_force") or "day").strip().lower() == "day"
            )
        }

    def unowned_legacy_close_order_ids(self) -> list[str]:
        """Find unresolved close orders from pre-ownership-aware cleanup versions."""
        terminal = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day"}
        status_by_id: dict[str, str] = {}
        legacy_ids: set[str] = set()
        for event in self.read_events():
            event_type = event.get("event_type")
            if event_type in {"eod_close_order_submitted", "flatten_close_order_submitted"}:
                order_id = str(event.get("order_id") or "")
                if order_id and event.get("owner") != "money_mintter":
                    legacy_ids.add(order_id)
                    status_by_id[order_id] = str(event.get("broker_status") or "unknown").strip().lower()
            elif event_type == "order_state":
                snapshot = event.get("order")
                if isinstance(snapshot, dict) and snapshot.get("order_id"):
                    order_id = str(snapshot["order_id"])
                    if order_id in legacy_ids:
                        status_by_id[order_id] = str(snapshot.get("status") or "unknown").strip().lower()
        return sorted(order_id for order_id in legacy_ids if status_by_id.get(order_id) not in terminal)

    def settled(self) -> bool:
        """A flat broker snapshot cannot settle missing order or fill evidence."""
        self.closed_trade_outcomes(require_reconciled=True)
        return (not self.has_unresolved_entry_intents()
                and not self.has_unresolved_protection_intents()
                and not self.unowned_legacy_close_order_ids()
                and not self.owned_position_quantities()
                and all(r.get("status") in TERMINAL_ORDER_STATUSES
                        for r in self.owned_order_records().values()))

    def setup_states(self) -> dict[str, str]:
        """Project versioned paper attempts. An ambiguous write remains reserved."""
        attempts = {}
        states = {}
        for event in self.read_events():
            kind = event["event_type"]
            cid = event.get("client_order_id")
            if kind == "entry_intent" and event.get("setup_id"):
                key = event["setup_id"]
                if (event.get("plan_version") != 1 or not isinstance(key, str)
                        or not key.startswith("morning.v1/") or not isinstance(cid, str)
                        or not cid.startswith(MONEY_MINTTER_CLIENT_ORDER_PREFIX)):
                    raise ValueError("Unrecognized setup identity")
                if cid in attempts and attempts[cid] != key:
                    raise ValueError("Conflicting setup ownership")
                if key in states and cid not in attempts:
                    raise ValueError("Repeated order for the same setup")
                attempts[cid] = key
                states.setdefault(key, "reserved")
            elif cid in attempts:
                key = attempts[cid]
                if kind == "entry_order_finalized":
                    order = event.get("entry_order") or {}
                    filled = Decimal(str(order.get("filled_qty", event.get("filled_qty"))))
                    if not filled.is_finite() or filled < 0:
                        raise ValueError("Invalid fill quantity")
                    if filled > 0:
                        states[key] = "filled"
                    elif states[key] != "filled":
                        states[key] = "empty"
                elif kind in {"entry_submission_aborted", "entry_submission_rejected", "entry_order_unfilled"}:
                    if states[key] != "filled":
                        states[key] = "empty"
        return states

    def has_unresolved_entry_intents(
        self,
        client_order_prefix: str | tuple[str, ...] = MONEY_MINTTER_CLIENT_ORDER_PREFIX,
    ) -> bool:
        """Return True while an MM entry intent lacks a terminal broker outcome."""
        intents: set[str] = set()
        resolved: set[str] = set()
        for event in self.read_events():
            client_order_id = event.get("client_order_id")
            if (
                not isinstance(client_order_id, str)
                or not client_order_id.startswith(client_order_prefix)
            ):
                continue
            event_type = event.get("event_type")
            if event_type == "entry_intent":
                intents.add(client_order_id)
            elif event_type in {
                "entry_submission_aborted",
                "entry_submission_rejected",
                "entry_order_submitted",
                "entry_order_recovered",
                "entry_order_finalized",
                "entry_order_unfilled",
            }:
                resolved.add(client_order_id)
        return bool(intents - resolved)

    def has_unresolved_protection_intents(
        self,
        client_order_prefix: str | tuple[str, ...] = MONEY_MINTTER_CLIENT_ORDER_PREFIX,
    ) -> bool:
        """Return True for unresolved protection or market close submissions."""
        intents: set[str] = set()
        resolved: set[str] = set()
        for event in self.read_events():
            client_order_id = event.get("client_order_id")
            if (
                not isinstance(client_order_id, str)
                or not client_order_id.startswith(client_order_prefix)
            ):
                continue
            event_type = event.get("event_type")
            if event_type in {"protective_order_intent", "emergency_close_intent"}:
                intents.add(client_order_id)
            elif (event_type in PROTECTION_RESOLUTIONS
                  or event_type == "unprotected_position_emergency_flatten_submitted"):
                resolved.add(client_order_id)
        return bool(intents - resolved)

    def owned_position_quantities(
        self,
        client_order_prefix: str | tuple[str, ...] = MONEY_MINTTER_CLIENT_ORDER_PREFIX,
    ) -> dict[str, Decimal]:
        """Return signed net filled quantities for MM-owned orders only.

        Refuse to guess when a fill is malformed or broker-filled quantity exceeds
        the fill activity persisted in this journal.
        """
        records = self.owned_order_records(client_order_prefix)
        roles = {
            order_id: str(record.get("order_role", "unknown"))
            for order_id, record in records.items()
        }
        recognized_roles = {"entry", *EXIT_ROLES}
        inventory: dict[str, Decimal] = {}
        observed_by_order: dict[str, Decimal] = {}
        seen_fill_ids: set[str] = set()

        for event in self.read_events():
            if event.get("event_type") != "fill":
                continue
            order_id = str(event.get("order_id", ""))
            if order_id not in records:
                continue
            if roles.get(order_id, "unknown") not in recognized_roles:
                raise ValueError(f"Money Mintter fill has an unknown order role: {order_id}")

            fill_id = str(event.get("fill_id", "")).strip()
            if not fill_id:
                raise ValueError(f"Money Mintter fill has no fill_id: {order_id}")
            if fill_id in seen_fill_ids:
                continue
            seen_fill_ids.add(fill_id)

            symbol = str(event.get("symbol") or records[order_id].get("symbol") or "").strip().upper()
            side = str(event.get("side", "")).strip().lower()
            quantity = _decimal(event.get("qty"))
            side_sign = TRADE_ACTIVITY_SIDE_SIGNS.get(side)
            if (
                not symbol
                or side_sign is None
                or not quantity.is_finite()
                or quantity <= 0
            ):
                raise ValueError(
                    f"Money Mintter fill is incomplete, invalid, or has an unsupported "
                    f"Alpaca activity side {side!r}: {order_id}"
                )

            signed_quantity = quantity * side_sign
            inventory[symbol] = inventory.get(symbol, Decimal("0")) + signed_quantity
            observed_by_order[order_id] = observed_by_order.get(order_id, Decimal("0")) + quantity

        tolerance = Decimal("0.00000001")
        for order_id, record in records.items():
            expected_filled = _decimal(record.get("filled_qty") or "0")
            if not expected_filled.is_finite() or expected_filled < 0:
                raise ValueError(f"Invalid broker filled quantity for Money Mintter order {order_id}")
            observed_filled = observed_by_order.get(order_id, Decimal("0"))
            if expected_filled > observed_filled + tolerance:
                raise FillReportingLag(
                    f"Money Mintter fills are not fully reconciled for order {order_id}: "
                    f"broker={expected_filled}, journal={observed_filled}"
                )

        return {
            symbol: quantity
            for symbol, quantity in inventory.items()
            if abs(quantity) > tolerance
        }

    def emergency_exit_for(self, entry_id: str, symbol: str, qty: Decimal) -> str | None:
        """Match one fully closed entry to a single owned emergency exit by FIFO fills."""
        if symbol in self.owned_position_quantities():
            return None
        trades = [t for t in self.closed_trade_outcomes() if t["entry_order_id"] == entry_id]
        if len(trades) != 1:
            return None
        trade = trades[0]
        if (trade["symbol"] != symbol or Decimal(str(trade["quantity"])) != qty
                or len(trade["exit_order_ids"]) != 1):
            return None
        close_id, = trade["exit_order_ids"]
        records = self.owned_order_records()
        entry, close = records[entry_id], records[close_id]
        if (entry.get("order_role") != "entry" or close.get("order_role") != "emergency_cleanup"
                or any(r.get("symbol") != symbol or _decimal(r.get("filled_qty")) != qty
                       for r in (entry, close))
                or close.get("status") != "filled"):
            return None
        events = self.read_events()
        if not any(e.get("event_type") == "flatten_close_order_submitted"
                   and e.get("owner") == "money_mintter" and e.get("symbol") == symbol
                   and e.get("order_role") == "emergency_cleanup" and e.get("order_id") == close_id
                   for e in events):
            return None
        if any(not e.get("transaction_time") or e.get("symbol") != symbol
               for e in events if e.get("event_type") == "fill"
               and e.get("order_id") in (entry_id, close_id)):
            return None
        return close_id

    def closed_trade_outcomes(
        self,
        *,
        require_reconciled: bool = False,
    ) -> list[dict[str, Any]]:
        """Return FIFO-matched closed trades from Money Mintter-owned broker fills.

        Modelled round-trip costs remain estimates. Alpaca account-level FEE activities
        are reported separately because they cannot always be attributed to a trade.

        With require_reconciled=True, reject unresolved order intents, unowned legacy
        close orders, broker/fill quantity mismatches, and ambiguous fill records.
        This mode is intended for risk brakes, which must never interpret missing
        accounting evidence as a clean loss-streak reset.
        """
        if require_reconciled:
            if self.has_unresolved_entry_intents():
                raise ValueError("unresolved Money Mintter entry intents remain")
            if self.has_unresolved_protection_intents():
                raise ValueError("unresolved Money Mintter protective-order intents remain")
            legacy_close_ids = self.unowned_legacy_close_order_ids()
            if legacy_close_ids:
                raise ValueError(
                    "unresolved legacy close orders remain: " + ", ".join(legacy_close_ids)
                )
            # Validates fill IDs, sides, quantities, order ownership and reported
            # broker-filled quantities before any realised outcome is used for risk.
            self.owned_position_quantities()

        records = self.owned_order_records()
        if not records:
            return []

        def _invalid_outcomes(reason: str) -> list[dict[str, Any]]:
            if require_reconciled:
                raise ValueError(f"Cannot derive reconciled closed-trade outcomes: {reason}")
            return []
        roles = {
            order_id: str(record.get("order_role", "unknown"))
            for order_id, record in records.items()
        }

        cost_model_by_client_id: dict[str, dict[str, Decimal]] = {}
        for event in self.read_events():
            client_id = event.get("client_order_id")
            if event.get("event_type") not in {"entry_intent","entry_repriced"} or not isinstance(client_id, str):
                continue
            model: dict[str, Decimal] = {}
            for field_name in (
                "estimated_round_trip_cost_per_share_usd",
                "estimated_commission_per_order_usd",
                "estimated_commission_per_share_usd",
                "estimated_exit_spread_per_share_usd",
                "estimated_exit_slippage_per_share_usd",
            ):
                if event.get(field_name) is None:
                    continue
                value = _decimal(event.get(field_name))
                if value.is_finite() and value >= 0:
                    model[field_name] = value
            if model:
                cost_model_by_client_id[client_id] = model

        fills_by_id: dict[str, dict[str, Any]] = {}
        for event in self.read_events():
            if event.get("event_type") != "fill":
                continue
            fill_id = str(event.get("fill_id") or "").strip()
            order_id = str(event.get("order_id") or "")
            if fill_id and order_id in records:
                fills_by_id[fill_id] = event

        fills: list[tuple[datetime, dict[str, Any], str]] = []
        for event in fills_by_id.values():
            fill_time = self._event_time(event)
            order_id = str(event.get("order_id") or "")
            role = roles.get(order_id, "unknown")
            if require_reconciled and not event.get("transaction_time"):
                return _invalid_outcomes(
                    f"fill for order {order_id} lacks broker transaction_time"
                )
            if fill_time is None or role == "unknown":
                return _invalid_outcomes(
                    f"fill for order {order_id} has an invalid timestamp or unknown order role"
                )
            if role in {"entry", *EXIT_ROLES}:
                fills.append((fill_time, event, role))
        fills.sort(key=lambda item: item[0])

        inventory: dict[str, list[dict[str, Any]]] = {}
        trades: dict[str, dict[str, Any]] = {}
        outcomes: list[dict[str, Any]] = []
        tolerance = Decimal("0.00000001")

        for fill_time, event, role in fills:
            order_id = str(event.get("order_id") or "")
            symbol = str(
                event.get("symbol") or records[order_id].get("symbol") or ""
            ).strip().upper()
            side = str(event.get("side") or "").strip().lower()
            quantity = abs(_decimal(event.get("qty")))
            price = _decimal(event.get("price"))
            side_sign = TRADE_ACTIVITY_SIDE_SIGNS.get(side)
            if (
                not symbol
                or side_sign is None
                or not quantity.is_finite()
                or quantity <= 0
                or not price.is_finite()
                or price <= 0
            ):
                return _invalid_outcomes(
                    f"fill for order {order_id} has invalid symbol, side, quantity or price"
                )

            if role == "entry":
                client_id = str(records[order_id].get("client_order_id") or "")
                trade = trades.setdefault(
                    order_id,
                    {
                        "entry_order_id": order_id,
                        "exit_order_ids": set(),
                        "exit_sizes": {},
                        "symbol": symbol,
                        "side": "long" if side_sign > 0 else "short",
                        "opened_quantity": Decimal("0"),
                        "remaining_quantity": Decimal("0"),
                        "realized_gross_pnl_usd": Decimal("0"),
                        "closed_at": None,
                        "estimated_cost_model": cost_model_by_client_id.get(client_id),
                    },
                )
                if trade["symbol"] != symbol or (trade["side"] == "long") != (side_sign > 0):
                    return _invalid_outcomes(
                        f"entry fills for order {order_id} change symbol or direction"
                    )
                trade["opened_quantity"] += quantity
                trade["remaining_quantity"] += quantity
                inventory.setdefault(symbol, []).append(
                    {
                        "signed_quantity": quantity * side_sign,
                        "entry_price": price,
                        "trade": trade,
                    }
                )
                continue

            remaining = quantity
            lots = inventory.setdefault(symbol, [])
            while remaining > tolerance:
                matching_index = next(
                    (
                        index for index, lot in enumerate(lots)
                        if lot["signed_quantity"] * side_sign < 0
                    ),
                    None,
                )
                if matching_index is None:
                    return _invalid_outcomes(
                        f"exit fill for order {order_id} has no matching Money Mintter entry lot"
                    )
                lot = lots[matching_index]
                matched = min(remaining, abs(lot["signed_quantity"]))
                trade = lot["trade"]
                trade["exit_order_ids"].add(order_id)
                sizes = trade["exit_sizes"]
                sizes[order_id] = sizes.get(order_id, Decimal(0)) + matched
                if lot["signed_quantity"] > 0:
                    trade_pnl = (price - lot["entry_price"]) * matched
                else:
                    trade_pnl = (lot["entry_price"] - price) * matched
                trade["realized_gross_pnl_usd"] += trade_pnl
                trade["remaining_quantity"] -= matched
                trade["closed_at"] = fill_time
                lot["signed_quantity"] += (
                    -matched if lot["signed_quantity"] > 0 else matched
                )
                remaining -= matched
                if abs(lot["signed_quantity"]) <= tolerance:
                    lots.pop(matching_index)

                if trade["remaining_quantity"] <= tolerance:
                    cost_model = trade["estimated_cost_model"] or {}
                    has_component_model = (
                        "estimated_commission_per_order_usd" in cost_model
                        and "estimated_commission_per_share_usd" in cost_model
                        and "estimated_exit_spread_per_share_usd" in cost_model
                        and "estimated_exit_slippage_per_share_usd" in cost_model
                    )
                    cost_per_share = cost_model.get("estimated_round_trip_cost_per_share_usd")
                    cost_available = has_component_model or cost_per_share is not None
                    if has_component_model:
                        commission = sum(
                            max(cost_model["estimated_commission_per_order_usd"],
                                cost_model["estimated_commission_per_share_usd"] * size)
                            for size in (trade["opened_quantity"], *trade["exit_sizes"].values())
                        )
                        exit_costs = trade["opened_quantity"] * (
                            cost_model["estimated_exit_spread_per_share_usd"]
                            + cost_model["estimated_exit_slippage_per_share_usd"]
                        )
                        estimated_cost = commission + exit_costs
                    elif cost_per_share is not None:
                        estimated_cost = cost_per_share * trade["opened_quantity"]
                    else:
                        estimated_cost = Decimal("0")
                    gross = trade["realized_gross_pnl_usd"]
                    outcomes.append(
                        {
                            "entry_order_id": trade["entry_order_id"],
                            "exit_order_ids": sorted(trade["exit_order_ids"]),
                            "symbol": trade["symbol"],
                            "side": trade["side"],
                            "quantity": float(trade["opened_quantity"]),
                            "closed_at": trade["closed_at"],
                            "realized_gross_pnl_usd": round(float(gross), 4),
                            "estimated_round_trip_cost_usd": round(float(estimated_cost), 4),
                            "estimated_net_pnl_usd": round(float(gross - estimated_cost), 4),
                            "estimated_cost_available": cost_available,
                        }
                    )
                    trades.pop(str(lot["trade"]["entry_order_id"]), None)

        outcomes.sort(key=lambda item: item["closed_at"])
        return outcomes

    def classify_exit(self, symbol: str) -> str:
        """Classify the most recent exit only when it follows the latest known entry."""
        normalized = str(symbol).strip().upper()
        events = self.read_events()
        order_roles = self._order_role_index(events)

        latest_entry_time: datetime | None = None
        exits: list[tuple[datetime, str]] = []
        for event in events:
            if event.get("event_type") != "fill":
                continue
            if str(event.get("symbol", "")).strip().upper() != normalized:
                continue
            event_time = self._event_time(event)
            if event_time is None:
                continue
            role = order_roles.get(str(event.get("order_id", "")), "unknown")
            if role == "entry":
                if latest_entry_time is None or event_time > latest_entry_time:
                    latest_entry_time = event_time
            elif role in EXIT_ROLES:
                exits.append((event_time, role))

        if not exits:
            return "external_or_unattributed"
        exits.sort(key=lambda item: item[0])
        latest_exit_time, latest_exit_role = exits[-1]
        if latest_entry_time is not None and latest_exit_time <= latest_entry_time:
            return "external_or_unattributed"
        return latest_exit_role

    def summarize_session(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> dict[str, Any]:
        """Compute matched-fill gross P&L; report broker fee activities separately."""
        if start_utc.tzinfo is None or start_utc.utcoffset() is None:
            raise ValueError("start_utc must be timezone-aware")
        if end_utc.tzinfo is None or end_utc.utcoffset() is None:
            raise ValueError("end_utc must be timezone-aware")
        start = start_utc.astimezone(timezone.utc)
        end = end_utc.astimezone(timezone.utc)
        if end < start:
            raise ValueError("end_utc must not precede start_utc")

        events = self.read_events()
        order_roles = self._order_role_index(events)

        unique_fills: dict[str, dict[str, Any]] = {}
        for event in events:
            if event.get("event_type") != "fill":
                continue
            fill_id = str(event.get("fill_id", "")).strip()
            if fill_id:
                unique_fills[fill_id] = event

        fills = []
        unattributed_fill_count = 0
        for event in unique_fills.values():
            order_id = str(event.get("order_id", ""))
            role = order_roles.get(order_id, "unknown")
            fill_time = self._event_time(event)
            if fill_time is None:
                # Without a trustworthy timestamp, the fill cannot be assigned to
                # the reporting window or safely excluded from it.
                unattributed_fill_count += 1
                continue
            if role not in {"entry", *EXIT_ROLES}:
                if start <= fill_time <= end:
                    unattributed_fill_count += 1
                continue
            fills.append((fill_time, event, role))
        fills.sort(key=lambda item: item[0])

        inventory: dict[str, list[dict[str, Any]]] = {}
        realized = Decimal("0")
        matched_exit_quantity = Decimal("0")
        unmatched_exit_quantity = Decimal("0")
        closing_fill_count = 0
        session_fill_count = 0

        for fill_time, event, role in fills:
            symbol = str(event.get("symbol", "")).strip().upper()
            side = str(event.get("side", "")).strip().lower()
            quantity = abs(_decimal(event.get("qty")))
            price = _decimal(event.get("price"))
            side_sign = TRADE_ACTIVITY_SIDE_SIGNS.get(side)
            if (
                not symbol
                or side_sign is None
                or not quantity.is_finite()
                or quantity <= 0
                or not price.is_finite()
                or price <= 0
            ):
                # Do not silently omit a broker-reported fill with an unknown side.
                # Its direction is required to calculate matched P&L safely.
                if start <= fill_time <= end:
                    unattributed_fill_count += 1
                continue
            if start <= fill_time <= end:
                session_fill_count += 1

            signed_quantity = quantity * side_sign
            lots = inventory.setdefault(symbol, [])
            if role == "entry":
                lots.append({
                    "signed_quantity": signed_quantity,
                    "entry_price": price,
                })
                continue
            if role not in EXIT_ROLES:
                continue

            if start <= fill_time <= end:
                closing_fill_count += 1
            remaining = quantity
            while remaining > 0:
                matching_index = next(
                    (
                        index for index, lot in enumerate(lots)
                        if lot["signed_quantity"] * signed_quantity < 0
                    ),
                    None,
                )
                if matching_index is None:
                    if start <= fill_time <= end:
                        unmatched_exit_quantity += remaining
                    break

                lot = lots[matching_index]
                open_quantity = abs(lot["signed_quantity"])
                matched = min(remaining, open_quantity)
                if lot["signed_quantity"] > 0:
                    trade_pnl = (price - lot["entry_price"]) * matched
                else:
                    trade_pnl = (lot["entry_price"] - price) * matched
                if start <= fill_time <= end:
                    realized += trade_pnl
                    matched_exit_quantity += matched

                lot["signed_quantity"] += matched if lot["signed_quantity"] < 0 else -matched
                remaining -= matched
                if lot["signed_quantity"] == 0:
                    lots.pop(matching_index)

        fee_events = []
        fee_net_amount = Decimal("0")
        for event in events:
            if event.get("event_type") != "fee_activity":
                continue
            event_time = self._event_time(event)
            if event_time is None or not (start <= event_time <= end):
                continue
            fee_events.append(event)
            fee_net_amount += _decimal(event.get("net_amount"))

        open_entry_quantity = sum(
            abs(lot["signed_quantity"])
            for symbol_lots in inventory.values()
            for lot in symbol_lots
        )
        pnl_coverage_status = (
            "complete_for_recorded_closed_trades"
            if (
                unattributed_fill_count == 0
                and unmatched_exit_quantity == 0
                and open_entry_quantity == 0
                and fills
            )
            else "open_or_unmatched_records"
        )

        return {
            "realized_gross_pnl_usd": round(float(realized), 2),
            "matched_exit_quantity": float(matched_exit_quantity),
            "unmatched_exit_quantity": float(unmatched_exit_quantity),
            "open_entry_quantity_after_session": float(open_entry_quantity),
            "unattributed_fill_count": unattributed_fill_count,
            "closing_fill_count": closing_fill_count,
            "fill_count_in_session": session_fill_count,
            "pnl_coverage_status": pnl_coverage_status,
            "fee_activity_net_amount_usd": (
                round(float(fee_net_amount), 2) if fee_events else None
            ),
            "fee_activity_count": len(fee_events),
            "net_pnl_usd": None,
            "net_pnl_status": "not_calculated",
        }
