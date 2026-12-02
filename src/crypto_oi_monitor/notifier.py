from __future__ import annotations

from typing import Any, Protocol

from .alerts import ENTERED_HIGH_RISK, RECOVERED
from .trade_dispatch import RESUME_LONG, TradeSignalEvent, TradeSignalState
from .trading import (
    INITIAL_RISK_ATR,
    LONG,
    TAKE_PROFIT_FRACTION,
    TradeIndicators,
    TradeSetup,
    take_profit_targets,
)


class WeComHttpClient(Protocol):
    def post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class WeComNotifier:
    def __init__(self, webhook_url: str, client: WeComHttpClient) -> None:
        self.webhook_url = webhook_url
        self.client = client

    def send(self, event: str, comparison: dict[str, Any]) -> None:
        response = self.client.post_json(
            self.webhook_url,
            {"msgtype": "text", "text": {"content": _message(event, comparison)}},
        )
        if response["errcode"] != 0:
            raise RuntimeError(f"WeCom webhook rejected message: {response}")

    def send_trade_signal(
        self,
        signal: TradeSetup,
        comparison: dict[str, Any],
        previous_aggregate_oi_usd: float,
        event_type: str = LONG,
    ) -> None:
        response = self.client.post_json(
            self.webhook_url,
            {
                "msgtype": "text",
                "text": {
                    "content": _trade_message(
                        signal, comparison, previous_aggregate_oi_usd, event_type
                    )
                },
            },
        )
        if response["errcode"] != 0:
            raise RuntimeError(f"WeCom webhook rejected message: {response}")

    def send_exit_long(
        self,
        comparison: dict[str, Any],
        indicators: TradeIndicators,
        state: TradeSignalState,
        reasons: tuple[str, ...],
        cooldown_candles: int,
    ) -> None:
        response = self.client.post_json(
            self.webhook_url,
            {
                "msgtype": "text",
                "text": {
                    "content": _exit_long_message(
                        comparison, indicators, state, reasons, cooldown_candles
                    )
                },
            },
        )
        if response["errcode"] != 0:
            raise RuntimeError(f"WeCom webhook rejected message: {response}")

    def send_trade_condition_list(
        self,
        can_long: tuple[str, ...],
        exit_long: tuple[str, ...],
        periodic: bool,
    ) -> None:
        response = self.client.post_json(
            self.webhook_url,
            {
                "msgtype": "text",
                "text": {
                    "content": _trade_condition_list_message(
                        can_long, exit_long, periodic
                    )
                },
            },
        )
        if response["errcode"] != 0:
            raise RuntimeError(f"WeCom webhook rejected message: {response}")

    def send_take_profit_update(
        self, event: TradeSignalEvent, state: TradeSignalState
    ) -> None:
        response = self.client.post_json(
            self.webhook_url,
            {"msgtype": "text", "text": {"content": _take_profit_message(event, state)}},
        )
        if response["errcode"] != 0:
            raise RuntimeError(f"WeCom webhook rejected message: {response}")


def _message(event: str, comparison: dict[str, Any]) -> str:
    if event == ENTERED_HIGH_RISK:
        title = "【OI 埋伏候选】"
    elif event == RECOVERED:
        title = "【退出 OI 埋伏候选】"
    else:
        raise ValueError(f"Unsupported notification event: {event}")

    return (
        f"{title}\n"
        f"币种：{comparison['canonical_symbol']}\n"
        f"聚合 OI：{comparison['total_oi_usd']:,.2f} USD\n"
        f"市值：{comparison['market_cap_usd']:,.2f} USD\n"
        f"OI / 市值：{comparison['oi_to_market_cap'] * 100:.2f}%"
    )


def _trade_message(
    signal: TradeSetup,
    comparison: dict[str, Any],
    previous_aggregate_oi_usd: float,
    event_type: str,
) -> str:
    if signal.side != LONG:
        raise ValueError(f"Unsupported trade signal side: {signal.side}")
    if event_type == LONG:
        title = "【交易信号：做多】"
        resume_warning = ""
    elif event_type == RESUME_LONG:
        title = "【交易信号：恢复做多】"
        resume_warning = "恢复说明：仅限平仓后重新开仓。\n"
    else:
        raise ValueError(f"Unsupported trade signal event: {event_type}")
    first_target, second_target = take_profit_targets(signal.entry_price, signal.atr)
    return (
        f"{title}\n"
        f"币种：{comparison['canonical_symbol']}｜15m（已收盘）\n"
        f"参考入场：{signal.entry_price:.8f}\n"
        f"止损：{signal.stop_loss:.8f}\n"
        f"TP1 {first_target:.8f}（同时激活移动保护）｜TP2 {second_target:.8f}，"
        f"各参考初始仓位的 {TAKE_PROFIT_FRACTION:.0%}。\n"
        f"{resume_warning}"
        f"资金费率：{comparison['funding_rate'] * 100:.6f}%｜"
        f"OI / 市值：{comparison['oi_to_market_cap'] * 100:.2f}%\n"
        "杠杆参考：2-3倍\n"
        "风控：亏损不补仓；触及止损或收到退出信号时退出。"
    )


