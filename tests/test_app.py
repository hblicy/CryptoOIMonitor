import json
import logging
from logging.handlers import TimedRotatingFileHandler
import os
import signal
from pathlib import Path
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, Mock, patch
from argparse import ArgumentTypeError

from app import (
    configure_logging,
    encode_json_payload,
    ManualRefreshRejected,
    MonitorApplication,
    next_refresh_schedule,
    non_negative_usd_amount,
    positive_refresh_seconds,
    required_environment_value,
)
from crypto_oi_monitor.trade_dispatch import (
    EXIT_LONG,
    NO_ADD,
    REENTRY_COOLDOWN,
    TradeConditionScan,
    TradeConditionScanResult,
    TradeSignalEvent,
    TradeSignalDispatchFailure,
    TradeSignalDispatchResult,
    TradeSignalState,
)
from crypto_oi_monitor.notifier import WeComNotifier
from crypto_oi_monitor.storage import SnapshotStore
from crypto_oi_monitor.trading import LONG, Candle, FIFTEEN_MINUTES_MILLISECONDS


class UsdAmountArgumentTests(unittest.TestCase):
    def test_parses_plain_and_suffixed_usd_amounts(self) -> None:
        expected = {
            "0": 0,
            "5000000": 5_000_000,
            "5M": 5_000_000,
            "7.5m": 7_500_000,
            "12K": 12_000,
            "0.02B": 20_000_000,
        }
        for value, amount in expected.items():
            with self.subTest(value=value):
                self.assertEqual(non_negative_usd_amount(value), amount)

    def test_rejects_invalid_usd_amounts(self) -> None:
        for value in ("-1", "NaN", "inf", "5T", "5 M", "5,000,000", "", "1e6"):
            with self.subTest(value=value):
                with self.assertRaises(ArgumentTypeError):
                    non_negative_usd_amount(value)


class FakeCoordinator:
    def __init__(self, snapshot=None) -> None:
        self.snapshot = snapshot or {"complete": True, "comparisons": []}
        self.snapshot.setdefault("captured_at", "2026-08-07T00:15:00+00:00")

    def refresh(self):
        return self.snapshot


class FakeStore:
    def __init__(self) -> None:
        self.saved = []
        self.trade_states = {}

    def save_snapshot(self, snapshot) -> None:
        self.saved.append(snapshot)

    def load_complete_snapshot_near(self, target, tolerance):
        self.reference_request = (target, tolerance)
        return None

    def clear_states_outside(self, active_assets) -> None:
        self.active_assets = active_assets
        return 0, 0

    def list_trade_signal_states(self):
        return dict(self.trade_states)

    def set_trade_signal_state(self, symbol, state) -> None:
        self.trade_states[symbol] = state

    def clear_trade_signal_state(self, symbol) -> None:
        self.trade_states.pop(symbol, None)

class TradeSignalOnlyNotifier:
    def send(self, event, comparison) -> None:
        raise AssertionError("不应发送 OI 埋伏候选提醒")


def new_application(binance_min_turnover_usd: float = 5_000_000) -> MonitorApplication:
    application = MonitorApplication.__new__(MonitorApplication)
    application.binance_min_turnover_usd = binance_min_turnover_usd
    application.trade_kline_backfill_loader = None
    return application


