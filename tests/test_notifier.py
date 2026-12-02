import unittest

from crypto_oi_monitor.alerts import ENTERED_HIGH_RISK, RECOVERED
from crypto_oi_monitor.notifier import WeComNotifier
from crypto_oi_monitor.trade_dispatch import TradeSignalEvent, TradeSignalState
from crypto_oi_monitor.trading import LONG, TradeIndicators, TradeSetup


class RecordingClient:
    def __init__(self) -> None:
        self.sent = []

    def post_json(self, url, payload):
        self.sent.append((url, payload))
        return {"errcode": 0}


def _indicators(rsi: float = 45, close: float = 101, ema200: float = 100) -> TradeIndicators:
    return TradeIndicators(
        candle_close_time=1_000,
        previous_close=99,
        close=close,
        rsi=rsi,
        previous_rsi=rsi - 1,
        ema200=ema200,
        previous_ema200=ema200 - 0.1,
        ema200_slope_reference=ema200 - 0.2,
        atr=3,
        quote_volume=120,
        previous_quote_volume=100,
        average_quote_volume=90,
        ema200_breakout_candles_ago=0,
    )


class WeComNotifierTests(unittest.TestCase):
    def test_sends_trade_condition_lists_with_symbols_only(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send_trade_condition_list(
            ("AKE", "BULLA"), ("KOMA",), periodic=False
        )

        payload = client.sent[0][1]
        content = payload["text"]["content"]
        self.assertEqual(payload["msgtype"], "text")
        self.assertIn("交易条件列表更新", content)
        self.assertIn("AKE、BULLA", content)
        self.assertNotIn("停止做多", content)
        self.assertIn("必须退出", content)
        self.assertIn("KOMA", content)
        self.assertNotIn("RSI", content)
        self.assertNotIn("OI / 市值", content)

    def test_sends_hourly_trade_condition_lists_with_periodic_title(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send_trade_condition_list((), (), periodic=True)

        content = client.sent[0][1]["text"]["content"]
        self.assertIn("交易条件列表定时播报", content)
        self.assertIn("暂无", content)

    def test_sends_ambush_candidate_with_aggregate_metrics_only(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send(
            ENTERED_HIGH_RISK,
            {
                "canonical_symbol": "PEPE",
                "market_cap_usd": 100,
                "total_oi_usd": 250,
                "oi_to_market_cap": 2.5,
                "contracts": [
                    {"venue": "Binance", "oi_usd": 200},
                    {"venue": "OKX", "oi_usd": 50},
                ],
            },
        )

        self.assertEqual(client.sent[0][0], "https://wecom.example/webhook")
        payload = client.sent[0][1]
        self.assertEqual(payload["msgtype"], "text")
        content = payload["text"]["content"]
        self.assertIn("OI 埋伏候选", content)
        self.assertIn("PEPE", content)
        self.assertIn("250.00 USD", content)
        self.assertIn("250.00%", content)
        self.assertNotIn("交易所明细", content)
        self.assertNotIn("Bybit", content)
        self.assertNotIn("<font", content)
        self.assertNotIn("**", content)

    def test_sends_ambush_candidate_exit_reminder(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send(
            RECOVERED,
            {
                "canonical_symbol": "PEPE",
                "market_cap_usd": 100,
                "total_oi_usd": 150,
                "oi_to_market_cap": 1.5,
                "contracts": [],
            },
        )

        payload = client.sent[0][1]
        self.assertEqual(payload["msgtype"], "text")
        content = payload["text"]["content"]
        self.assertIn("退出 OI 埋伏候选", content)
        self.assertNotIn("交易所明细", content)
        self.assertNotIn("<font", content)
        self.assertNotIn("**", content)

    def test_sends_long_trade_signal_with_entry_and_stop(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send_trade_signal(
            TradeSetup(
                side=LONG,
                candle_close_time=1_000,
                entry_price=246,
                stop_loss=240,
                rsi=35,
                previous_rsi=10,
                previous_close=228,
                ema200=229,
                previous_ema200=228.5,
                ema200_slope_reference=228,
                atr=3,
                quote_volume=1_200_000,
                previous_quote_volume=1_000_000,
                average_quote_volume=900_000,
            ),
            {
                "canonical_symbol": "PEPE",
                "oi_to_market_cap": 1.2,
                "total_oi_usd": 120,
                "market_cap_usd": 100,
                "funding_rate": -0.00012345,
                "contracts": [],
            },
            110,
        )

        payload = client.sent[0][1]
        content = payload["text"]["content"]
        self.assertEqual(payload["msgtype"], "text")
        self.assertIn("交易信号：做多", content)
        self.assertIn("币种：PEPE｜15m（已收盘）", content)
        self.assertIn("参考入场：246.00000000", content)
        self.assertIn("止损：240.00000000", content)
        self.assertIn("TP1 255.00000000", content)
        self.assertIn("TP2 264.00000000", content)
        self.assertIn("各参考初始仓位的 35%", content)
        self.assertIn("资金费率：-0.012345%｜OI / 市值：120.00%", content)
        self.assertIn("亏损不补仓", content)
        self.assertIn("触及止损或收到退出信号时退出", content)
        self.assertIn("杠杆参考：2-3倍", content)
        self.assertEqual(len(content.splitlines()), 8)
        self.assertNotIn("做多条件", content)
        self.assertNotIn("RSI", content)
        self.assertNotIn("EMA200", content)
        self.assertNotIn("ATR", content)
        self.assertNotIn("成交额", content)
        self.assertNotIn("聚合 OI", content)
        self.assertNotIn("<font", content)
        self.assertNotIn("**", content)

    def test_sends_resume_long_message_with_no_averaging_warning(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        signal = TradeSetup(
            side=LONG,
            candle_close_time=1_000,
            entry_price=246,
            stop_loss=240,
            rsi=55,
            previous_rsi=50,
            previous_close=228,
            ema200=229,
            previous_ema200=228.5,
            ema200_slope_reference=228,
            atr=3,
            quote_volume=1_200_000,
            previous_quote_volume=1_000_000,
            average_quote_volume=900_000,
        )
        notifier.send_trade_signal(
            signal,
            {
                "canonical_symbol": "PEPE",
                "oi_to_market_cap": 1.2,
                "total_oi_usd": 120,
                "funding_rate": -0.00012345,
            },
            110,
            "resume_long",
        )

        content = client.sent[0][1]["text"]["content"]
        self.assertIn("交易信号：恢复做多", content)
        self.assertIn("资金费率：-0.012345%", content)
        self.assertIn("仅限平仓后重新开仓", content)
        self.assertIn("亏损不补仓", content)
        self.assertEqual(len(content.splitlines()), 9)

    def test_sends_grouped_take_profit_update_with_reference_prices(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)
        notifier.send_take_profit_update(
            TradeSignalEvent(
                "take_profit_update", "PEPE", 1_000, 60, 106, 100, 1.2,
                reasons=("protection_activated", "tp1", "funding_decay"),
            ),
            TradeSignalState("long", entry_price=100, stop_loss=102, entry_atr=2, highest_close=106),
        )
        self.assertEqual(len(client.sent), 1)
        content = client.sent[0][1]["text"]["content"]
        self.assertIn("当前保护价：102.00000000（+0.50R）", content)
        self.assertIn("收盘曾达到 TP1 106.00000000", content)
        self.assertIn("资金费率由负转正", content)

    def test_sends_must_exit_message_with_stop_and_cooldown(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send_exit_long(
            {"canonical_symbol": "PEPE", "oi_to_market_cap": 1.2},
            _indicators(40, 97, 100),
            TradeSignalState("long", 100, 98, None, 1, 100),
            ("atr_stop_loss", "close_below_ema200_exit_buffer"),
            6,
        )

        content = client.sent[0][1]["text"]["content"]
        self.assertIn("交易信号：必须退出", content)
        self.assertIn("币种：PEPE｜15m（已收盘）", content)
        self.assertIn("收盘价：97.00000000｜止损：98.00000000", content)
        self.assertIn(
            "原因：已触及 2 × ATR 止损；15m 收盘价低于 EMA200 − 0.5 × ATR。",
            content,
        )
        self.assertIn("操作：退出，不要补仓", content)
        self.assertIn("等待 6 根 15m K 线", content)
        self.assertIn("并重新满足做多条件", content)
        self.assertEqual(len(content.splitlines()), 6)
        self.assertIn("相对参考入场：-3.00%", content)
        self.assertNotIn("EMA200：", content)
        self.assertNotIn("OI / 市值", content)

    def test_sends_must_exit_when_market_cap_is_temporarily_unavailable(self) -> None:
        client = RecordingClient()
        notifier = WeComNotifier("https://wecom.example/webhook", client)

        notifier.send_exit_long(
            {"canonical_symbol": "PEPE", "oi_to_market_cap": None},
            _indicators(40, 97, 100),
            TradeSignalState("long", 100, 98, None, 1, 100),
            ("atr_stop_loss",),
            6,
        )

        content = client.sent[0][1]["text"]["content"]
        self.assertIn("交易信号：必须退出", content)
        self.assertIn("收盘价：97.00000000｜止损：98.00000000", content)
        self.assertIn("原因：已触及 2 × ATR 止损。", content)
        self.assertNotIn("OI / 市值", content)

    def test_rejects_short_trade_signals(self) -> None:
        notifier = WeComNotifier("https://wecom.example/webhook", RecordingClient())

        with self.assertRaisesRegex(ValueError, "Unsupported trade signal side"):
            notifier.send_trade_signal(
                TradeSetup(
                    side="short",
                    candle_close_time=1_000,
                    entry_price=246,
                    stop_loss=250,
                    rsi=65,
                    previous_rsi=90,
                    previous_close=251,
                    ema200=250,
                    previous_ema200=250,
                    ema200_slope_reference=249,
                    atr=3,
                    quote_volume=1_200_000,
                    previous_quote_volume=1_000_000,
                    average_quote_volume=900_000,
                ),
                {"canonical_symbol": "PEPE", "oi_to_market_cap": 1.2},
                110,
            )


if __name__ == "__main__":
    unittest.main()
