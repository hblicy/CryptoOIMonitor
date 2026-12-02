from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import cache
import hashlib
import json
import logging
import math
from typing import Any, Callable, Protocol

from .domain import TRADE_ENTRY_OI_TO_MARKET_CAP_RATIO
from .trading import (
    LONG,
    Candle,
    FIFTEEN_MINUTES_MILLISECONDS,
    INITIAL_RISK_ATR,
    REQUIRED_CLOSED_CANDLES,
    TradeIndicators,
    TradeSetup,
    entry_reasons,
    dynamic_cooldown_candles,
    evaluate_trade_setup,
    exit_reasons,
    stop_long_reasons,
    take_profit_targets,
    trade_indicators,
    update_trailing_stop,
)


MAX_KLINE_WORKERS = 8
LEGACY_SHORT_STATE = "short"
STOP_LONG = "stop_long"
CAN_LONG = "can_long"
EXIT_LONG = "exit_long"
RESUME_LONG = "resume_long"
KLINE_ERROR = "kline_error"
NO_ADD = "no_add"
REENTRY_COOLDOWN = "reentry_cooldown"
TAKE_PROFIT_UPDATE = "take_profit_update"
PROTECTION_NOTIFICATION_ATR = 0.5
MARKET_SNAPSHOT_TOLERANCE_SECONDS = 5 * 60
TRADE_CONDITION_LIST_INTERVAL = timedelta(hours=1)
LOGGER = logging.getLogger(__name__)
KlineBackfillLoader = Callable[[str, list[Candle], int], list[Candle]]


@dataclass(frozen=True)
class TradeSignalDispatchFailure:
    canonical_symbol: str
    message: str


@dataclass(frozen=True)
class TradeSignalState:
    status: str
    entry_price: float | None = None
    stop_loss: float | None = None
    cooldown_until_candle_close_time: int | None = None
    entry_atr: float | None = None
    highest_close: float | None = None
    last_processed_candle_close_time: int | None = None
    binance_symbol: str | None = None
    position_id: str | None = None
    last_notified_stop_loss: float | None = None
    notified_tp_stage: int = 0
    funding_decay_notified: bool = False
    oi_decay_notified: bool = False


@dataclass(frozen=True)
class TradeSignalEvent:
    event_type: str
    canonical_symbol: str
    candle_close_time: int | None
    rsi: float | None
    close: float | None
    ema200: float | None
    oi_to_market_cap: float | None
    entry_price: float | None = None
    stop_loss: float | None = None
    atr: float | None = None
    reasons: tuple[str, ...] = ()
    previous_rsi: float | None = None
    previous_close: float | None = None
    previous_ema200: float | None = None
    quote_volume: float | None = None
    previous_quote_volume: float | None = None
    aggregate_oi_usd: float | None = None
    previous_aggregate_oi_usd: float | None = None
    ema200_slope_reference: float | None = None
    average_quote_volume: float | None = None
    adjusted_aggregate_oi: float | None = None
    previous_adjusted_aggregate_oi: float | None = None
    cooldown_candles: int | None = None
    funding_rate: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "canonical_symbol": self.canonical_symbol,
            "candle_close_time": self.candle_close_time,
            "rsi": self.rsi,
            "close": self.close,
            "ema200": self.ema200,
            "oi_to_market_cap": self.oi_to_market_cap,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "atr": self.atr,
            "reasons": list(self.reasons),
            "previous_rsi": self.previous_rsi,
            "previous_close": self.previous_close,
            "previous_ema200": self.previous_ema200,
            "quote_volume": self.quote_volume,
            "previous_quote_volume": self.previous_quote_volume,
            "aggregate_oi_usd": self.aggregate_oi_usd,
            "previous_aggregate_oi_usd": self.previous_aggregate_oi_usd,
            "ema200_slope_reference": self.ema200_slope_reference,
            "average_quote_volume": self.average_quote_volume,
            "adjusted_aggregate_oi": self.adjusted_aggregate_oi,
            "previous_adjusted_aggregate_oi": self.previous_adjusted_aggregate_oi,
            "cooldown_candles": self.cooldown_candles,
            "funding_rate": self.funding_rate,
        }


@dataclass(frozen=True)
class TradeConditionScan:
    status: str
    canonical_symbol: str
    candle_close_time: int | None
    rsi: float | None
    close: float | None
    ema200: float | None
    oi_to_market_cap: float | None
    reasons: tuple[str, ...] = ()
    error: str | None = None
    previous_rsi: float | None = None
    previous_close: float | None = None
    previous_ema200: float | None = None
    quote_volume: float | None = None
    previous_quote_volume: float | None = None
    aggregate_oi_usd: float | None = None
    previous_aggregate_oi_usd: float | None = None
    ema200_slope_reference: float | None = None
    average_quote_volume: float | None = None
    adjusted_aggregate_oi: float | None = None
    previous_adjusted_aggregate_oi: float | None = None
    funding_rate: float | None = None
    entry_price: float | None = None
    protection_price: float | None = None
    unrealized_return: float | None = None
    unrealized_r: float | None = None
    next_take_profit_price: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "canonical_symbol": self.canonical_symbol,
            "candle_close_time": self.candle_close_time,
            "rsi": self.rsi,
            "close": self.close,
            "ema200": self.ema200,
            "oi_to_market_cap": self.oi_to_market_cap,
            "reasons": list(self.reasons),
            "error": self.error,
            "previous_rsi": self.previous_rsi,
            "previous_close": self.previous_close,
            "previous_ema200": self.previous_ema200,
            "quote_volume": self.quote_volume,
            "previous_quote_volume": self.previous_quote_volume,
            "aggregate_oi_usd": self.aggregate_oi_usd,
            "previous_aggregate_oi_usd": self.previous_aggregate_oi_usd,
            "ema200_slope_reference": self.ema200_slope_reference,
            "average_quote_volume": self.average_quote_volume,
            "adjusted_aggregate_oi": self.adjusted_aggregate_oi,
            "previous_adjusted_aggregate_oi": self.previous_adjusted_aggregate_oi,
            "funding_rate": self.funding_rate,
            "entry_price": self.entry_price,
            "protection_price": self.protection_price,
            "unrealized_return": self.unrealized_return,
            "unrealized_r": self.unrealized_r,
            "next_take_profit_price": self.next_take_profit_price,
        }


@dataclass(frozen=True)
class TradeSignalDispatchResult:
    events: tuple[str, ...]
    failures: tuple[TradeSignalDispatchFailure, ...]
    details: tuple[TradeSignalEvent, ...] = ()
    scans: tuple[TradeConditionScan, ...] = ()


@dataclass(frozen=True)
class TradeConditionScanResult:
    scans: tuple[TradeConditionScan, ...]
    failures: tuple[TradeSignalDispatchFailure, ...]
    state_updates: tuple[tuple[str, TradeSignalState], ...] = ()


@dataclass(frozen=True)
class TradeConditionListState:
    can_long: tuple[str, ...]
    stop_long: tuple[str, ...]
    exit_long: tuple[str, ...]
    last_sent_at: datetime | None


class TradeConditionListStateStore(Protocol):
    def get_trade_condition_list_state(self) -> TradeConditionListState: ...

    def set_trade_condition_list_state(self, state: TradeConditionListState) -> None: ...

    def notification_was_delivered(self, event_id: str) -> bool: ...

    def mark_notification_delivered(self, event_id: str) -> None: ...


class TradeConditionListNotifier(Protocol):
    def send_trade_condition_list(
        self,
        can_long: tuple[str, ...],
        exit_long: tuple[str, ...],
        periodic: bool,
    ) -> None: ...


class TradeSignalStateStore(Protocol):
    def apply_pending_trade_signal_states(self) -> None: ...

    def list_trade_signal_states(self) -> dict[str, TradeSignalState]: ...

    def get_trade_signal_state(
        self, canonical_symbol: str
    ) -> TradeSignalState | None: ...

    def set_trade_signal_state(
        self, canonical_symbol: str, state: TradeSignalState
    ) -> None: ...

    def clear_trade_signal_state(self, canonical_symbol: str) -> None: ...

    def notification_was_delivered(self, event_id: str) -> bool: ...

    def mark_notification_delivered(self, event_id: str) -> None: ...

    def mark_trade_notification_delivered(
        self, event_id: str, canonical_symbol: str, state: TradeSignalState
    ) -> None: ...

    def mark_trade_notification_state_applied(self, event_id: str) -> None: ...


