import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from crypto_oi_monitor.storage import SnapshotStore
from crypto_oi_monitor.trade_dispatch import TradeConditionListState, TradeSignalState


class TrackingConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        super().close()


class SnapshotStoreTests(unittest.TestCase):
    def test_connection_commits_and_closes_after_success(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "monitor.db"
            store = SnapshotStore(database_path)
            connection = sqlite3.connect(database_path, factory=TrackingConnection)

            with patch.object(store, "_connect", return_value=connection):
                store.set_alert_status("ETH", "high_risk")

            self.assertEqual(connection.close_calls, 1)
            self.assertEqual(store.get_alert_status("ETH"), "high_risk")

    def test_connection_rolls_back_and_closes_after_exception(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "monitor.db"
            store = SnapshotStore(database_path)
            connection = sqlite3.connect(database_path, factory=TrackingConnection)

            with patch.object(store, "_connect", return_value=connection):
                with self.assertRaisesRegex(RuntimeError, "write failed"):
                    with store._connection() as managed_connection:
                        managed_connection.execute(
                            "INSERT INTO alert_states (canonical_symbol, status) VALUES (?, ?)",
                            ("ETH", "high_risk"),
                        )
                        raise RuntimeError("write failed")

            self.assertEqual(connection.close_calls, 1)
            self.assertIsNone(store.get_alert_status("ETH"))

    def test_rejects_non_standard_json_numbers_in_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")

            with self.assertRaisesRegex(ValueError, "Out of range float values"):
                store.save_snapshot(
                    {
                        "captured_at": "2026-08-12T00:00:00+00:00",
                        "comparisons": [{"oi_to_market_cap": float("nan")}],
                    }
                )
    def test_migrates_existing_condition_list_state_with_empty_must_exit_group(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "monitor.db"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    """
                    CREATE TABLE trade_condition_list_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        can_long_symbols TEXT NOT NULL,
                        stop_long_symbols TEXT NOT NULL,
                        last_sent_at TEXT
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO trade_condition_list_state (
                        id, can_long_symbols, stop_long_symbols, last_sent_at
                    ) VALUES (1, '[\"AKE\"]', '[\"ON\"]', NULL)
                    """
                )
                connection.commit()
            finally:
                connection.close()

            state = SnapshotStore(database_path).get_trade_condition_list_state()

            self.assertEqual(state.can_long, ("AKE",))
            self.assertEqual(state.stop_long, ("ON",))
            self.assertEqual(state.exit_long, ())

    def test_persists_latest_snapshot_and_alert_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            snapshot = {"captured_at": "2026-07-24T00:00:00+00:00", "complete": True}

            store.save_snapshot(snapshot)
            store.set_alert_status("ETH", "high_risk")

            self.assertEqual(store.load_latest_snapshot(), snapshot)
            self.assertEqual(store.get_alert_status("ETH"), "high_risk")
            self.assertIsNone(store.get_alert_status("BTC"))

    def test_loads_closest_complete_snapshot_near_target_and_prefers_earlier_tie(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            earlier = {
                "captured_at": "2026-08-07T00:14:00+00:00",
                "complete": True,
            }
            store.save_snapshot(earlier)
            store.save_snapshot(
                {
                    "captured_at": "2026-08-07T00:15:00+00:00",
                    "complete": False,
                }
            )
            store.save_snapshot(
                {
                    "captured_at": "2026-08-07T00:16:00+00:00",
                    "complete": True,
                }
            )

            result = store.load_complete_snapshot_near(
                datetime(2026, 8, 7, 0, 15, tzinfo=timezone.utc),
                timedelta(minutes=5),
            )

            self.assertEqual(result, earlier)

    def test_returns_none_when_no_complete_snapshot_is_within_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            store.save_snapshot(
                {
                    "captured_at": "2026-08-07T00:09:59+00:00",
                    "complete": True,
                }
            )
            store.save_snapshot(
                {
                    "captured_at": "2026-08-07T00:15:00+00:00",
                    "complete": False,
                }
            )

            result = store.load_complete_snapshot_near(
                datetime(2026, 8, 7, 0, 15, tzinfo=timezone.utc),
                timedelta(minutes=5),
            )

            self.assertIsNone(result)

    def test_persists_and_clears_trade_signal_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")

            state = TradeSignalState(
                "long",
                100,
                96,
                None,
                2,
                106,
                1234,
                "ETHUSDT",
                "ETH:123",
            )
            store.set_trade_signal_state("ETH", state)

            self.assertEqual(store.get_trade_signal_state("ETH"), state)
            self.assertEqual(store.list_trade_signal_states(), {"ETH": state})
            store.clear_trade_signal_state("ETH")
            self.assertIsNone(store.get_trade_signal_state("ETH"))

    def test_persists_notification_delivery_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "monitor.db"
            store = SnapshotStore(database_path)

            self.assertFalse(store.notification_was_delivered("trade:exit:ETH:123"))
            store.mark_notification_delivered("trade:exit:ETH:123")

            reopened = SnapshotStore(database_path)
            self.assertTrue(
                reopened.notification_was_delivered("trade:exit:ETH:123")
            )

    def test_recovers_pending_trade_state_after_a_delivered_notification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "monitor.db"
            store = SnapshotStore(database_path)
            target = TradeSignalState(
                status="reentry_cooldown",
                cooldown_until_candle_close_time=456,
                binance_symbol="ETHUSDT",
                position_id="ETH:123",
            )

            store.mark_trade_notification_delivered(
                "trade:exit:ETH:123", "ETH", target
            )
            reopened = SnapshotStore(database_path)

            self.assertEqual(reopened.get_trade_signal_state("ETH"), target)

    def test_recovers_take_profit_stage_and_notification_price_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "monitor.db"
            store = SnapshotStore(database_path)
            target = TradeSignalState(
                status="no_add", entry_price=100, stop_loss=108,
                entry_atr=2, highest_close=112, position_id="ETH:123",
                last_notified_stop_loss=108, notified_tp_stage=2,
                funding_decay_notified=True, oi_decay_notified=True,
            )
            event_id = "trade:take_profit_update:ETH:ETH:123:456:tp2"
            store.mark_trade_notification_delivered(event_id, "ETH", target)

            reopened = SnapshotStore(database_path)
            self.assertTrue(reopened.notification_was_delivered(event_id))
            self.assertEqual(reopened.get_trade_signal_state("ETH"), target)

    def test_does_not_reapply_a_finalized_trade_state_transition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "monitor.db"
            store = SnapshotStore(database_path)
            delivered = TradeSignalState(
                status="reentry_cooldown",
                cooldown_until_candle_close_time=456,
                binance_symbol="ETHUSDT",
                position_id="ETH:123",
            )
            newer = TradeSignalState(
                status="long",
                entry_price=100,
                stop_loss=98,
                entry_atr=1,
                highest_close=100,
                binance_symbol="ETHUSDT",
                position_id="ETH:789",
            )

            event_id = "trade:exit_long:ETH:ETH:123"
            store.mark_trade_notification_delivered(event_id, "ETH", delivered)
            store.set_trade_signal_state("ETH", delivered)
            store.mark_trade_notification_state_applied(event_id)
            store.set_trade_signal_state("ETH", newer)

            reopened = SnapshotStore(database_path)
            self.assertEqual(reopened.get_trade_signal_state("ETH"), newer)

    def test_migrates_legacy_active_trade_state_with_trailing_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "monitor.db"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    """
                    CREATE TABLE trade_signal_states (
                        canonical_symbol TEXT PRIMARY KEY,
                        side TEXT NOT NULL,
                        entry_price REAL,
                        stop_loss REAL,
                        cooldown_until_candle_close_time INTEGER
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO trade_signal_states (
                        canonical_symbol, side, entry_price, stop_loss
                    ) VALUES ('ETH', 'long', 100, 96)
                    """
                )
                connection.commit()
            finally:
                connection.close()

            with self.assertLogs("crypto_oi_monitor.storage", level="INFO"):
                state = SnapshotStore(database_path).get_trade_signal_state("ETH")

            self.assertEqual(
                state,
                TradeSignalState("long", 100, 96, None, 2, 100, None),
            )

    def test_clears_legacy_active_state_when_entry_atr_cannot_be_derived(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "monitor.db"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    """
                    CREATE TABLE trade_signal_states (
                        canonical_symbol TEXT PRIMARY KEY,
                        side TEXT NOT NULL,
                        entry_price REAL,
                        stop_loss REAL,
                        cooldown_until_candle_close_time INTEGER
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO trade_signal_states (
                        canonical_symbol, side, entry_price, stop_loss
                    ) VALUES ('ETH', 'long', 100, 101)
                    """
                )
                connection.commit()
            finally:
                connection.close()

            with self.assertLogs("crypto_oi_monitor.storage", level="WARNING"):
                store = SnapshotStore(database_path)

            self.assertIsNone(store.get_trade_signal_state("ETH"))

    def test_clears_legacy_long_state_without_exit_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            connection = store._connect()
            try:
                connection.execute(
                    "INSERT INTO trade_signal_states (canonical_symbol, side) VALUES (?, ?)",
                    ("ETH", "long"),
                )
                connection.commit()
            finally:
                connection.close()

            with self.assertLogs("crypto_oi_monitor.storage", level="WARNING"):
                self.assertIsNone(store.get_trade_signal_state("ETH"))
            connection = store._connect()
            try:
                self.assertIsNone(
                    connection.execute(
                        "SELECT 1 FROM trade_signal_states WHERE canonical_symbol = ?",
                        ("ETH",),
                    ).fetchone()
                )
            finally:
                connection.close()

    def test_persists_trade_condition_list_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")

            store.set_trade_condition_list_state(
                TradeConditionListState(
                    ("AKE",),
                    ("ON",),
                    ("KOMA",),
                    datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc),
                )
            )

            state = store.get_trade_condition_list_state()

            self.assertEqual(state.can_long, ("AKE",))
            self.assertEqual(state.stop_long, ("ON",))
            self.assertEqual(state.exit_long, ("KOMA",))
            self.assertEqual(
                state.last_sent_at,
                datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc),
            )

    def test_clears_alert_and_trade_states_outside_active_comparisons(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            store.set_alert_status("ETH", "high_risk")
            store.set_alert_status("DOGE", "high_risk")
            store.set_trade_signal_state(
                "ETH", TradeSignalState("long", 100, 98, None, 1, 100, 1234)
            )
            store.set_trade_signal_state("DOGE", TradeSignalState("short"))

            removed_alerts, removed_trade_signals = store.clear_states_outside({"ETH"})

            self.assertEqual((removed_alerts, removed_trade_signals), (1, 1))
            self.assertEqual(store.get_alert_status("ETH"), "high_risk")
            self.assertEqual(
                store.get_trade_signal_state("ETH"),
                TradeSignalState("long", 100, 98, None, 1, 100, 1234),
            )
            self.assertIsNone(store.get_alert_status("DOGE"))
            self.assertIsNone(store.get_trade_signal_state("DOGE"))

    def test_prunes_snapshots_older_than_retention_period(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db", retention_days=1)
            store.save_snapshot({"captured_at": "2026-07-01T00:00:00+00:00"})
            latest = {"captured_at": "2026-07-03T00:00:00+00:00"}

            store.save_snapshot(latest)

            self.assertEqual(store.load_latest_snapshot(), latest)
            connection = store._connect()
            try:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
            finally:
                connection.close()

    def test_prunes_past_sqlite_parameter_limit_and_respects_timezone(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db", retention_days=1)
            original_connect = store._connect

            def open_with_small_variable_limit():
                connection = original_connect()
                connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
                return connection

            with store._connection() as connection:
                connection.executemany(
                    "INSERT INTO snapshots (captured_at, payload) VALUES (?, '{}')",
                    [("2026-07-03T00:00:00+08:00",)] * 12
                    + [("2026-07-02T20:00:00-04:00",)],
                )
            with patch.object(store, "_connect", side_effect=open_with_small_variable_limit):
                store.save_snapshot({"captured_at": "2026-07-04T00:00:00+00:00"})
            with store._connection() as connection:
                rows = connection.execute("SELECT captured_at FROM snapshots ORDER BY id").fetchall()
                self.assertIn(
                    "snapshots_captured_at", {index[1] for index in connection.execute("PRAGMA index_list(snapshots)")}
                )
            self.assertEqual(rows, [("2026-07-02T20:00:00-04:00",), ("2026-07-04T00:00:00+00:00",)])

    def test_skips_vacuum_when_free_space_is_below_twice_database_size(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            available = store.database_path.stat().st_size * 2 - 1
            with patch("crypto_oi_monitor.storage.shutil.disk_usage", return_value=SimpleNamespace(free=available)), patch.object(store, "_connect") as connect:
                with self.assertLogs("crypto_oi_monitor.storage", level="ERROR"):
                    store._compact_database()
            connect.assert_not_called()

    def test_keeps_only_latest_snapshot_when_free_disk_is_low(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "crypto_oi_monitor.storage.shutil.disk_usage",
            return_value=SimpleNamespace(free=0),
        ):
            store = SnapshotStore(
                Path(temp_dir) / "monitor.db", min_free_bytes=1
            )
            with patch.object(store, "_compact_database") as compact, self.assertLogs(
                "crypto_oi_monitor.storage", level="ERROR"
            ):
                store.save_snapshot({"captured_at": "2026-07-01T00:00:00+00:00"})
                latest = {"captured_at": "2026-07-01T00:02:00+00:00"}
                store.save_snapshot(latest)

            self.assertEqual(store.load_latest_snapshot(), latest)
            self.assertEqual(compact.call_count, 1)
            connection = store._connect()
            try:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
            finally:
                connection.close()

    def test_compacts_after_low_disk_cleanup_when_space_is_available(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "crypto_oi_monitor.storage.shutil.disk_usage",
            side_effect=[
                SimpleNamespace(free=0),
                SimpleNamespace(free=0),
                SimpleNamespace(free=0),
                SimpleNamespace(free=0),
                SimpleNamespace(free=0),
                SimpleNamespace(free=0),
                SimpleNamespace(free=10**9),
                SimpleNamespace(free=10**9),
            ],
        ):
            store = SnapshotStore(
                Path(temp_dir) / "monitor.db", min_free_bytes=1
            )
            with self.assertLogs("crypto_oi_monitor.storage", level="ERROR"):
                store.save_snapshot({"captured_at": "2026-07-01T00:00:00+00:00"})
                latest = {"captured_at": "2026-07-01T00:02:00+00:00"}
                store.save_snapshot(latest)

            self.assertEqual(store.load_latest_snapshot(), latest)
            connection = store._connect()
            try:
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
                    1,
                )
            finally:
                connection.close()

    def test_checks_disk_space_before_inserting_a_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SnapshotStore(Path(temp_dir) / "monitor.db")
            store.save_snapshot({"captured_at": "2026-07-01T00:00:00+00:00"})
            store.save_snapshot({"captured_at": "2026-07-01T00:02:00+00:00"})
            snapshot_counts: list[int] = []

            def record_snapshot_count() -> None:
                connection = store._connect()
                try:
                    snapshot_counts.append(
                        connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
                    )
                finally:
                    connection.close()

            with patch.object(store, "_protect_disk_space", side_effect=record_snapshot_count):
                store.save_snapshot({"captured_at": "2026-07-01T00:04:00+00:00"})

        self.assertEqual(snapshot_counts, [2, 3])


if __name__ == "__main__":
    unittest.main()
