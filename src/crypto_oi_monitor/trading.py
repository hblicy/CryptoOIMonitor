from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import logging
import math
from statistics import median
from typing import Any, Protocol


RSI_PERIOD = 14
ATR_PERIOD = 14
EMA_PERIOD = 200
EMA_WARMUP_CANDLES = 1000
REQUIRED_CLOSED_CANDLES = EMA_WARMUP_CANDLES + 1
BINANCE_KLINE_FETCH_LIMIT = 1500
FIFTEEN_MINUTES_MILLISECONDS = 15 * 60 * 1000
EMA_SLOPE_LOOKBACK = 5
EMA_BREAKOUT_LOOKBACK = 3
VOLUME_AVERAGE_PERIOD = 20
VOLUME_BREAKOUT_MULTIPLIER = 2.0
EXIT_EMA_ATR_BUFFER = 0.5
TRAILING_ACTIVATION_ATR = 3
TRAILING_PROFIT_FLOOR_ATR = 1
TRAILING_DISTANCE_ATR = 2
INITIAL_RISK_ATR = 2
SECOND_TAKE_PROFIT_ATR = 6
TAIL_TRAILING_DISTANCE_ATR = 1.5
TAKE_PROFIT_FRACTION = 0.35
COOLDOWN_BASELINE_CANDLES = 96
LONG = "long"
BINANCE_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
LOGGER = logging.getLogger(__name__)


class BinanceKlineHttpClient(Protocol):
    def get_json(self, url: str, params: dict[str, str]) -> Any: ...


@dataclass(frozen=True)
class Candle:
    close_time: int
    high: float
    low: float
    close: float
    quote_volume: float

    def __post_init__(self) -> None:
        prices = (self.high, self.low, self.close)
        if not all(math.isfinite(value) and value > 0 for value in prices):
            raise ValueError("Candle prices must be finite positive")
        if self.high < self.low:
            raise ValueError("Candle high must not be below low")
        if not self.low <= self.close <= self.high:
            raise ValueError("Candle close must be within the high-low range")
        if not math.isfinite(self.quote_volume) or self.quote_volume < 0:
            raise ValueError("Candle quote volume must be finite non-negative")


@dataclass(frozen=True)
class TradeSetup:
    side: str
    candle_close_time: int
    entry_price: float
    stop_loss: float
    rsi: float
    previous_rsi: float
    previous_close: float
    ema200: float
    previous_ema200: float
    ema200_slope_reference: float
    atr: float
    quote_volume: float
    previous_quote_volume: float
    average_quote_volume: float


@dataclass(frozen=True)
class TradeIndicators:
    candle_close_time: int
    previous_close: float
    close: float
    rsi: float
    previous_rsi: float
    ema200: float
    previous_ema200: float
    ema200_slope_reference: float
    atr: float
    quote_volume: float
    previous_quote_volume: float
    average_quote_volume: float
    ema200_breakout_candles_ago: int | None


def fetch_binance_closed_candles(
    client: BinanceKlineHttpClient, symbol: str
) -> list[Candle]:
    payload = client.get_json(
        BINANCE_KLINES_URL,
        {
            "symbol": symbol,
            "interval": "15m",
            "limit": str(BINANCE_KLINE_FETCH_LIMIT),
        },
    )
    candles = [_parse_binance_candle(row) for row in payload[:-1]]
    if len(candles) < REQUIRED_CLOSED_CANDLES:
        raise ValueError(
            "Binance returned only "
            f"{len(candles)} closed candles; EMA200 requires at least "
            f"{REQUIRED_CLOSED_CANDLES} closed candles"
        )
    return candles


def _parse_binance_candle(candle: list[Any]) -> Candle:
    return Candle(
        close_time=int(candle[6]),
        high=float(candle[2]),
        low=float(candle[3]),
        close=float(candle[4]),
        quote_volume=float(candle[7]),
    )