class TradeSignalNotifier(Protocol):
    def send_trade_signal(
        self,
        signal: TradeSetup,
        comparison: dict[str, Any],
        previous_aggregate_oi_usd: float,
        event_type: str,
    ) -> None: ...

    def send_exit_long(
        self,
        comparison: dict[str, Any],
        indicators: TradeIndicators,
        state: TradeSignalState,
        reasons: tuple[str, ...],
        cooldown_candles: int,
    ) -> None: ...

    def send_take_profit_update(
        self, event: TradeSignalEvent, state: TradeSignalState
    ) -> None: ...


def _deliver_notification_once(
    store: TradeConditionListStateStore | TradeSignalStateStore,
    event_id: str,
    sender: Callable[[], None],
) -> bool:
    if store.notification_was_delivered(event_id):
        LOGGER.info("Skipping previously delivered notification %s", event_id)
        return False
    sender()
    store.mark_notification_delivered(event_id)
    return True


def _deliver_trade_notification_once(
    store: TradeSignalStateStore,
    event_id: str,
    canonical_symbol: str,
    next_state: TradeSignalState,
    sender: Callable[[], None],
) -> bool:
    if store.notification_was_delivered(event_id):
        LOGGER.info("Skipping previously delivered notification %s", event_id)
        return False
    sender()
    store.mark_trade_notification_delivered(
        event_id, canonical_symbol, next_state
    )
    return True


def _position_lifecycle_id(
    canonical_symbol: str, state: TradeSignalState
) -> str:
    if state.position_id is not None:
        return state.position_id
    return ":".join(
        (
            "legacy",
            canonical_symbol,
            repr(state.entry_price),
            repr(state.entry_atr),
        )
    )


def _trade_notification_event_id(
    event_type: str,
    canonical_symbol: str,
    *,
    state: TradeSignalState | None = None,
    candle_close_time: int | None = None,
) -> str:
    lifecycle = (
        _position_lifecycle_id(canonical_symbol, state)
        if state is not None
        else str(candle_close_time)
    )
    return f"trade:{event_type}:{canonical_symbol}:{lifecycle}"