class AppRefreshTests(unittest.TestCase):
    def test_decay_loads_complete_snapshots_near_actual_binance_closes(self) -> None:
        boundary = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        last_close = int(boundary.timestamp() * 1000) - 1
        closes = [100] * 1001 + [103.9, 104.0, 104.1]
        candles = [
            Candle(
                last_close - (len(closes) - 1 - index) * FIFTEEN_MINUTES_MILLISECONDS,
                close + 1, close - 1, close, 220 if index == len(closes) - 1 else 100,
            )
            for index, close in enumerate(closes)
        ]

        def market_snapshot(captured, oi, funding):
            return {
                "captured_at": captured.isoformat(), "complete": True,
                "comparisons": [{
                    "canonical_symbol": "ETH", "total_oi_usd": oi,
                    "oi_to_market_cap": 1.2, "funding_rate": funding,
                    "contracts": [{"venue": "Binance", "symbol": "ETHUSDT"}],
                }],
            }

        for offset in (timedelta(seconds=-40), timedelta(minutes=4)):
            with self.subTest(offset=offset), tempfile.TemporaryDirectory() as directory:
                application = new_application()
                application._lock = threading.Lock()
                application.coordinator = FakeCoordinator(
                    market_snapshot(boundary + offset, 100, 0.0001)
                )
                application.store = SnapshotStore(Path(directory) / "monitor.db")
                application.trade_kline_loader = lambda _: candles
                client = Mock()
                client.post_json.return_value = {"errcode": 0}
                application.notifier = WeComNotifier("https://wecom.example/webhook", client)
                for minutes, oi in ((15, 110), (30, 120)):
                    anchor = boundary - timedelta(minutes=minutes)
                    application.store.save_snapshot(market_snapshot(anchor, oi, -0.0001))
                    application.store.save_snapshot(
                        market_snapshot(anchor + timedelta(minutes=5, seconds=30), 50, 0.0001)
                    )
                application.store.set_trade_signal_state(
                    "ETH", TradeSignalState(
                        status=LONG, entry_price=100, entry_atr=2, stop_loss=96,
                        highest_close=104, last_processed_candle_close_time=candles[-2].close_time,
                        binance_symbol="ETHUSDT",
                    ),
                )

                notification = application.refresh()["notification"]
                self.assertEqual(notification["trade_signal_events"], ["take_profit_update"])
                self.assertEqual(
                    notification["trade_signal_details"][0]["reasons"],
                    ["funding_decay", "oi_decay"],
                )
                self.assertEqual(client.post_json.call_count, 1)

    def test_keeps_boundary_cooldown_when_binance_can_be_one_bar_behind(self):
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()
        captured = datetime.fromisoformat(application.coordinator.snapshot["captured_at"])
        latest_close = int(captured.timestamp() * 1000) - 1
        interval = FIFTEEN_MINUTES_MILLISECONDS
        application.store.trade_states = {
            "OLD": TradeSignalState(
                status=REENTRY_COOLDOWN, cooldown_until_candle_close_time=latest_close - 3 * interval,
            ),
            "BOUNDARY": TradeSignalState(
                status=REENTRY_COOLDOWN, cooldown_until_candle_close_time=latest_close - 2 * interval,
            ),
            "RECENT": TradeSignalState(
                status=REENTRY_COOLDOWN, cooldown_until_candle_close_time=latest_close - interval,
            ),
        }
        with patch("app.scan_trade_conditions", return_value=TradeConditionScanResult((), ())) as scan:
            application.refresh()
        self.assertEqual(set(application.store.trade_states), {"BOUNDARY", "RECENT"})
        self.assertEqual(set(scan.call_args.args[3]), {"BOUNDARY", "RECENT"})

    def test_incomplete_snapshot_still_dispatches_active_risk_signals(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator(
            {"complete": False, "comparisons": [], "unmapped_assets": ["PEPE"]}
        )
        application.store = FakeStore()
        application.notifier = TradeSignalOnlyNotifier()
        application.trade_kline_loader = object()
        application._lock = threading.Lock()
        exit_event = TradeSignalEvent(
            event_type=EXIT_LONG,
            canonical_symbol="PEPE",
            candle_close_time=1,
            rsi=40,
            close=90,
            ema200=100,
            oi_to_market_cap=None,
            reasons=("atr_stop_loss",),
        )

        with patch(
            "app.dispatch_trade_signals",
            return_value=TradeSignalDispatchResult(
                (EXIT_LONG,), (), (exit_event,), ()
            ),
        ) as dispatch_mock, patch(
            "crypto_oi_monitor.trade_dispatch.dispatch_trade_condition_list"
        ) as dispatch_list_mock:
            snapshot = application.refresh()

        dispatch_mock.assert_called_once()
        dispatch_list_mock.assert_not_called()
        self.assertEqual(
            snapshot["notification"]["trade_signal_events"], [EXIT_LONG]
        )
        self.assertEqual(
            snapshot["notification"]["trade_condition_list_status"], "suppressed"
        )

    def test_scans_conditions_when_wecom_is_not_configured(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.store.trade_states = {
            "PEPE": TradeSignalState(status=LONG),
            "DOGE": TradeSignalState(status=REENTRY_COOLDOWN),
        }
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()
        scan = TradeConditionScan(
            status="can_long",
            canonical_symbol="PEPE",
            candle_close_time=1_722_269_700_000,
            rsi=42.5,
            close=0.00001234,
            ema200=0.00001111,
            oi_to_market_cap=1.2,
        )

        with patch(
            "app.scan_trade_conditions",
            return_value=TradeConditionScanResult((scan,), ()),
        ) as scan_mock:
            snapshot = application.refresh()

        scan_mock.assert_called_once_with(
            snapshot,
            None,
            application.trade_kline_loader,
            {
                "PEPE": application.store.trade_states["PEPE"],
                "DOGE": application.store.trade_states["DOGE"],
            },
            backfill_loader=None,
        )
        self.assertEqual(snapshot["notification"]["status"], "not_configured")
        self.assertEqual(
            snapshot["notification"]["trade_condition_scans"], [scan.as_dict()]
        )

    def test_persists_scan_only_trailing_state_updates(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        initial_state = TradeSignalState(
            status=LONG,
            entry_price=100,
            stop_loss=96,
            entry_atr=2,
            highest_close=100,
            last_processed_candle_close_time=1,
            binance_symbol="PEPEUSDT",
        )
        updated_state = TradeSignalState(
            status=LONG,
            entry_price=100,
            stop_loss=98,
            entry_atr=2,
            highest_close=106,
            last_processed_candle_close_time=2,
            binance_symbol="PEPEUSDT",
        )
        application.store.trade_states = {"PEPE": initial_state}
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        with patch(
            "app.scan_trade_conditions",
            return_value=TradeConditionScanResult(
                (), (), (("PEPE", updated_state),)
            ),
        ):
            application.refresh()

        self.assertEqual(application.store.trade_states["PEPE"], updated_state)

    def test_scan_state_write_failure_does_not_skip_later_symbols(self) -> None:
        class FirstWriteFailsStore(FakeStore):
            def set_trade_signal_state(self, symbol, state) -> None:
                if symbol == "PEPE":
                    raise RuntimeError("state write failed")
                super().set_trade_signal_state(symbol, state)

        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FirstWriteFailsStore()
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()
        pepe_state = TradeSignalState(status=REENTRY_COOLDOWN)
        doge_state = TradeSignalState(status=REENTRY_COOLDOWN)

        with patch(
            "app.scan_trade_conditions",
            return_value=TradeConditionScanResult(
                (),
                (),
                (("PEPE", pepe_state), ("DOGE", doge_state)),
            ),
        ), self.assertLogs("crypto_oi_monitor", level="ERROR") as logs:
            snapshot = application.refresh()

        self.assertNotIn("PEPE", application.store.trade_states)
        self.assertEqual(application.store.trade_states["DOGE"], doge_state)
        self.assertEqual(snapshot["notification"]["status"], "not_configured")
        self.assertTrue(
            any("无法保存 PEPE 的风控检查点" in message for message in logs.output)
        )

    def test_skips_ambush_notifications_and_dispatches_trade_signals(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator(
            {
                "complete": True,
                "comparisons": [
                    {
                        "canonical_symbol": "PEPE",
                        "oi_to_market_cap": 2.1,
                        "status": "high_risk",
                    }
                ],
            }
        )
        application.store = FakeStore()
        application.notifier = TradeSignalOnlyNotifier()
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        with patch(
            "app.dispatch_trade_signals",
            return_value=TradeSignalDispatchResult((), ()),
        ) as dispatch_trade_signals_mock, patch(
            "app.scan_trade_conditions",
            return_value=TradeConditionScanResult((), ()),
        ):
            snapshot = application.refresh()

        self.assertEqual(snapshot["notification"]["status"], "ok")
        dispatch_trade_signals_mock.assert_called_once_with(
            snapshot,
            None,
            application.trade_kline_loader,
            application.store,
            application.notifier,
            backfill_loader=None,
            decay_snapshot_loader=application.store.load_complete_snapshot_near,
        )
        self.assertEqual(
            application.store.reference_request,
            (
                datetime(2026, 8, 7, 0, 0, tzinfo=timezone.utc),
                timedelta(minutes=5),
            ),
        )

    def test_clears_states_not_in_a_complete_snapshot(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        application.refresh()

        self.assertEqual(application.store.active_assets, set())

    def test_keeps_states_for_cmc_unmapped_assets_in_a_complete_snapshot(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator(
            {
                "complete": True,
                "comparisons": [
                    {"canonical_symbol": "PEPE", "oi_to_market_cap": 0.8}
                ],
                "unmapped_assets": ["AAA"],
            }
        )
        application.store = FakeStore()
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        application.refresh()

        self.assertEqual(application.store.active_assets, {"PEPE", "AAA"})

    def test_keeps_active_trade_states_after_assets_leave_the_binance_universe(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.store.trade_states = {
            "PEPE": TradeSignalState(status=LONG),
            "DOGE": TradeSignalState(status=NO_ADD),
            "OLD": TradeSignalState(status=REENTRY_COOLDOWN),
        }
        application.notifier = None
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        with patch(
            "app.scan_trade_conditions",
            return_value=TradeConditionScanResult((), ()),
        ):
            application.refresh()

        self.assertEqual(application.store.active_assets, {"PEPE", "DOGE", "OLD"})

    def test_records_trade_signal_failures_without_breaking_snapshot_json(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.notifier = object()
        application.trade_kline_loader = object()
        application._lock = threading.Lock()
        dispatch_result = TradeSignalDispatchResult(
            (),
            (TradeSignalDispatchFailure("NEW", "仅获取到 200 根已收盘 15m K 线，需要至少 201 根"),),
        )

        with self.assertLogs("crypto_oi_monitor", level="WARNING") as logs, patch(
            "app.dispatch_trade_signals", return_value=dispatch_result
        ), patch("crypto_oi_monitor.trade_dispatch.dispatch_trade_condition_list") as dispatch_list_mock:
            snapshot = application.refresh()

        self.assertEqual(snapshot["notification"]["status"], "partial")
        self.assertEqual(snapshot["notification"]["trade_signal_events"], [])
        self.assertEqual(snapshot["notification"]["trade_signal_failures"][0]["canonical_symbol"], "NEW")
        self.assertEqual(snapshot["notification"]["trade_condition_list_status"], "suppressed")
        dispatch_list_mock.assert_not_called()
        self.assertIn("NEW", logs.output[0])
        json.dumps(snapshot)

    def test_scans_active_trade_states_after_dispatch_failure(self) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.store.trade_states = {
            "PEPE": TradeSignalState(status=NO_ADD),
            "OLD": TradeSignalState(status=REENTRY_COOLDOWN),
        }
        application.notifier = object()
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        doge_state = TradeSignalState(status=NO_ADD)
        updated_doge_state = TradeSignalState(
            status=NO_ADD,
            entry_price=100,
            stop_loss=98,
            entry_atr=2,
            highest_close=106,
            last_processed_candle_close_time=2,
            binance_symbol="DOGEUSDT",
        )

        def fail_after_state_change(*_args, backfill_loader=None, decay_snapshot_loader=None) -> None:
            application.store.trade_states = {
                "PEPE": TradeSignalState(status=REENTRY_COOLDOWN),
                "DOGE": doge_state,
            }
            raise RuntimeError("dispatch failed")

        with self.assertLogs("crypto_oi_monitor", level="ERROR"), patch(
            "app.dispatch_trade_signals", side_effect=fail_after_state_change
        ), patch(
            "app.scan_trade_conditions",
            return_value=TradeConditionScanResult(
                (), (), (("DOGE", updated_doge_state),)
            ),
        ) as scan_mock:
            snapshot = application.refresh()

        scan_mock.assert_called_once_with(
            snapshot,
            None,
            application.trade_kline_loader,
            {
                "PEPE": application.store.trade_states["PEPE"],
                "DOGE": doge_state,
            },
            backfill_loader=None,
        )
        self.assertEqual(application.store.trade_states["DOGE"], updated_doge_state)
        self.assertEqual(snapshot["notification"]["trade_signal_status"], "error")

    def test_dispatch_failure_falls_back_to_initial_states_when_reread_fails(
        self,
    ) -> None:
        application = new_application()
        application.coordinator = FakeCoordinator(
            {"complete": False, "comparisons": []}
        )
        application.store = FakeStore()
        initial_state = TradeSignalState(status=NO_ADD)
        application.notifier = object()
        application.trade_kline_loader = object()
        application._lock = threading.Lock()

        with patch.object(
            application.store,
            "list_trade_signal_states",
            side_effect=[{"PEPE": initial_state}, RuntimeError("database unavailable")],
        ), self.assertLogs("crypto_oi_monitor", level="ERROR"), patch(
            "app.dispatch_trade_signals", side_effect=RuntimeError("dispatch failed")
        ), patch(
            "app.scan_trade_conditions", return_value=TradeConditionScanResult((), ())
        ) as scan_mock:
            snapshot = application.refresh()

        scan_mock.assert_called_once_with(
            snapshot,
            None,
            application.trade_kline_loader,
            {"PEPE": initial_state},
            backfill_loader=None,
        )
        self.assertEqual(snapshot["notification"]["trade_signal_status"], "error")

    def test_exposes_trade_signal_details_to_the_web_summary(self) -> None:
        application = new_application(8_000_000)
        application.coordinator = FakeCoordinator()
        application.store = FakeStore()
        application.notifier = object()
        application.trade_kline_loader = object()
        application._lock = threading.Lock()
        detail = TradeSignalEvent(
            event_type="long",
            canonical_symbol="PEPE",
            candle_close_time=1_722_269_700_000,
            rsi=42.5,
            close=0.00001234,
            ema200=0.00001111,
            oi_to_market_cap=1.2,
            entry_price=0.00001234,
            stop_loss=0.00001000,
            atr=0.00000117,
        )
        scan = TradeConditionScan(
            status="can_long",
            canonical_symbol="PEPE",
            candle_close_time=1_722_269_700_000,
            rsi=42.5,
            close=0.00001234,
            ema200=0.00001111,
            oi_to_market_cap=1.2,
        )
        dispatch_result = TradeSignalDispatchResult(("long",), (), (detail,), (scan,))

        with patch("app.dispatch_trade_signals", return_value=dispatch_result):
            snapshot = application.refresh()

        self.assertEqual(
            snapshot["notification"]["trade_signal_details"],
            [detail.as_dict()],
        )
        self.assertEqual(
            snapshot["notification"]["trade_condition_scans"],
            [scan.as_dict()],
        )
        self.assertEqual(
            snapshot["settings"]["binance_min_turnover_usd"],
            8_000_000,
        )

    def test_summary_exposes_the_current_binance_turnover_threshold(self) -> None:
        application = new_application(8_000_000)
        application._latest = {"complete": True}

        summary = application.summary()

        self.assertEqual(summary["settings"]["binance_min_turnover_usd"], 8_000_000)
        self.assertNotIn("settings", application._latest)

    def test_condition_scans_do_not_send_wecom_lists_on_startup_or_after_an_hour(self) -> None:
        now = datetime(2026, 8, 7, 0, 15, tzinfo=timezone.utc)
        for status in (None, "can_long", "stop_long", "exit_long"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp_dir:
                application = new_application()
                application.coordinator = FakeCoordinator()
                application.store = SnapshotStore(Path(temp_dir) / "monitor.db")
                client = Mock()
                client.post_json.return_value = {"errcode": 0}
                application.notifier = WeComNotifier(
                    "https://wecom.example/webhook", client
                )
                application.trade_kline_loader = object()
                application._lock = threading.Lock()
                scans = () if status is None else (
                    TradeConditionScan(status, "BULLA", 1, 42.5, 101, 100, 1.2),
                )
                dispatch_result = TradeSignalDispatchResult((), (), (), scans)

                with patch("app.dispatch_trade_signals", return_value=dispatch_result), patch(
                    "app.datetime", wraps=datetime
                ) as clock:
                    clock.now.return_value = now
                    first = application.refresh()["notification"].copy()
                    clock.now.return_value = now + timedelta(hours=2)
                    repeated = application.refresh()["notification"].copy()

                client.post_json.assert_not_called()
                for notification in (first, repeated):
                    self.assertEqual(notification["status"], "ok")
                    self.assertIsNone(notification["trade_condition_list_event"])
                    self.assertEqual(
                        notification["trade_condition_scans"],
                        [scan.as_dict() for scan in scans],
                    )

    def test_refresh_sends_only_entry_and_exit_signals_once(self) -> None:
        for initial_status, entry_event in ((None, LONG), (NO_ADD, "resume_long")):
            with (
                self.subTest(initial_status=initial_status),
                tempfile.TemporaryDirectory() as temp_dir,
            ):
                closes = (
                    [100] * 950
                    + [100 + (index % 2) * 2 for index in range(45)]
                    + [97, 98, 102, 102, 100, 100.5]
                )
                candles = [
                    Candle(
                        (index + 1) * FIFTEEN_MINUTES_MILLISECONDS - 1,
                        close + 1, close - 1, close,
                        201 if index == len(closes) - 1 else 100,
                    )
                    for index, close in enumerate(closes)
                ]
                application = new_application()
                application.coordinator = FakeCoordinator({
                    "complete": True,
                    "comparisons": [{
                        "canonical_symbol": "PEPE",
                        "total_oi_usd": 100,
                        "oi_to_market_cap": 1.2,
                        "funding_rate": -0.0001,
                        "contracts": [{"venue": "Binance", "symbol": "PEPEUSDT"}],
                    }],
                })
                application.store = SnapshotStore(Path(temp_dir) / "monitor.db")
                application.store.save_snapshot({
                    "complete": True,
                    "captured_at": "2026-08-07T00:00:00+00:00",
                    "comparisons": [{"canonical_symbol": "PEPE", "total_oi_usd": 90}],
                })
                if initial_status is not None:
                    application.store.set_trade_signal_state(
                        "PEPE", TradeSignalState(
                            status=initial_status,
                            entry_price=100,
                            stop_loss=90,
                            entry_atr=2,
                            highest_close=100.5,
                            last_processed_candle_close_time=candles[-1].close_time,
                            binance_symbol="PEPEUSDT",
                        )
                    )
                client = Mock()
                client.post_json.return_value = {"errcode": 0}
                application.notifier = WeComNotifier(
                    "https://wecom.example/webhook", client
                )
                application.trade_kline_loader = lambda _: candles
                application._lock = threading.Lock()

                entered = application.refresh()["notification"]["trade_signal_events"]
                repeated_entry = application.refresh()["notification"]["trade_signal_events"]
                candles.append(Candle(
                    candles[-1].close_time + FIFTEEN_MINUTES_MILLISECONDS,
                    98.5, 96.5, 97.5, 100,
                ))
                exited = application.refresh()["notification"]["trade_signal_events"]
                repeated_exit = application.refresh()["notification"]["trade_signal_events"]

                self.assertEqual(entered, [entry_event])
                self.assertEqual(repeated_entry, [])
                self.assertEqual(exited, [EXIT_LONG])
                self.assertEqual(repeated_exit, [])
                messages = [
                    call.args[1]["text"]["content"]
                    for call in client.post_json.call_args_list
                ]
                self.assertEqual(len(messages), 2)
                self.assertIn(
                    "交易信号：恢复做多" if initial_status else "交易信号：做多",
                    messages[0],
                )
                self.assertIn("交易信号：必须退出", messages[1])

    def test_registers_bingx_and_lighter_oi_loaders(self) -> None:
        with patch.dict(os.environ, {"COINMARKETCAP_API_KEY": "test-key"}), patch(
            "app.SnapshotStore"
        ) as store_class, patch("app.fetch_bingx_open_interest") as bingx_loader, patch(
            "app.fetch_lighter_open_interest"
        ) as lighter_loader, patch("app.fetch_binance_universe") as universe_loader:
            store_class.return_value.load_latest_snapshot.return_value = None
            application = MonitorApplication(binance_min_turnover_usd=8_000_000)
            universe = {"ETH": object()}

            application.coordinator.universe_loader()
            application.coordinator.venue_loaders["BingX"](universe)
            application.coordinator.venue_loaders["Lighter"](universe)

        self.assertIn("BingX", application.coordinator.venue_loaders)
        self.assertIn("Lighter", application.coordinator.venue_loaders)
        self.assertEqual(bingx_loader.call_args.args[0].timeout_seconds, 12)
        self.assertEqual(bingx_loader.call_args.args[1], {"ETH"})
        self.assertEqual(lighter_loader.call_args.args[1], {"ETH"})
        universe_loader.assert_called_once_with(ANY, 8_000_000)


class ManualRefreshTests(unittest.TestCase):
    def test_manual_refresh_requires_the_configured_token(self) -> None:
        application = new_application()
        application._manual_refresh_token = "test-refresh-token"

        self.assertFalse(application.manual_refresh_is_authorized(None))
        self.assertFalse(application.manual_refresh_is_authorized("wrong-token"))
        self.assertTrue(
            application.manual_refresh_is_authorized("test-refresh-token")
        )

    def test_manual_refresh_is_disabled_without_a_configured_token(self) -> None:
        application = new_application()
        application._manual_refresh_token = None

        self.assertFalse(application.manual_refresh_is_authorized("any-token"))

    def test_limits_successive_manual_refreshes_from_the_last_manual_completion(self) -> None:
        application = new_application()
        application._lock = threading.RLock()
        application._manual_refresh_min_interval_seconds = 120
        times = iter((100.0, 110.0, 150.0))
        application._clock = lambda: next(times)
        application.refresh = lambda: {"complete": True}

        self.assertEqual(application.manual_refresh(), {"complete": True})
        with self.assertRaises(ManualRefreshRejected) as raised:
            application.manual_refresh()

        self.assertEqual(raised.exception.retry_after_seconds, 80)

    def test_rejects_immediately_when_another_refresh_holds_the_lock(self) -> None:
        application = new_application()
        application._lock = threading.Lock()
        application._lock.acquire()
        application._manual_refresh_min_interval_seconds = 120
        application._clock = lambda: 200.0

        try:
            with self.assertRaisesRegex(ManualRefreshRejected, "正在刷新"):
                application.manual_refresh()
        finally:
            application._lock.release()

    def test_rejects_manual_refresh_inside_the_minimum_interval(self) -> None:
        application = new_application()
        application._lock = threading.Lock()
        application._manual_refresh_min_interval_seconds = 120
        application._last_manual_refresh_completed_at = 100.0
        application._clock = lambda: 150.0

        with self.assertRaises(ManualRefreshRejected) as raised:
            application.manual_refresh()

        self.assertEqual(raised.exception.retry_after_seconds, 70)


class JsonResponseTests(unittest.TestCase):
    def test_rejects_non_standard_json_numbers(self) -> None:
        with self.assertRaisesRegex(ValueError, "Out of range float values"):
            encode_json_payload({"ratio": float("nan")})


class StartupConfigurationTests(unittest.TestCase):
    def test_disables_wecom_for_a_whitespace_only_webhook(self) -> None:
        with patch("app.SnapshotStore"), patch.dict(os.environ, {
            "COINMARKETCAP_API_KEY": "test-key",
            "WECOM_ROBOT_WEBHOOK_URL": "  ",
        }):
            self.assertIsNone(MonitorApplication().notifier)

    def test_accepts_zero_log_backups(self) -> None:
        from app import main

        with patch.dict(os.environ, {}, clear=True), patch(
            "sys.argv", ["app.py", "--log-backup-count", "0"]
        ), patch("app.configure_logging") as logging_config, patch(
            "app.MonitorApplication"
        ), patch("app.ThreadingHTTPServer"):
            main()
        logging_config.assert_called_once_with(None, 0)

    def test_sigterm_drains_inflight_refresh_and_closes_server(self) -> None:
        from app import _serve_monitor

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        shutdown = threading.Event()
        server = Mock()
        main_thread = threading.current_thread()

        def refresh():
            started.set()
            if release.wait(2):
                finished.set()

        def request_shutdown():
            if threading.current_thread() is not main_thread:
                shutdown.set()

        def serve_forever():
            self.assertTrue(started.wait(2))
            handler = register.call_args.args[1]
            handler(signal.SIGTERM, None)
            self.assertTrue(shutdown.wait(2))
            self.assertFalse(finished.is_set())

        server.serve_forever.side_effect = serve_forever
        server.shutdown.side_effect = request_shutdown
        server.server_close.side_effect = release.set
        with patch("app.signal.signal", return_value=signal.SIG_DFL) as register:
            _serve_monitor(server, Mock(refresh=refresh), 120)
        self.assertTrue(finished.is_set())
        server.server_close.assert_called_once()
        register.assert_called_with(signal.SIGTERM, signal.SIG_DFL)

    def test_rejects_empty_required_environment_value(self) -> None:
        with patch.dict(os.environ, {"COINMARKETCAP_API_KEY": "   "}):
            with self.assertRaisesRegex(RuntimeError, "must not be empty"):
                required_environment_value("COINMARKETCAP_API_KEY")

    def test_configures_a_daily_rotating_log_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "app.logging.basicConfig"
        ) as basic_config:
            configure_logging(Path(temp_dir) / "monitor.log", 2)
            handler = basic_config.call_args.kwargs["handlers"][0]
            self.assertIsInstance(handler, TimedRotatingFileHandler)
            self.assertEqual(handler.backupCount, 2)
            self.assertTrue(basic_config.call_args.kwargs["force"])
            handler.close()


class DailyLoggingTests(unittest.TestCase):
    def configured_handler(self, path, backup_count=5):
        with patch("app.logging.basicConfig") as basic_config:
            configure_logging(path, backup_count)
        handler = basic_config.call_args.kwargs["handlers"][0]
        return handler

    def emit_at(self, handler, timestamp, message):
        with patch("logging.handlers.time.time", return_value=timestamp):
            record = logging.LogRecord("test", logging.INFO, "", 0, message, (), None)
            handler.handle(record)

    def test_rotates_at_beijing_midnight_with_beijing_archive_date(self):
        before = datetime(2026, 9, 28, 15, 59, 59, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "monitor.log"
            path.write_text("已有日志\n", encoding="utf-8")
            os.utime(path, (before, before))
            handler = self.configured_handler(path)
            try:
                self.emit_at(handler, before, "跨日前")
                self.assertFalse(path.with_name("monitor.log.2026-09-28").exists())
                self.emit_at(handler, before + 1, "跨日后")
                archive = path.with_name("monitor.log.2026-09-28")
                self.assertTrue(archive.exists())
                self.assertIn("已有日志", archive.read_text(encoding="utf-8"))
                self.assertIn("2026-09-28 23:59:59", archive.read_text(encoding="utf-8"))
                current = path.read_text(encoding="utf-8")
                self.assertIn("2026-09-29 00:00:00", current)
                self.assertIn("跨日后", current)
                self.assertNotIn("跨日前", current)
            finally:
                handler.close()

    def test_retains_five_daily_archives_without_removing_legacy_backups(self):
        start = datetime(2026, 9, 20, 16, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "monitor.log"
            path.touch()
            os.utime(path, (start, start))
            legacy = path.with_name("monitor.log.1")
            legacy.write_text("旧备份", encoding="utf-8")
            handler = self.configured_handler(path)
            try:
                for day in range(8):
                    self.emit_at(handler, start + day * 86400, f"day-{day}")
                self.assertEqual(
                    sorted(p.name for p in path.parent.glob("monitor.log.2026-*")),
                    [f"monitor.log.2026-09-{day}" for day in range(23, 28)],
                )
                self.assertEqual(legacy.read_text(encoding="utf-8"), "旧备份")
                self.assertIn("day-7", path.read_text(encoding="utf-8"))
            finally:
                handler.close()

    def test_restart_appends_same_day_and_archives_after_idle_days(self):
        start = datetime(2026, 9, 28, 8, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "monitor.log"
            path.write_text("重启前\n", encoding="utf-8")
            os.utime(path, (start, start))
            handler = self.configured_handler(path)
            try:
                self.emit_at(handler, start + 60, "同日重启后")
                self.assertIn("重启前", path.read_text(encoding="utf-8"))
                self.assertEqual(list(path.parent.glob("monitor.log.*")), [])
            finally:
                handler.close()
            os.utime(path, (start + 60, start + 60))
            handler = self.configured_handler(path)
            try:
                self.emit_at(handler, start + 3 * 86400, "隔日重启后")
                archive = path.with_name("monitor.log.2026-09-28")
                self.assertTrue(archive.exists())
                self.assertIn("同日重启后", archive.read_text(encoding="utf-8"))
                self.assertIn("隔日重启后", path.read_text(encoding="utf-8"))
            finally:
                handler.close()

    def test_restart_after_midnight_write_preserves_previous_day_archive(self):
        midnight = datetime(2026, 9, 28, 16, tzinfo=timezone.utc).timestamp()
        original_compute = TimedRotatingFileHandler.computeRollover
        for legacy_boundary in (False, True):
            with self.subTest(legacy_boundary=legacy_boundary), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "monitor.log"
                archive = path.with_name("monitor.log.2026-09-28")
                archive.write_text("昨日完整日志\n", encoding="utf-8")
                path.write_text("今日零点首条日志\n", encoding="utf-8")
                os.utime(path, (midnight + 0.1, midnight + 0.1))
                # Python 3.10 can return the input time at the rotation boundary.
                with patch.object(
                    TimedRotatingFileHandler,
                    "computeRollover",
                    autospec=True,
                    side_effect=lambda handler, timestamp: (
                        timestamp if legacy_boundary
                        else original_compute(handler, timestamp)
                    ),
                ):
                    handler = self.configured_handler(path)
                try:
                    with patch.object(handler, "doRollover", wraps=handler.doRollover) as rollover:
                        self.emit_at(handler, midnight + 60, "重启后继续写入")
                        # Older Python deletes an existing archive on a repeated rollover.
                        rollover.assert_not_called()
                    self.assertEqual(archive.read_text(encoding="utf-8"), "昨日完整日志\n")
                    self.assertIn("今日零点首条日志", path.read_text(encoding="utf-8"))
                    self.assertIn("重启后继续写入", path.read_text(encoding="utf-8"))
                    self.emit_at(handler, midnight + 86400, "下一日首条日志")
                    today_archive = path.with_name("monitor.log.2026-09-29")
                    self.assertIn("今日零点首条日志", today_archive.read_text(encoding="utf-8"))
                    self.assertIn("重启后继续写入", today_archive.read_text(encoding="utf-8"))
                    self.assertEqual(archive.read_text(encoding="utf-8"), "昨日完整日志\n")
                    self.assertIn("下一日首条日志", path.read_text(encoding="utf-8"))
                finally:
                    handler.close()

    def test_console_timestamp_is_also_beijing_time(self):
        with patch("app.logging.basicConfig") as basic_config:
            configure_logging(None, 5)
        handlers = basic_config.call_args.kwargs.get("handlers", [])
        self.assertEqual(len(handlers), 1)
        handler = handlers[0]
        try:
            record = logging.LogRecord("test", logging.INFO, "", 0, "控制台", (), None)
            record.created = datetime(2026, 9, 28, 16, tzinfo=timezone.utc).timestamp()
            record.msecs = 0
            self.assertIn("2026-09-29 00:00:00", handler.format(record))
        finally:
            handler.close()


class RefreshScheduleTests(unittest.TestCase):
    def test_waits_only_until_the_fixed_refresh_deadline(self) -> None:
        next_deadline, wait_seconds = next_refresh_schedule(
            previous_deadline=0,
            finished_at=90,
            interval_seconds=120,
        )

        self.assertEqual(next_deadline, 120)
        self.assertEqual(wait_seconds, 30)

    def test_waits_a_full_interval_after_a_refresh_exceeds_its_interval(self) -> None:
        next_deadline, wait_seconds = next_refresh_schedule(
            previous_deadline=120,
            finished_at=250,
            interval_seconds=120,
        )

        self.assertEqual(next_deadline, 370)
        self.assertEqual(wait_seconds, 120)

    def test_repeated_overruns_never_create_a_zero_wait_loop(self) -> None:
        next_deadline, wait_seconds = next_refresh_schedule(
            previous_deadline=370,
            finished_at=500,
            interval_seconds=120,
        )

        self.assertEqual(next_deadline, 620)
        self.assertEqual(wait_seconds, 120)


class RefreshIntervalValidationTests(unittest.TestCase):
    def test_accepts_a_positive_refresh_interval(self) -> None:
        self.assertEqual(positive_refresh_seconds("120"), 120)

    def test_rejects_zero_or_negative_refresh_intervals(self) -> None:
        for value in ("0", "-1"):
            with self.subTest(value=value), self.assertRaises(ArgumentTypeError):
                positive_refresh_seconds(value)


if __name__ == "__main__":
    unittest.main()