def _take_profit_message(event: TradeSignalEvent, state: TradeSignalState) -> str:
    if (
        state.entry_price is None or state.entry_atr is None or state.stop_loss is None
        or state.highest_close is None or event.close is None
    ):
        raise ValueError("Take-profit message requires entry, close and protection prices")
    first_target, second_target = take_profit_targets(state.entry_price, state.entry_atr)
    updates = {
        "protection_activated": "移动止盈保护已激活",
        "protection_raised": "动态保护价已上移",
        "tp1": f"收盘曾达到 TP1 {first_target:.8f}，请核对该档 {TAKE_PROFIT_FRACTION:.0%} 止盈成交",
        "tp2": f"收盘曾达到 TP2 {second_target:.8f}，请核对该档 {TAKE_PROFIT_FRACTION:.0%} 止盈成交",
        "funding_decay": "Binance 资金费率由负转正，可考虑减仓",
        "oi_decay": "高位放量滞涨，价格校正 OI 连降两段，可考虑减仓",
    }
    protection_r = (state.stop_loss - state.entry_price) / (INITIAL_RISK_ATR * state.entry_atr)
    return (
        "【动态止盈提醒】\n"
        f"币种：{event.canonical_symbol}｜15m（已收盘）\n"
        f"收盘：{event.close:.8f}｜最高收盘：{state.highest_close:.8f}\n"
        f"当前保护价：{state.stop_loss:.8f}（{protection_r:+.2f}R）\n"
        f"{'；'.join(updates[reason] for reason in event.reasons)}。\n"
        "请核对实际成交与剩余仓位，再手动调整交易所保护单。"
    )


def _trade_condition_list_message(
    can_long: tuple[str, ...],
    exit_long: tuple[str, ...],
    periodic: bool,
) -> str:
    title = "【交易条件列表定时播报】" if periodic else "【交易条件列表更新】"
    can_long_content = "、".join(can_long) or "暂无"
    exit_long_content = "、".join(exit_long) or "暂无"
    return (
        f"{title}\n\n"
        f"可以做多\n{can_long_content}\n\n"
        f"必须退出\n{exit_long_content}"
    )


def _exit_long_message(
    comparison: dict[str, Any],
    indicators: TradeIndicators,
    state: TradeSignalState,
    reasons: tuple[str, ...],
    cooldown_candles: int,
) -> str:
    if state.entry_price is None or state.stop_loss is None:
        raise ValueError("Exit-long message requires entry and stop-loss prices")
    reference_return = (indicators.close - state.entry_price) / state.entry_price
    protection_label = "移动保护价" if state.stop_loss > state.entry_price else "止损"
    return (
        "【交易信号：必须退出】\n"
        f"币种：{comparison['canonical_symbol']}｜15m（已收盘）\n"
        f"收盘价：{indicators.close:.8f}｜"
        f"{protection_label}：{state.stop_loss:.8f}｜相对参考入场：{reference_return:+.2%}\n"
        f"原因：{'；'.join(_reason_text(reason) for reason in reasons)}。\n"
        "操作：退出，不要补仓。\n"
        f"重新开仓：等待 {cooldown_candles} 根 15m K 线，并重新满足做多条件。"
    )


def _reason_text(reason: str) -> str:
    labels = {
        "oi_to_market_cap_not_above_90": "OI / 市值未高于 90%",
        "oi_to_market_cap_in_ambush_zone": "历史规则：OI / 市值高于 200%",
        "aggregate_oi_history_unavailable": "缺少15分钟前聚合 OI",
        "aggregate_oi_not_increasing_after_price_adjustment": "价格校正后的聚合 OI 未较15分钟前增加",
        "ema200_not_crossed_up": "最近3根已收盘15m K线内未上穿 EMA200，或当前已回到 EMA200 下方",
        "ema200_breakout_before_cooldown_end": "EMA200 突破发生在冷却结束前",
        "ema200_not_rising": "EMA200 未向上倾斜",
        "quote_volume_not_increasing": "15m USDT 成交额未较上一根增加",
        "quote_volume_not_above_average": "15m 成交额未突破前20根均量的2倍",
        "close_not_above_ema200": "15m 收盘价未高于 EMA200",
        "rsi_not_below_60": "RSI(14) 未低于 60",
        "rsi_not_rising": "RSI(14) 未回升",
        "atr_stop_loss": "已触及 2 × ATR 止损",
        "trailing_take_profit": "已触及移动止盈保护价",
        "close_below_ema200_exit_buffer": "15m 收盘价低于 EMA200 − 0.5 × ATR",
        "two_closes_below_ema200": "连续两根 15m 收盘价低于 EMA200",
    }
    try:
        return labels[reason]
    except KeyError as error:
        raise ValueError(f"Unsupported trade reason: {reason}") from error