def _condition_list_notification_event_id(
    event: str,
    previous: TradeConditionListState,
    can_long: tuple[str, ...],
    exit_long: tuple[str, ...],
) -> str:
    payload = json.dumps(
        {
            "event": event,
            "previous_sent_at": (
                None
                if previous.last_sent_at is None
                else previous.last_sent_at.isoformat()
            ),
            "can_long": can_long,
            "exit_long": exit_long,
        },
        ensure_ascii=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"trade-condition-list:{digest}"

def dispatch_trade_condition_list(
    scans: tuple[TradeConditionScan, ...],
    store: TradeConditionListStateStore,
    notifier: TradeConditionListNotifier,
    now: datetime,
) -> str | None:
    can_long = tuple(
        sorted(
            {
                scan.canonical_symbol
                for scan in scans
                if scan.status == CAN_LONG
            }
        )
    )
    stop_long = tuple(
        sorted(
            {
                scan.canonical_symbol
                for scan in scans
                if scan.status == STOP_LONG
            }
        )
    )
    exit_long = tuple(
        sorted(
            {
                scan.canonical_symbol
                for scan in scans
                if scan.status == EXIT_LONG
            }
        )
    )
    previous = store.get_trade_condition_list_state()
    has_new_symbols = bool(
        set(can_long) - set(previous.can_long)
        or set(exit_long) - set(previous.exit_long)
    )
    periodic = (
        previous.last_sent_at is None
        or now - previous.last_sent_at >= TRADE_CONDITION_LIST_INTERVAL
    )
    event = "updated" if has_new_symbols else "periodic" if periodic else None
    if event is not None:
        event_id = _condition_list_notification_event_id(
            event, previous, can_long, exit_long
        )
        _deliver_notification_once(
            store,
            event_id,
            lambda: notifier.send_trade_condition_list(
                can_long, exit_long, event == "periodic"
            ),
        )
        store.set_trade_condition_list_state(
            TradeConditionListState(can_long, stop_long, exit_long, now)
        )
    return event


def dispatch_trade_signals(
    snapshot: dict[str, Any],
    reference_snapshot: dict[str, Any] | None,
    kline_loader: Callable[[str], list[Candle]],
    store: TradeSignalStateStore,
    notifier: TradeSignalNotifier,
    *,
    backfill_loader: KlineBackfillLoader | None = None,
    decay_snapshot_loader: Callable[[datetime, timedelta], dict[str, Any] | None] | None = None,
) -> TradeSignalDispatchResult:
    store.apply_pending_trade_signal_states()
    complete = snapshot["complete"] is True
    reference_oi = _reference_oi_by_symbol(reference_snapshot)
    persisted_states = {
        symbol: _as_trade_signal_state(state)
        for symbol, state in store.list_trade_signal_states().items()
    }
    position_states = dict(persisted_states)
    comparisons_by_symbol = {
        comparison["canonical_symbol"]: comparison
        for comparison in snapshot["comparisons"]
    }
    state_failures: list[TradeSignalDispatchFailure] = []
    state_failures_by_symbol: dict[str, TradeSignalDispatchFailure] = {}
    candidates: list[tuple[dict[str, Any], TradeSignalState | None]] = []
    for comparison in snapshot["comparisons"]:
        canonical_symbol = comparison["canonical_symbol"]
        state = persisted_states.get(canonical_symbol)
        if state is not None and state.status == LEGACY_SHORT_STATE:
            store.clear_trade_signal_state(canonical_symbol)
            persisted_states.pop(canonical_symbol, None)
            state = None
        if state is not None:
            comparison = _with_persisted_binance_contract(comparison, state)
            state = _with_current_binance_symbol(comparison, state)
        ratio = comparison.get("oi_to_market_cap")
        if complete and (
            (
                ratio is not None
                and TRADE_ENTRY_OI_TO_MARKET_CAP_RATIO < ratio
            )
            or state is not None
        ):
            candidates.append((comparison, state))
        elif not complete and state is not None and state.status in {
            LONG,
            NO_ADD,
            REENTRY_COOLDOWN,
        }:
            candidates.append((comparison, state))

    for canonical_symbol, state in persisted_states.items():
        if (
            canonical_symbol in comparisons_by_symbol
            or state is None
            or state.status not in {LONG, NO_ADD}
        ):
            continue
        if state.binance_symbol is None:
            failure = TradeSignalDispatchFailure(
                canonical_symbol,
                "Persisted Binance symbol is missing for active risk checks",
            )
            LOGGER.error("%s: %s", canonical_symbol, failure.message)
            state_failures.append(failure)
            state_failures_by_symbol[canonical_symbol] = failure
        candidates.append(
            (
                {
                    "canonical_symbol": canonical_symbol,
                    "total_oi_usd": None,
                    "oi_to_market_cap": None,
                    "contracts": (
                        []
                        if state.binance_symbol is None
                        else [{"venue": "Binance", "symbol": state.binance_symbol}]
                    ),
                },
                state,
            )
        )

    candidate_comparisons = [
        comparison
        for comparison, _state in candidates
        if comparison["canonical_symbol"] not in state_failures_by_symbol
    ]
    candles_by_symbol, failures, failures_by_symbol = _load_trade_candles(
        candidate_comparisons,
        kline_loader,
        {comparison["canonical_symbol"]: state for comparison, state in candidates},
        backfill_loader,
    )
    failures = state_failures + failures
    failures_by_symbol = {**state_failures_by_symbol, **failures_by_symbol}
    scan_by_symbol: dict[str, TradeConditionScan] = {}
    scan_order: list[str] = []
    live_position_checks: dict[str, tuple[dict[str, Any], TradeIndicators, list[Candle]]] = {}

    @cache
    def load_decay_snapshot(close_time: int) -> dict[str, Any] | None:
        if decay_snapshot_loader is None:
            return None
        try:
            return decay_snapshot_loader(
                datetime.fromtimestamp(close_time / 1000, timezone.utc),
                timedelta(seconds=MARKET_SNAPSHOT_TOLERANCE_SECONDS),
            )
        except Exception:
            LOGGER.exception("无法读取 %s 收盘对应的轧空衰减快照", close_time)
            return None

    def set_scan(scan: TradeConditionScan) -> None:
        if scan.canonical_symbol not in scan_by_symbol:
            scan_order.append(scan.canonical_symbol)
        scan_by_symbol[scan.canonical_symbol] = scan

    def record_candidate_failure(
        canonical_symbol: str, error: Exception
    ) -> TradeSignalDispatchFailure:
        failure = TradeSignalDispatchFailure(
            canonical_symbol, f"{type(error).__name__}: {error}"
        )
        failures.append(failure)
        failures_by_symbol[canonical_symbol] = failure
        live_position_checks.pop(canonical_symbol, None)
        LOGGER.exception("Trade signal action failed for %s", canonical_symbol)
        return failure

    if complete:
        eligible_comparisons = [
            comparison
            for comparison in snapshot["comparisons"]
            if comparison.get("oi_to_market_cap") is not None
            and comparison["oi_to_market_cap"]
            > TRADE_ENTRY_OI_TO_MARKET_CAP_RATIO
        ]
        for scan in _build_trade_condition_scans(
            eligible_comparisons,
            reference_oi,
            candles_by_symbol,
            failures_by_symbol,
            {
                symbol
                for symbol, state in persisted_states.items()
                if state is not None and state.status in {LONG, NO_ADD}
            },
        ):
            set_scan(scan)

    dispatched: list[str] = []
    details: list[TradeSignalEvent] = []
    for comparison, state in candidates:
        canonical_symbol = comparison["canonical_symbol"]
        ratio = comparison.get("oi_to_market_cap")
        replay_candles = candles_by_symbol.get(canonical_symbol)
        if replay_candles is None:
            if state is not None and state != persisted_states.get(canonical_symbol):
                try:
                    store.set_trade_signal_state(canonical_symbol, state)
                except Exception as error:
                    record_candidate_failure(canonical_symbol, error)
            stop_reasons = _kline_independent_stop_reasons(comparison, complete)
            if (
                state is not None
                and state.status == LONG
                and stop_reasons
            ):
                set_scan(
                    _state_condition_scan(
                        comparison, None, STOP_LONG, stop_reasons
                    )
                )
                try:
                    next_state = replace(state, status=NO_ADD)
                    store.set_trade_signal_state(
                        canonical_symbol,
                        next_state,
                    )
                except Exception as error:
                    record_candidate_failure(canonical_symbol, error)
                    continue
                dispatched.append(STOP_LONG)
                details.append(
                    TradeSignalEvent(
                        STOP_LONG,
                        canonical_symbol,
                        None,
                        None,
                        None,
                        None,
                        ratio,
                        reasons=stop_reasons,
                    )
                )
            elif state is not None and canonical_symbol in failures_by_symbol:
                set_scan(
                    TradeConditionScan(
                        KLINE_ERROR,
                        canonical_symbol,
                        None,
                        None,
                        None,
                        None,
                        ratio,
                        aggregate_oi_usd=comparison.get("total_oi_usd"),
                        funding_rate=_comparison_funding_rate(comparison),
                        error=failures_by_symbol[canonical_symbol].message,
                    )
                )
            continue
        binance_symbol = _binance_symbol(comparison)
        candles = replay_candles[-REQUIRED_CLOSED_CANDLES:]
        indicators = trade_indicators(candles)
        original_state = persisted_states.get(canonical_symbol)
        cooldown_entry_floor: int | None = None
        if state is not None and state.status == REENTRY_COOLDOWN:
            if (
                state.cooldown_until_candle_close_time is not None
                and indicators.candle_close_time
                < state.cooldown_until_candle_close_time
            ):
                set_scan(
                    _state_condition_scan(
                        comparison,
                        indicators,
                        STOP_LONG,
                        ("reentry_cooldown_active",),
                    )
                )
                if state != original_state:
                    try:
                        store.set_trade_signal_state(canonical_symbol, state)
                    except Exception as error:
                        record_candidate_failure(canonical_symbol, error)
                continue
            cooldown_entry_floor = state.cooldown_until_candle_close_time
        if state is not None:
            assert original_state is not None
            normalized_pre_replay_state = state
            if (
                state.entry_price is not None
                and state.stop_loss is not None
                and state.entry_atr is not None
                and state.highest_close is not None
            ):
                try:
                    (
                        state,
                        exit_indicators,
                        forced_exit_reasons,
                        cooldown_candles,
                    ) = _replay_active_position(
                        canonical_symbol, replay_candles, state
                    )
                except Exception as error:
                    failure = TradeSignalDispatchFailure(
                        canonical_symbol, f"{type(error).__name__}: {error}"
                    )
                    failures.append(failure)
                    failures_by_symbol[canonical_symbol] = failure
                    stop_reasons = _kline_independent_stop_reasons(
                        comparison, complete
                    )
                    if state.status == LONG and stop_reasons:
                        set_scan(
                            _state_condition_scan(
                                comparison,
                                None,
                                STOP_LONG,
                                stop_reasons,
                            )
                        )
                        try:
                            next_state = replace(state, status=NO_ADD)
                            store.set_trade_signal_state(
                                canonical_symbol,
                                next_state,
                            )
                        except Exception as state_error:
                            record_candidate_failure(
                                canonical_symbol, state_error
                            )
                            continue
                        dispatched.append(STOP_LONG)
                        details.append(
                            TradeSignalEvent(
                                STOP_LONG,
                                canonical_symbol,
                                None,
                                None,
                                None,
                                None,
                                ratio,
                                reasons=stop_reasons,
                            )
                        )
                        continue
                    set_scan(
                        TradeConditionScan(
                            KLINE_ERROR,
                            canonical_symbol,
                            None,
                            None,
                            None,
                            None,
                            ratio,
                            aggregate_oi_usd=comparison.get("total_oi_usd"),
                            funding_rate=_comparison_funding_rate(comparison),
                            error=failure.message,
                        )
                    )
                    if state != original_state:
                        try:
                            store.set_trade_signal_state(canonical_symbol, state)
                        except Exception as state_error:
                            record_candidate_failure(canonical_symbol, state_error)
                    continue
                if state.stop_loss > original_state.stop_loss:
                    LOGGER.info(
                        "Raised %s active protection from %.8f to %.8f at closed candle %s",
                        canonical_symbol,
                        original_state.stop_loss,
                        state.stop_loss,
                        state.last_processed_candle_close_time,
                    )
            else:
                exit_indicators = indicators
                forced_exit_reasons = (
                    exit_reasons(
                        candles,
                        indicators,
                        state.stop_loss,
                        state.entry_price,
                    )
                    if state.stop_loss is not None
                    else ()
                )
                cooldown_candles = (
                    dynamic_cooldown_candles(candles)
                    if forced_exit_reasons
                    else None
                )
            if forced_exit_reasons:
                assert exit_indicators is not None
                assert cooldown_candles is not None
                LOGGER.info(
                    "Selected %s closed 15m candles for %s dynamic cooldown",
                    cooldown_candles,
                    canonical_symbol,
                )
                if normalized_pre_replay_state != original_state:
                    try:
                        store.set_trade_signal_state(
                            canonical_symbol,
                            normalized_pre_replay_state,
                        )
                    except Exception as error:
                        record_candidate_failure(canonical_symbol, error)
                set_scan(
                    _state_condition_scan(
                        comparison,
                        exit_indicators,
                        EXIT_LONG,
                        forced_exit_reasons,
                    )
                )
                try:
                    next_state = TradeSignalState(
                        status=REENTRY_COOLDOWN,
                        cooldown_until_candle_close_time=(
                            exit_indicators.candle_close_time
                            + cooldown_candles
                            * FIFTEEN_MINUTES_MILLISECONDS
                        ),
                        binance_symbol=binance_symbol,
                        position_id=_position_lifecycle_id(
                            canonical_symbol, state
                        ),
                    )
                    event_id = _trade_notification_event_id(
                        EXIT_LONG, canonical_symbol, state=state
                    )
                    sent = _deliver_trade_notification_once(
                        store,
                        event_id,
                        canonical_symbol,
                        next_state,
                        lambda: notifier.send_exit_long(
                            comparison,
                            exit_indicators,
                            state,
                            forced_exit_reasons,
                            cooldown_candles,
                        ),
                    )
                    store.set_trade_signal_state(
                        canonical_symbol,
                        next_state,
                    )
                    store.mark_trade_notification_state_applied(event_id)
                except Exception as error:
                    record_candidate_failure(canonical_symbol, error)
                    continue
                if not sent:
                    continue
                dispatched.append(EXIT_LONG)
                details.append(
                    TradeSignalEvent(
                        event_type=EXIT_LONG,
                        canonical_symbol=canonical_symbol,
                        candle_close_time=exit_indicators.candle_close_time,
                        rsi=exit_indicators.rsi,
                        close=exit_indicators.close,
                        ema200=exit_indicators.ema200,
                        oi_to_market_cap=comparison["oi_to_market_cap"],
                        entry_price=state.entry_price,
                        stop_loss=state.stop_loss,
                        atr=exit_indicators.atr,
                        reasons=forced_exit_reasons,
                        cooldown_candles=cooldown_candles,
                    )
                )
                continue
            if state != original_state:
                try:
                    store.set_trade_signal_state(canonical_symbol, state)
                except Exception as error:
                    record_candidate_failure(canonical_symbol, error)
                    continue
            position_states[canonical_symbol] = state
            live_position_checks[canonical_symbol] = (comparison, indicators, candles)
            if complete and (
                ratio is None or comparison.get("total_oi_usd") is None
            ):
                reasons = ("data_source_incomplete",)
                set_scan(
                    _state_condition_scan(
                        comparison, indicators, STOP_LONG, reasons
                    )
                )
                if state.status == LONG:
                    try:
                        next_state = replace(state, status=NO_ADD)
                        store.set_trade_signal_state(
                            canonical_symbol, next_state
                        )
                    except Exception as error:
                        record_candidate_failure(canonical_symbol, error)
                        continue
                    dispatched.append(STOP_LONG)
                    details.append(
                        TradeSignalEvent(
                            STOP_LONG,
                            canonical_symbol,
                            indicators.candle_close_time,
                            indicators.rsi,
                            indicators.close,
                            indicators.ema200,
                            ratio,
                            reasons=reasons,
                        )
                    )
                continue
            ratio_reasons = _oi_ratio_trade_reasons(ratio)
            if complete and ratio_reasons:
                reasons = ratio_reasons
                set_scan(
                    _state_condition_scan(
                        comparison, indicators, STOP_LONG, reasons
                    )
                )
                if state.status == LONG:
                    try:
                        next_state = replace(state, status=NO_ADD)
                        store.set_trade_signal_state(
                            canonical_symbol,
                            next_state,
                        )
                    except Exception as error:
                        record_candidate_failure(canonical_symbol, error)
                        continue
                    dispatched.append(STOP_LONG)
                    details.append(
                        TradeSignalEvent(
                            STOP_LONG,
                            canonical_symbol,
                            indicators.candle_close_time,
                            indicators.rsi,
                            indicators.close,
                            indicators.ema200,
                            ratio,
                            reasons=reasons,
                        )
                    )
                continue
            reasons = stop_long_reasons(indicators)
            if state.status == LONG and reasons:
                set_scan(
                    _state_condition_scan(
                        comparison, indicators, STOP_LONG, reasons
                    )
                )
                try:
                    next_state = replace(state, status=NO_ADD)
                    store.set_trade_signal_state(
                        canonical_symbol,
                        next_state,
                    )
                except Exception as error:
                    record_candidate_failure(canonical_symbol, error)
                    continue
                dispatched.append(STOP_LONG)
                details.append(
                    TradeSignalEvent(
                        event_type=STOP_LONG,
                        canonical_symbol=canonical_symbol,
                        candle_close_time=indicators.candle_close_time,
                        rsi=indicators.rsi,
                        close=indicators.close,
                        ema200=indicators.ema200,
                        oi_to_market_cap=comparison["oi_to_market_cap"],
                        reasons=reasons,
                    )
                )
                continue
            if state.status == LONG:
                if complete:
                    funding_reasons = _funding_rate_entry_reasons(comparison)
                    set_scan(
                        _state_condition_scan(
                            comparison, indicators,
                            STOP_LONG if funding_reasons else CAN_LONG,
                            funding_reasons,
                        )
                    )
                else:
                    set_scan(
                        _state_condition_scan(
                            comparison,
                            indicators,
                            STOP_LONG,
                            ("data_source_incomplete",),
                        )
                    )
                continue
            if not complete:
                set_scan(
                    _state_condition_scan(
                        comparison,
                        indicators,
                        STOP_LONG,
                        ("data_source_incomplete",),
                    )
                )
                continue
            if ratio is None or comparison.get("total_oi_usd") is None:
                set_scan(
                    _state_condition_scan(
                        comparison,
                        indicators,
                        STOP_LONG,
                        ("data_source_incomplete",),
                    )
                )
                continue
            entry_blockers = _aggregate_oi_entry_reasons(
                comparison, reference_oi, indicators
            )
            entry_blockers += entry_reasons(indicators)
            entry_blockers += _funding_rate_entry_reasons(comparison)
            if (
                cooldown_entry_floor is not None
                and indicators.ema200_breakout_candles_ago is not None
                and indicators.candle_close_time
                - indicators.ema200_breakout_candles_ago
                * FIFTEEN_MINUTES_MILLISECONDS
                < cooldown_entry_floor
            ):
                entry_blockers += ("ema200_breakout_before_cooldown_end",)
            if entry_blockers:
                set_scan(
                    _state_condition_scan(
                        comparison, indicators, STOP_LONG, entry_blockers
                    )
                )
                continue
            signal_event_type = RESUME_LONG
        else:
            if not complete:
                continue
            signal_event_type = LONG
        if ratio is None or _oi_ratio_trade_reasons(ratio):
            continue
        if _aggregate_oi_entry_reasons(comparison, reference_oi, indicators):
            continue
        funding_reasons = _funding_rate_entry_reasons(comparison)
        if funding_reasons:
            LOGGER.info(
                "Long entry blocked for %s: %s (funding_rate=%s)",
                canonical_symbol, funding_reasons, comparison.get("funding_rate"),
            )
            continue
        signal = evaluate_trade_setup(candles)
        if signal is None:
            continue
        previous_aggregate_oi_usd = reference_oi[canonical_symbol]
        set_scan(
            _state_condition_scan(comparison, indicators, CAN_LONG, ())
        )
        live_position_checks.pop(canonical_symbol, None)
        try:
            next_state = TradeSignalState(
                status=signal.side,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                entry_atr=signal.atr,
                highest_close=signal.entry_price,
                last_processed_candle_close_time=signal.candle_close_time,
                binance_symbol=binance_symbol,
                position_id=f"{canonical_symbol}:{signal.candle_close_time}",
            )
            event_id = _trade_notification_event_id(
                signal_event_type,
                canonical_symbol,
                candle_close_time=signal.candle_close_time,
            )
            sent = _deliver_trade_notification_once(
                store,
                event_id,
                canonical_symbol,
                next_state,
                lambda: notifier.send_trade_signal(
                    signal,
                    comparison,
                    previous_aggregate_oi_usd,
                    signal_event_type,
                ),
            )
            if not sent:
                continue
            store.set_trade_signal_state(
                canonical_symbol,
                next_state,
            )
            store.mark_trade_notification_state_applied(event_id)
        except Exception as error:
            record_candidate_failure(canonical_symbol, error)
            continue
        position_states[canonical_symbol] = next_state
        if signal_event_type == RESUME_LONG:
            LOGGER.info(
                "Resumed long signal for %s at closed candle %s",
                canonical_symbol,
                signal.candle_close_time,
            )
        dispatched.append(signal_event_type)
        details.append(
            TradeSignalEvent(
                event_type=signal_event_type,
                canonical_symbol=canonical_symbol,
                candle_close_time=signal.candle_close_time,
                rsi=signal.rsi,
                close=signal.entry_price,
                ema200=signal.ema200,
                oi_to_market_cap=ratio,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                atr=signal.atr,
                funding_rate=_comparison_funding_rate(comparison),
                previous_rsi=signal.previous_rsi,
                previous_close=signal.previous_close,
                previous_ema200=signal.previous_ema200,
                quote_volume=signal.quote_volume,
                previous_quote_volume=signal.previous_quote_volume,
                aggregate_oi_usd=comparison["total_oi_usd"],
                previous_aggregate_oi_usd=previous_aggregate_oi_usd,
                ema200_slope_reference=signal.ema200_slope_reference,
                average_quote_volume=signal.average_quote_volume,
                adjusted_aggregate_oi=(
                    comparison["total_oi_usd"] / signal.entry_price
                ),
                previous_adjusted_aggregate_oi=(
                    previous_aggregate_oi_usd / signal.previous_close
                ),
            )
        )
    # Advisory deliveries run after all mandatory exits and state transitions.
    for symbol, (comparison, indicators, candles) in tuple(live_position_checks.items()):
        try:
            update = _take_profit_update(
                position_states[symbol], comparison, indicators, candles,
                snapshot, load_decay_snapshot,
            )
            if update is None:
                continue
            event, notified_state = update
            current_state = store.get_trade_signal_state(symbol)
            if (
                current_state is None or current_state.status not in {LONG, NO_ADD}
                or _position_lifecycle_id(symbol, current_state)
                != _position_lifecycle_id(symbol, notified_state)
            ):
                raise RuntimeError(f"Active position changed while preparing {TAKE_PROFIT_UPDATE} for {symbol}")
            notified_state = replace(notified_state, status=current_state.status)
            event_id = _trade_notification_event_id(TAKE_PROFIT_UPDATE, symbol, state=notified_state)
            event_id += f":{indicators.candle_close_time}:{','.join(event.reasons)}"
            if not _deliver_trade_notification_once(
                store, event_id, symbol, notified_state,
                lambda: notifier.send_take_profit_update(event, notified_state),
            ):
                continue
            store.set_trade_signal_state(symbol, notified_state)
            store.mark_trade_notification_state_applied(event_id)
        except Exception as error:
            record_candidate_failure(symbol, error)
            continue
        LOGGER.info("Delivered take-profit update for %s: %s", symbol, event.reasons)
        dispatched.append(TAKE_PROFIT_UPDATE)
        details.append(event)

    scans = [
        _with_position(_with_reference_oi(scan_by_symbol[symbol], reference_oi), position_states.get(symbol))
        for symbol in scan_order
    ]
    return TradeSignalDispatchResult(
        tuple(dispatched), tuple(failures), tuple(details), tuple(scans)
    )


def _replay_active_position(
    canonical_symbol: str,
    candles: list[Candle],
    state: TradeSignalState,
) -> tuple[
    TradeSignalState,
    TradeIndicators | None,
    tuple[str, ...],
    int | None,
]:
    if (
        state.entry_price is None
        or state.stop_loss is None
        or state.entry_atr is None
        or state.highest_close is None
    ):
        raise ValueError(f"Active trade state is incomplete for {canonical_symbol}")
    latest_close_time = candles[-1].close_time
    if state.last_processed_candle_close_time is None:
        LOGGER.warning(
            "Trailing history start is unknown for migrated state %s; continuing from candle %s",
            canonical_symbol,
            latest_close_time,
        )
        unprocessed_indexes = [len(candles) - 1]
    else:
        if state.last_processed_candle_close_time > latest_close_time:
            raise ValueError(
                "Stored trailing candle time is newer than Binance closed K-line "
                f"for {canonical_symbol}"
            )
        unprocessed_indexes = [
            index
            for index, candle in enumerate(candles)
            if candle.close_time > state.last_processed_candle_close_time
        ]
        if unprocessed_indexes:
            first = candles[unprocessed_indexes[0]]
            expected_first_close_time = (
                state.last_processed_candle_close_time
                + FIFTEEN_MINUTES_MILLISECONDS
            )
            has_gap = first.close_time != expected_first_close_time or any(
                candles[current].close_time - candles[previous].close_time
                != FIFTEEN_MINUTES_MILLISECONDS
                for previous, current in zip(
                    unprocessed_indexes, unprocessed_indexes[1:]
                )
            )
            if has_gap:
                raise ValueError(
                    "Binance closed K-line history does not cover the "
                    f"trailing replay gap for {canonical_symbol}"
                )

    replayed_state = state
    if not unprocessed_indexes:
        indicators = trade_indicators(candles[-REQUIRED_CLOSED_CANDLES:])
        reasons = exit_reasons(
            candles,
            indicators,
            replayed_state.stop_loss,
            replayed_state.entry_price,
        )
        return (
            replayed_state,
            indicators if reasons else None,
            reasons,
            dynamic_cooldown_candles(candles) if reasons else None,
        )

    for index in unprocessed_indexes:
        history_start = index - REQUIRED_CLOSED_CANDLES + 1
        if history_start < 0:
            raise ValueError(
                "Binance closed K-line history does not provide EMA200 warmup "
                f"for trailing replay of {canonical_symbol}"
            )
        history = candles[history_start : index + 1]
        candle = candles[index]
        indicators = trade_indicators(history)
        next_highest_close, next_stop_loss = update_trailing_stop(
            replayed_state.entry_price,
            replayed_state.entry_atr,
            replayed_state.stop_loss,
            replayed_state.highest_close,
            candle.close,
            current_atr=indicators.atr,
        )
        replayed_state = replace(
            replayed_state,
            stop_loss=next_stop_loss,
            highest_close=next_highest_close,
            last_processed_candle_close_time=candle.close_time,
        )
        reasons = exit_reasons(
            history,
            indicators,
            replayed_state.stop_loss,
            replayed_state.entry_price,
        )
        if reasons:
            return (
                replayed_state,
                indicators,
                reasons,
                dynamic_cooldown_candles(history),
            )
    return replayed_state, None, (), None


def scan_trade_conditions(
    snapshot: dict[str, Any],
    reference_snapshot: dict[str, Any] | None,
    kline_loader: Callable[[str], list[Candle]],
    trade_signal_states: dict[str, TradeSignalState | str] | None = None,
    *,
    backfill_loader: KlineBackfillLoader | None = None,
) -> TradeConditionScanResult:
    complete = snapshot["complete"] is True
    persisted_states = {
        symbol: _as_trade_signal_state(state)
        for symbol, state in (trade_signal_states or {}).items()
    }
    active_states = {
        symbol: state
        for symbol, state in persisted_states.items()
        if state is not None and state.status in {LONG, NO_ADD, REENTRY_COOLDOWN}
    }
    current_comparisons = {
        comparison["canonical_symbol"]: comparison
        for comparison in snapshot["comparisons"]
    }
    state_failures: list[TradeSignalDispatchFailure] = []
    failures_by_symbol: dict[str, TradeSignalDispatchFailure] = {}
    for canonical_symbol, state in active_states.items():
        comparison = current_comparisons.get(canonical_symbol)
        if comparison is None:
            continue
        comparison_with_binance = _with_persisted_binance_contract(
            comparison, state
        )
        if not any(
            contract["venue"] == "Binance"
            for contract in comparison_with_binance.get("contracts", [])
        ):
            failure = TradeSignalDispatchFailure(
                canonical_symbol,
                "Persisted Binance symbol is missing for active risk checks",
            )
            state_failures.append(failure)
            failures_by_symbol[canonical_symbol] = failure
            continue
        current_comparisons[canonical_symbol] = comparison_with_binance
        active_states[canonical_symbol] = _with_current_binance_symbol(
            comparison_with_binance, state
        )
    comparisons: list[dict[str, Any]] = []
    included_symbols: set[str] = set()
    if complete:
        for comparison in current_comparisons.values():
            ratio = comparison.get("oi_to_market_cap")
            if ratio is None or ratio <= TRADE_ENTRY_OI_TO_MARKET_CAP_RATIO:
                continue
            comparisons.append(comparison)
            included_symbols.add(comparison["canonical_symbol"])

    for canonical_symbol, state in active_states.items():
        if canonical_symbol in included_symbols:
            continue
        comparison = current_comparisons.get(canonical_symbol)
        if comparison is None:
            if state.status == REENTRY_COOLDOWN:
                continue
            comparison = {
                "canonical_symbol": canonical_symbol,
                "total_oi_usd": None,
                "oi_to_market_cap": None,
                "contracts": (
                    []
                    if state.binance_symbol is None
                    else [{"venue": "Binance", "symbol": state.binance_symbol}]
                ),
            }
            if state.binance_symbol is None:
                failure = TradeSignalDispatchFailure(
                    canonical_symbol,
                    "Persisted Binance symbol is missing for active risk checks",
                )
                state_failures.append(failure)
                failures_by_symbol[canonical_symbol] = failure
        comparisons.append(comparison)
        included_symbols.add(canonical_symbol)

    kline_comparisons = [
        comparison
        for comparison in comparisons
        if comparison["canonical_symbol"] not in failures_by_symbol
    ]
    candles_by_symbol, load_failures, load_failures_by_symbol = _load_trade_candles(
        kline_comparisons, kline_loader, active_states, backfill_loader
    )
    failures = state_failures + load_failures
    failures_by_symbol.update(load_failures_by_symbol)
    reference_oi = _reference_oi_by_symbol(reference_snapshot)
    scans: list[TradeConditionScan] = []
    state_updates: list[tuple[str, TradeSignalState]] = []
    for comparison in comparisons:
        canonical_symbol = comparison["canonical_symbol"]
        state = active_states.get(canonical_symbol)
        ratio = comparison.get("oi_to_market_cap")
        candles = candles_by_symbol.get(canonical_symbol)
        if candles is None:
            failure = failures_by_symbol[canonical_symbol]
            stop_reasons = _kline_independent_stop_reasons(comparison, complete)
            if state is not None and state.status == LONG and stop_reasons:
                updated_state = replace(state, status=NO_ADD)
                if updated_state != persisted_states.get(canonical_symbol):
                    state_updates.append((canonical_symbol, updated_state))
                scans.append(
                    _state_condition_scan(
                        comparison,
                        None,
                        STOP_LONG,
                        stop_reasons,
                    )
                )
                continue
            if state is not None and state != persisted_states.get(canonical_symbol):
                state_updates.append((canonical_symbol, state))
            scans.append(
                TradeConditionScan(
                    status=KLINE_ERROR,
                    canonical_symbol=canonical_symbol,
                    candle_close_time=None,
                    rsi=None,
                    close=None,
                    ema200=None,
                    oi_to_market_cap=ratio,
                    aggregate_oi_usd=comparison.get("total_oi_usd"),
                    previous_aggregate_oi_usd=reference_oi.get(canonical_symbol),
                    funding_rate=_comparison_funding_rate(comparison),
                    error=failure.message,
                )
            )
            continue
        if state is None:
            scans.append(_scan_trade_condition(comparison, reference_oi, candles))
            continue
        try:
            scan, updated_state = _scan_active_trade_condition(
                comparison,
                reference_oi,
                candles,
                state,
                complete,
            )
            scans.append(scan)
            if updated_state != persisted_states.get(canonical_symbol):
                state_updates.append((canonical_symbol, updated_state))
        except Exception as error:
            failure = TradeSignalDispatchFailure(
                canonical_symbol, f"{type(error).__name__}: {error}"
            )
            failures.append(failure)
            stop_reasons = _kline_independent_stop_reasons(comparison, complete)
            if state.status == LONG and stop_reasons:
                updated_state = replace(state, status=NO_ADD)
                if updated_state != persisted_states.get(canonical_symbol):
                    state_updates.append((canonical_symbol, updated_state))
                scans.append(
                    _state_condition_scan(
                        comparison,
                        None,
                        STOP_LONG,
                        stop_reasons,
                    )
                )
                continue
            if state != persisted_states.get(canonical_symbol):
                state_updates.append((canonical_symbol, state))
            scans.append(
                TradeConditionScan(
                    status=KLINE_ERROR,
                    canonical_symbol=canonical_symbol,
                    candle_close_time=None,
                    rsi=None,
                    close=None,
                    ema200=None,
                    oi_to_market_cap=ratio,
                    aggregate_oi_usd=comparison.get("total_oi_usd"),
                    previous_aggregate_oi_usd=reference_oi.get(canonical_symbol),
                    funding_rate=_comparison_funding_rate(comparison),
                    error=failure.message,
                )
            )
    active_states.update(state_updates)
    return TradeConditionScanResult(
        tuple(
            _with_position(_with_reference_oi(scan, reference_oi), active_states.get(scan.canonical_symbol))
            for scan in scans
        ),
        tuple(failures), tuple(state_updates),
    )


def _load_trade_candles(
    comparisons: list[dict[str, Any]],
    kline_loader: Callable[[str], list[Candle]],
    states: dict[str, TradeSignalState | None],
    backfill_loader: KlineBackfillLoader | None,
) -> tuple[
    dict[str, list[Candle]],
    list[TradeSignalDispatchFailure],
    dict[str, TradeSignalDispatchFailure],
]:
    candles_by_symbol: dict[str, list[Candle]] = {}
    failures: list[TradeSignalDispatchFailure] = []
    failures_by_symbol: dict[str, TradeSignalDispatchFailure] = {}
    if not comparisons:
        return candles_by_symbol, failures, failures_by_symbol

    def load(binance_symbol: str, state: TradeSignalState | None) -> list[Candle]:
        candles = kline_loader(binance_symbol)
        if (
            backfill_loader is not None
            and state is not None
            and state.status in {LONG, NO_ADD}
            and state.last_processed_candle_close_time is not None
        ):
            return backfill_loader(
                binance_symbol, candles, state.last_processed_candle_close_time
            )
        return candles

    with ThreadPoolExecutor(
        max_workers=min(MAX_KLINE_WORKERS, len(comparisons))
    ) as executor:
        futures = []
        for comparison in comparisons:
            canonical_symbol = comparison["canonical_symbol"]
            try:
                binance_symbol = _binance_symbol(comparison)
            except Exception as error:
                failure = TradeSignalDispatchFailure(
                    canonical_symbol,
                    f"{type(error).__name__}: {error}",
                )
                failures.append(failure)
                failures_by_symbol[canonical_symbol] = failure
                continue
            futures.append(
                (comparison, executor.submit(load, binance_symbol, states.get(canonical_symbol)))
            )
        for comparison, future in futures:
            canonical_symbol = comparison["canonical_symbol"]
            try:
                candles = future.result()
                trade_indicators(candles[-REQUIRED_CLOSED_CANDLES:])
            except Exception as error:
                failure = TradeSignalDispatchFailure(
                    canonical_symbol,
                    f"{type(error).__name__}: {error}",
                )
                failures.append(failure)
                failures_by_symbol[canonical_symbol] = failure
                continue
            if len(candles) < REQUIRED_CLOSED_CANDLES:
                failure = TradeSignalDispatchFailure(
                    canonical_symbol,
                    f"仅获取到 {len(candles)} 根已收盘 15m K 线，需要至少 {REQUIRED_CLOSED_CANDLES} 根",
                )
                failures.append(failure)
                failures_by_symbol[canonical_symbol] = failure
                continue
            candles_by_symbol[canonical_symbol] = candles
    return candles_by_symbol, failures, failures_by_symbol


def _build_trade_condition_scans(
    comparisons: list[dict[str, Any]],
    reference_oi: dict[str, float],
    candles_by_symbol: dict[str, list[Candle]],
    failures_by_symbol: dict[str, TradeSignalDispatchFailure],
    active_trade_symbols: set[str],
) -> list[TradeConditionScan]:
    scans: list[TradeConditionScan] = []
    for comparison in comparisons:
        canonical_symbol = comparison["canonical_symbol"]
        ratio = comparison["oi_to_market_cap"]
        if ratio <= TRADE_ENTRY_OI_TO_MARKET_CAP_RATIO:
            continue
        candles = candles_by_symbol.get(canonical_symbol)
        if candles is None:
            failure = failures_by_symbol[canonical_symbol]
            scans.append(
                TradeConditionScan(
                    status=KLINE_ERROR,
                    canonical_symbol=canonical_symbol,
                    candle_close_time=None,
                    rsi=None,
                    close=None,
                    ema200=None,
                    oi_to_market_cap=comparison["oi_to_market_cap"],
                    aggregate_oi_usd=comparison["total_oi_usd"],
                    previous_aggregate_oi_usd=reference_oi.get(canonical_symbol),
                    funding_rate=_comparison_funding_rate(comparison),
                    error=failure.message,
                )
            )
            continue
        scans.append(_scan_trade_condition(comparison, reference_oi, candles))
    return scans


def _binance_symbol(comparison: dict[str, Any]) -> str:
    for contract in comparison["contracts"]:
        if contract["venue"] == "Binance":
            return contract["symbol"]
    raise ValueError(
        f"Binance contract is missing for {comparison['canonical_symbol']}"
    )


def _with_persisted_binance_contract(
    comparison: dict[str, Any], state: TradeSignalState
) -> dict[str, Any]:
    if state.binance_symbol is None or any(
        contract["venue"] == "Binance"
        for contract in comparison.get("contracts", [])
    ):
        return comparison
    return {
        **comparison,
        "contracts": [
            *comparison.get("contracts", []),
            {"venue": "Binance", "symbol": state.binance_symbol},
        ],
    }


def _with_current_binance_symbol(
    comparison: dict[str, Any], state: TradeSignalState
) -> TradeSignalState:
    try:
        binance_symbol = _binance_symbol(comparison)
    except ValueError:
        return state
    return (
        state
        if state.binance_symbol == binance_symbol
        else replace(state, binance_symbol=binance_symbol)
    )


def _as_trade_signal_state(
    state: TradeSignalState | str | None,
) -> TradeSignalState | None:
    if state is None or isinstance(state, TradeSignalState):
        return state
    if isinstance(state, str):
        return TradeSignalState(status=state)
    raise TypeError(f"Unsupported trade signal state: {type(state).__name__}")


def _scan_active_trade_condition(
    comparison: dict[str, Any],
    reference_oi: dict[str, float],
    replay_candles: list[Candle],
    state: TradeSignalState,
    complete: bool,
) -> tuple[TradeConditionScan, TradeSignalState]:
    candles = replay_candles[-REQUIRED_CLOSED_CANDLES:]
    indicators = trade_indicators(candles)
    normalized_state = _with_current_binance_symbol(comparison, state)
    if normalized_state.status == REENTRY_COOLDOWN:
        cooldown_until = normalized_state.cooldown_until_candle_close_time
        if (
            cooldown_until is not None
            and indicators.candle_close_time < cooldown_until
        ):
            return (
                _state_condition_scan(
                    comparison,
                    indicators,
                    STOP_LONG,
                    ("reentry_cooldown_active",),
                ),
                normalized_state,
            )
        if (
            not complete
            or comparison.get("oi_to_market_cap") is None
            or comparison.get("total_oi_usd") is None
        ):
            return (
                _state_condition_scan(
                    comparison,
                    indicators,
                    STOP_LONG,
                    ("data_source_incomplete",),
                ),
                normalized_state,
            )
        reasons = _oi_ratio_trade_reasons(comparison["oi_to_market_cap"])
        reasons += _aggregate_oi_entry_reasons(
            comparison, reference_oi, indicators
        )
        reasons += entry_reasons(indicators)
        reasons += _funding_rate_entry_reasons(comparison)
        if (
            cooldown_until is not None
            and indicators.ema200_breakout_candles_ago is not None
            and indicators.candle_close_time
            - indicators.ema200_breakout_candles_ago
            * FIFTEEN_MINUTES_MILLISECONDS
            < cooldown_until
        ):
            reasons += ("ema200_breakout_before_cooldown_end",)
        return (
            _state_condition_scan(
                comparison,
                indicators,
                STOP_LONG if reasons else CAN_LONG,
                reasons,
            ),
            normalized_state,
        )

    replayed_state = normalized_state
    if (
        normalized_state.entry_price is not None
        and normalized_state.stop_loss is not None
        and normalized_state.entry_atr is not None
        and normalized_state.highest_close is not None
    ):
        (
            replayed_state,
            exit_indicators,
            forced_exit_reasons,
            _,
        ) = _replay_active_position(
            comparison["canonical_symbol"], replay_candles, normalized_state
        )
    else:
        forced_exit_reasons = (
            exit_reasons(
                candles,
                indicators,
                normalized_state.stop_loss,
                normalized_state.entry_price,
            )
            if normalized_state.stop_loss is not None
            else ()
        )
        exit_indicators = indicators if forced_exit_reasons else None
    if forced_exit_reasons:
        assert exit_indicators is not None
        return (
            _state_condition_scan(
                comparison,
                exit_indicators,
                EXIT_LONG,
                forced_exit_reasons,
            ),
            normalized_state,
        )
    if (
        not complete
        or comparison.get("oi_to_market_cap") is None
        or comparison.get("total_oi_usd") is None
    ):
        next_state = replayed_state
        if complete and replayed_state.status == LONG:
            next_state = replace(replayed_state, status=NO_ADD)
        return (
            _state_condition_scan(
                comparison,
                indicators,
                STOP_LONG,
                ("data_source_incomplete",),
            ),
            next_state,
        )
    ratio_reasons = _oi_ratio_trade_reasons(comparison["oi_to_market_cap"])
    if ratio_reasons:
        next_state = (
            replace(replayed_state, status=NO_ADD)
            if replayed_state.status == LONG
            else replayed_state
        )
        return (
            _state_condition_scan(
                comparison,
                indicators,
                STOP_LONG,
                ratio_reasons,
            ),
            next_state,
        )
    if replayed_state.status == LONG:
        reasons = stop_long_reasons(indicators)
    else:
        reasons = _aggregate_oi_entry_reasons(
            comparison, reference_oi, indicators
        ) + entry_reasons(indicators)
    next_state = (
        replace(replayed_state, status=NO_ADD)
        if replayed_state.status == LONG and reasons
        else replayed_state
    )
    # 资金费率只限制入场资格，不改变已有持仓状态。
    reasons += _funding_rate_entry_reasons(comparison)
    return (
        _state_condition_scan(
            comparison,
            indicators,
            STOP_LONG if reasons else CAN_LONG,
            reasons,
        ),
        next_state,
    )


def _scan_trade_condition(
    comparison: dict[str, Any],
    reference_oi: dict[str, float],
    candles: list[Candle],
) -> TradeConditionScan:
    candles = candles[-REQUIRED_CLOSED_CANDLES:]
    indicators = trade_indicators(candles)
    reasons = (
        _oi_ratio_trade_reasons(comparison.get("oi_to_market_cap"))
        + _aggregate_oi_entry_reasons(comparison, reference_oi, indicators)
        + entry_reasons(indicators)
        + _funding_rate_entry_reasons(comparison)
    )
    return TradeConditionScan(
        status=(
            CAN_LONG if not reasons else STOP_LONG
        ),
        canonical_symbol=comparison["canonical_symbol"],
        candle_close_time=indicators.candle_close_time,
        rsi=indicators.rsi,
        close=indicators.close,
        ema200=indicators.ema200,
        oi_to_market_cap=comparison["oi_to_market_cap"],
        reasons=tuple(reasons),
        previous_rsi=indicators.previous_rsi,
        funding_rate=_comparison_funding_rate(comparison),
        previous_close=indicators.previous_close,
        previous_ema200=indicators.previous_ema200,
        quote_volume=indicators.quote_volume,
        previous_quote_volume=indicators.previous_quote_volume,
        aggregate_oi_usd=comparison["total_oi_usd"],
        ema200_slope_reference=indicators.ema200_slope_reference,
        average_quote_volume=indicators.average_quote_volume,
        adjusted_aggregate_oi=(
            float(comparison["total_oi_usd"]) / indicators.close
        ),
    )


def _state_condition_scan(
    comparison: dict[str, Any],
    indicators: TradeIndicators | None,
    status: str,
    reasons: tuple[str, ...],
) -> TradeConditionScan:
    ratio = comparison.get("oi_to_market_cap")
    aggregate_oi_usd = comparison.get("total_oi_usd")
    if indicators is None:
        return TradeConditionScan(
            status=status,
            canonical_symbol=comparison["canonical_symbol"],
            candle_close_time=None,
            rsi=None,
            close=None,
            ema200=None,
            oi_to_market_cap=ratio,
            reasons=tuple(reasons),
            aggregate_oi_usd=aggregate_oi_usd,
            funding_rate=_comparison_funding_rate(comparison),
        )
    return TradeConditionScan(
        status=status,
        canonical_symbol=comparison["canonical_symbol"],
        candle_close_time=indicators.candle_close_time,
        rsi=indicators.rsi,
        close=indicators.close,
        ema200=indicators.ema200,
        oi_to_market_cap=ratio,
        reasons=tuple(reasons),
        previous_rsi=indicators.previous_rsi,
        previous_close=indicators.previous_close,
        previous_ema200=indicators.previous_ema200,
        quote_volume=indicators.quote_volume,
        previous_quote_volume=indicators.previous_quote_volume,
        aggregate_oi_usd=aggregate_oi_usd,
        funding_rate=_comparison_funding_rate(comparison),
        ema200_slope_reference=indicators.ema200_slope_reference,
        average_quote_volume=indicators.average_quote_volume,
        adjusted_aggregate_oi=(
            None
            if aggregate_oi_usd is None
            else float(aggregate_oi_usd) / indicators.close
        ),
    )


def _comparison_funding_rate(comparison: dict[str, Any]) -> float | None:
    rate = comparison.get("funding_rate")
    return rate if rate is not None and math.isfinite(rate) else None


def _with_reference_oi(
    scan: TradeConditionScan, reference_oi: dict[str, float]
) -> TradeConditionScan:
    if scan.status == EXIT_LONG:
        return scan
    previous = reference_oi.get(scan.canonical_symbol)
    return replace(
        scan,
        previous_aggregate_oi_usd=previous,
        previous_adjusted_aggregate_oi=(
            previous / scan.previous_close
            if previous is not None and scan.previous_close is not None
            else None
        ),
    )


def _with_position(
    scan: TradeConditionScan, state: TradeSignalState | None
) -> TradeConditionScan:
    if (
        scan.status == EXIT_LONG
        or state is None
        or state.status not in {LONG, NO_ADD}
        or state.entry_price is None
        or state.entry_atr is None
        or state.highest_close is None
    ):
        return scan
    profit = None if scan.close is None else scan.close - state.entry_price
    next_target = next(
        (
            target for target in take_profit_targets(state.entry_price, state.entry_atr)
            if state.highest_close < target
        ),
        None,
    )
    return replace(
        scan,
        entry_price=state.entry_price,
        protection_price=state.stop_loss,
        unrealized_return=None if profit is None else profit / state.entry_price,
        unrealized_r=None if profit is None else profit / (INITIAL_RISK_ATR * state.entry_atr),
        next_take_profit_price=next_target,
    )


def _take_profit_update(
    state: TradeSignalState,
    comparison: dict[str, Any],
    indicators: TradeIndicators,
    candles: list[Candle],
    snapshot: dict[str, Any],
    load_decay_snapshot: Callable[[int], dict[str, Any] | None],
) -> tuple[TradeSignalEvent, TradeSignalState] | None:
    entry, entry_atr, protection = state.entry_price, state.entry_atr, state.stop_loss
    if entry is None or entry_atr is None or protection is None or state.highest_close is None:
        return None
    symbol = comparison["canonical_symbol"]
    first_target, second_target = take_profit_targets(entry, entry_atr)
    stage = (
        2 if state.highest_close >= second_target else
        1 if state.highest_close >= first_target else 0
    )
    new_stage = max(stage, state.notified_tp_stage)
    reasons: list[str] = []
    last_notified = state.last_notified_stop_loss
    if protection > entry and last_notified is None:
        reasons.append("protection_activated")
    elif (
        new_stage == state.notified_tp_stage
        and last_notified is not None
        and protection >= last_notified + PROTECTION_NOTIFICATION_ATR * entry_atr
    ):
        reasons.append("protection_raised")

    reasons.extend(f"tp{step}" for step in range(state.notified_tp_stage + 1, new_stage + 1))

    if indicators.close >= entry + INITIAL_RISK_ATR * entry_atr:
        reasons.extend(
            _squeeze_decay_reasons(
                symbol, state, indicators, candles,
                snapshot, load_decay_snapshot,
            )
        )
    if not reasons:
        return None

    notified_state = replace(
        state,
        last_notified_stop_loss=protection if protection > entry else last_notified,
        notified_tp_stage=new_stage,
        funding_decay_notified=state.funding_decay_notified or "funding_decay" in reasons,
        oi_decay_notified=state.oi_decay_notified or "oi_decay" in reasons,
    )
    return (
        TradeSignalEvent(
            event_type=TAKE_PROFIT_UPDATE,
            canonical_symbol=symbol,
            candle_close_time=indicators.candle_close_time,
            rsi=indicators.rsi,
            close=indicators.close,
            ema200=indicators.ema200,
            oi_to_market_cap=comparison.get("oi_to_market_cap"),
            entry_price=entry,
            stop_loss=protection,
            atr=indicators.atr,
            reasons=tuple(reasons),
            funding_rate=_comparison_funding_rate(comparison),
        ),
        notified_state,
    )


def _comparison_near_close(
    snapshot: dict[str, Any] | None, symbol: str, close_time: int
) -> dict[str, Any] | None:
    if snapshot is None or snapshot["complete"] is not True or not snapshot.get("captured_at"):
        return None
    captured_at = datetime.fromisoformat(snapshot["captured_at"])
    if abs(captured_at.timestamp() - close_time / 1000) > MARKET_SNAPSHOT_TOLERANCE_SECONDS:
        return None
    return next(
        (row for row in snapshot["comparisons"] if row["canonical_symbol"] == symbol),
        None,
    )


def _squeeze_decay_reasons(
    symbol: str,
    state: TradeSignalState,
    indicators: TradeIndicators,
    candles: list[Candle],
    snapshot: dict[str, Any],
    load_decay_snapshot: Callable[[int], dict[str, Any] | None],
) -> tuple[str, ...]:
    if state.funding_decay_notified and state.oi_decay_notified:
        return ()
    older_candle, previous_candle, current_candle = candles[-3:]
    interval = FIFTEEN_MINUTES_MILLISECONDS
    if current_candle.close_time - previous_candle.close_time != interval:
        return ()
    current = _comparison_near_close(snapshot, symbol, current_candle.close_time)
    if current is None:
        return ()
    previous = _comparison_near_close(
        load_decay_snapshot(previous_candle.close_time), symbol, previous_candle.close_time
    )
    if previous is None:
        return ()

    reasons = []
    if not state.funding_decay_notified:
        funding = _comparison_funding_rate(current)
        previous_funding = _comparison_funding_rate(previous)
        if funding is not None and previous_funding is not None and previous_funding < 0 < funding:
            if state.binance_symbol is not None and all(
                any(
                    contract["venue"] == "Binance" and contract["symbol"] == state.binance_symbol
                    for contract in row.get("contracts", [])
                )
                for row in (current, previous)
            ):
                reasons.append("funding_decay")

    if (
        not state.oi_decay_notified
        and state.highest_close is not None
        and previous_candle.close_time - older_candle.close_time == interval
        and indicators.quote_volume >= 2 * indicators.average_quote_volume
        and indicators.close >= state.highest_close - indicators.atr
        and indicators.close <= indicators.previous_close + 0.25 * indicators.atr
    ):
        earlier = _comparison_near_close(
            load_decay_snapshot(older_candle.close_time), symbol, older_candle.close_time
        )
        if earlier is not None:
            rows = (earlier, previous, current)
            coverage = [
                {(contract["venue"], contract["symbol"]) for contract in row.get("contracts", [])}
                for row in rows
            ]
            totals = [row.get("total_oi_usd") for row in rows]
            if (
                coverage[0] and coverage[0] == coverage[1] == coverage[2]
                and all(total is not None and math.isfinite(total) and total > 0 for total in totals)
            ):
                old_oi, previous_oi, current_oi = (
                    total / candle.close
                    for total, candle in zip(totals, (older_candle, previous_candle, current_candle))
                )
                if old_oi > previous_oi > current_oi:
                    reasons.append("oi_decay")
    return tuple(reasons)


def _funding_rate_entry_reasons(comparison: dict[str, Any]) -> tuple[str, ...]:
    rate = _comparison_funding_rate(comparison)
    if rate is None:
        return ("funding_rate_unavailable",)
    if rate >= 0:
        return ("funding_rate_not_negative",)
    return ()


def _reference_oi_by_symbol(
    reference_snapshot: dict[str, Any] | None,
) -> dict[str, float]:
    if reference_snapshot is None:
        return {}
    if reference_snapshot["complete"] is not True:
        return {}
    return {
        comparison["canonical_symbol"]: float(comparison["total_oi_usd"])
        for comparison in reference_snapshot["comparisons"]
    }


def _oi_ratio_trade_reasons(ratio: float | None) -> tuple[str, ...]:
    if ratio is None:
        return ()
    if ratio <= TRADE_ENTRY_OI_TO_MARKET_CAP_RATIO:
        return ("oi_to_market_cap_not_above_90",)
    return ()


def _kline_independent_stop_reasons(
    comparison: dict[str, Any], complete: bool
) -> tuple[str, ...]:
    if not complete:
        return ()
    if (
        comparison.get("oi_to_market_cap") is None
        or comparison.get("total_oi_usd") is None
    ):
        return ("data_source_incomplete",)
    return _oi_ratio_trade_reasons(comparison["oi_to_market_cap"])


def _aggregate_oi_entry_reasons(
    comparison: dict[str, Any],
    reference_oi: dict[str, float],
    indicators: TradeIndicators,
) -> tuple[str, ...]:
    previous_oi = reference_oi.get(comparison["canonical_symbol"])
    if previous_oi is None:
        return ("aggregate_oi_history_unavailable",)
    current_units = float(comparison["total_oi_usd"]) / indicators.close
    previous_units = previous_oi / indicators.previous_close
    if current_units <= previous_units:
        return ("aggregate_oi_not_increasing_after_price_adjustment",)
    return ()