def backfill_binance_closed_candles(
    client: BinanceKlineHttpClient,
    symbol: str,
    candles: list[Candle],
    last_processed_close_time: int,
) -> list[Candle]:
    first_unprocessed = bisect_right(
        candles, last_processed_close_time, key=lambda candle: candle.close_time
    )
    if first_unprocessed == len(candles):
        return candles

    interval = FIFTEEN_MINUTES_MILLISECONDS
    result = candles[:first_unprocessed]
    # Warmup uses a count of observed closes. Only unprocessed risk candles need continuity.
    warmup_needed = REQUIRED_CLOSED_CANDLES - 1
    end_close = min(last_processed_close_time, candles[0].close_time - interval)
    while len(result) < warmup_needed:
        count = min(warmup_needed - len(result), BINANCE_KLINE_FETCH_LIMIT)
        page = _fetch_binance_history_page(client, symbol, count, end_close)
        if not page:
            raise ValueError(
                f"Binance closed K-line history does not provide EMA200 warmup for {symbol}"
            )
        times = [candle.close_time for candle in page]
        if len(page) > count or times != sorted(set(times)) or times[-1] > end_close:
            raise ValueError(f"Binance returned an invalid EMA200 warmup page for {symbol}")
        result = page + result
        end_close = times[0] - interval

    expected_close = last_processed_close_time + interval
    for candle in candles[first_unprocessed:]:
        gap = candle.close_time - expected_close
        if gap < 0 or gap % interval:
            raise ValueError(f"Binance closed K-line is not aligned to the replay interval for {symbol}")
        while expected_close < candle.close_time:
            count = min(
                (candle.close_time - expected_close) // interval, BINANCE_KLINE_FETCH_LIMIT
            )
            end_close = expected_close + (count - 1) * interval
            page = _fetch_binance_history_page(
                client, symbol, count, end_close, first_close=expected_close
            )
            expected = list(range(expected_close, end_close + 1, interval))
            if [row.close_time for row in page] != expected:
                raise ValueError(
                    "Binance closed K-line history does not cover the trailing replay gap "
                    f"for {symbol}: requested close times {expected_close}–{end_close}, "
                    f"received {len(page)} of {count} candles"
                )
            result.extend(page)
            expected_close = end_close + interval
        result.append(candle)
        expected_close = candle.close_time + interval
    backfilled_count = len(result) - len(candles)
    if backfilled_count:
        LOGGER.info("补拉 %s 根已收盘 Binance 15m K 线用于回放：%s", backfilled_count, symbol)
    return result


def _fetch_binance_history_page(
    client: BinanceKlineHttpClient,
    symbol: str,
    count: int,
    end_close: int,
    *,
    first_close: int | None = None,
) -> list[Candle]:
    params = {"symbol": symbol, "interval": "15m", "limit": str(count), "endTime": str(end_close)}
    if first_close is not None:
        params["startTime"] = str(first_close - FIFTEEN_MINUTES_MILLISECONDS + 1)
    return [_parse_binance_candle(row) for row in client.get_json(BINANCE_KLINES_URL, params)]


def evaluate_trade_setup(candles: list[Candle]) -> TradeSetup | None:
    indicators = trade_indicators(candles)
    if entry_reasons(indicators):
        return None
    return TradeSetup(
        LONG,
        indicators.candle_close_time,
        indicators.close,
        indicators.close - INITIAL_RISK_ATR * indicators.atr,
        indicators.rsi,
        indicators.previous_rsi,
        indicators.previous_close,
        indicators.ema200,
        indicators.previous_ema200,
        indicators.ema200_slope_reference,
        indicators.atr,
        indicators.quote_volume,
        indicators.previous_quote_volume,
        indicators.average_quote_volume,
    )


def trade_indicators(candles: list[Candle]) -> TradeIndicators:
    if len(candles) < REQUIRED_CLOSED_CANDLES:
        raise ValueError(
            f"Trade signals require at least {REQUIRED_CLOSED_CANDLES} closed candles"
        )
    closes = [candle.close for candle in candles]
    previous_rsi, rsi = _rsi_values(closes, RSI_PERIOD)[-2:]
    ema200_values = _ema_values(closes, EMA_PERIOD)
    previous_ema200, ema200 = ema200_values[-2:]
    ema200_slope_reference = ema200_values[-(EMA_SLOPE_LOOKBACK + 1)]
    aligned_closes = closes[EMA_PERIOD - 1 :]
    ema200_breakout_candles_ago = next(
        (
            candles_ago
            for candles_ago in range(EMA_BREAKOUT_LOOKBACK)
            if aligned_closes[-(candles_ago + 2)]
            <= ema200_values[-(candles_ago + 2)]
            and aligned_closes[-(candles_ago + 1)]
            > ema200_values[-(candles_ago + 1)]
        ),
        None,
    )
    atr = _atr(candles, ATR_PERIOD)
    previous = candles[-2]
    current = candles[-1]
    return TradeIndicators(
        current.close_time,
        previous.close,
        current.close,
        rsi,
        previous_rsi,
        ema200,
        previous_ema200,
        ema200_slope_reference,
        atr,
        current.quote_volume,
        previous.quote_volume,
        sum(candle.quote_volume for candle in candles[-(VOLUME_AVERAGE_PERIOD + 1) : -1])
        / VOLUME_AVERAGE_PERIOD,
        ema200_breakout_candles_ago,
    )


def entry_reasons(indicators: TradeIndicators) -> tuple[str, ...]:
    reasons = []
    if (
        indicators.ema200_breakout_candles_ago is None
        or indicators.ema200_breakout_candles_ago >= EMA_BREAKOUT_LOOKBACK
        or indicators.close <= indicators.ema200
    ):
        reasons.append("ema200_not_crossed_up")
    if indicators.ema200 <= indicators.ema200_slope_reference:
        reasons.append("ema200_not_rising")
    if (
        indicators.quote_volume
        <= VOLUME_BREAKOUT_MULTIPLIER * indicators.average_quote_volume
    ):
        reasons.append("quote_volume_not_above_average")
    if indicators.rsi <= indicators.previous_rsi:
        reasons.append("rsi_not_rising")
    return tuple(reasons)


def stop_long_reasons(indicators: TradeIndicators) -> tuple[str, ...]:
    reasons = []
    if indicators.close <= indicators.ema200:
        reasons.append("close_not_above_ema200")
    return tuple(reasons)


def update_trailing_stop(
    entry_price: float,
    entry_atr: float,
    stop_loss: float,
    highest_close: float,
    close: float,
    *,
    current_atr: float | None = None,
) -> tuple[float, float]:
    if entry_atr <= 0:
        raise ValueError("Entry ATR must be positive")
    next_highest_close = max(highest_close, close)
    first_target, second_target = take_profit_targets(entry_price, entry_atr)
    if next_highest_close < first_target:
        return next_highest_close, stop_loss
    trailing_distance = TRAILING_DISTANCE_ATR * entry_atr
    if close > highest_close and close >= second_target:
        trailing_distance = TAIL_TRAILING_DISTANCE_ATR * entry_atr
        if current_atr is not None and current_atr > 0:
            trailing_distance = min(trailing_distance, TAIL_TRAILING_DISTANCE_ATR * current_atr)
    return next_highest_close, max(
        stop_loss,
        entry_price + TRAILING_PROFIT_FLOOR_ATR * entry_atr,
        next_highest_close - trailing_distance,
    )


def take_profit_targets(entry_price: float, entry_atr: float) -> tuple[float, float]:
    return (
        entry_price + TRAILING_ACTIVATION_ATR * entry_atr,
        entry_price + SECOND_TAKE_PROFIT_ATR * entry_atr,
    )


def cooldown_candles_for_volatility_ratio(volatility_ratio: float) -> int:
    if volatility_ratio < 0:
        raise ValueError("Volatility ratio must be non-negative")
    if volatility_ratio <= 0.8:
        return 3
    if volatility_ratio <= 1.2:
        return 4
    return 6


def dynamic_cooldown_candles(candles: list[Candle]) -> int:
    atr_values = _atr_values(candles, ATR_PERIOD)
    normalized_atr_values = [
        atr / candle.close
        for atr, candle in zip(atr_values, candles[ATR_PERIOD:])
    ]
    if len(normalized_atr_values) < COOLDOWN_BASELINE_CANDLES + 1:
        raise ValueError("Dynamic cooldown requires 96 prior normalized ATR values")
    baseline = median(
        normalized_atr_values[-(COOLDOWN_BASELINE_CANDLES + 1) : -1]
    )
    current = normalized_atr_values[-1]
    if baseline == 0:
        return cooldown_candles_for_volatility_ratio(0 if current == 0 else math.inf)
    return cooldown_candles_for_volatility_ratio(current / baseline)


def exit_reasons(
    candles: list[Candle],
    indicators: TradeIndicators,
    stop_loss: float | None,
    entry_price: float | None = None,
) -> tuple[str, ...]:
    reasons = []
    if stop_loss is not None and indicators.close <= stop_loss:
        reasons.append(
            "trailing_take_profit"
            if entry_price is not None and stop_loss > entry_price
            else "atr_stop_loss"
        )
    if indicators.close <= indicators.ema200 - EXIT_EMA_ATR_BUFFER * indicators.atr:
        reasons.append("close_below_ema200_exit_buffer")
    if (
        candles[-2].close <= indicators.previous_ema200
        and indicators.close <= indicators.ema200
    ):
        reasons.append("two_closes_below_ema200")
    return tuple(reasons)


def current_rsi(candles: list[Candle]) -> float:
    return _rsi_values([candle.close for candle in candles], RSI_PERIOD)[-1]


def current_ema200(candles: list[Candle]) -> float:
    return _ema([candle.close for candle in candles], EMA_PERIOD)


def _ema(values: list[float], period: int) -> float:
    return _ema_values(values, period)[-1]


def _ema_values(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        raise ValueError(f"EMA{period} requires at least {period} values")
    average = sum(values[:period]) / period
    multiplier = 2 / (period + 1)
    result = [average]
    for value in values[period:]:
        average = (value - average) * multiplier + average
        result.append(average)
    return result


def _rsi_values(closes: list[float], period: int) -> list[float]:
    changes = [current - previous for previous, current in zip(closes, closes[1:])]
    if len(changes) < period + 1:
        raise ValueError("Trade signals require RSI history")
    average_gain = sum(max(change, 0) for change in changes[:period]) / period
    average_loss = sum(max(-change, 0) for change in changes[:period]) / period
    values = [_rsi(average_gain, average_loss)]
    for change in changes[period:]:
        average_gain = (average_gain * (period - 1) + max(change, 0)) / period
        average_loss = (average_loss * (period - 1) + max(-change, 0)) / period
        values.append(_rsi(average_gain, average_loss))
    return values


def _rsi(average_gain: float, average_loss: float) -> float:
    if average_loss == 0:
        return 100 if average_gain else 50
    return 100 - 100 / (1 + average_gain / average_loss)


def _atr(candles: list[Candle], period: int) -> float:
    return _atr_values(candles, period)[-1]


def _atr_values(candles: list[Candle], period: int) -> list[float]:
    ranges = [
        max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        )
        for previous, current in zip(candles, candles[1:])
    ]
    if len(ranges) < period:
        raise ValueError("Trade signals require ATR history")
    average = sum(ranges[:period]) / period
    values = [average]
    for value in ranges[period:]:
        average = (average * (period - 1) + value) / period
        values.append(average)
    return values
