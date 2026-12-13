"""Signal-only CFD strategy for isolated demo/simulation use.

This module does not connect to IQ Option and cannot place, modify, or close orders.
Pass chronological, fully closed OHLC candles. The caller is responsible for filtering
incomplete candles and validating that the account is PRACTICE before any broker work.
"""
from dataclasses import asdict, dataclass
from math import isfinite
from typing import Any, Mapping, Optional, Sequence


@dataclass(frozen=True)
class CFDSignal:
    side: str
    entry: float
    stop_loss: float
    take_profit: float
    risk_distance: float
    reward_risk: float
    strategy: str = "ema_trend_pullback"
    timeframe: str = "M5"


def _value(candle: Mapping[str, Any], key: str) -> float:
    value = float(candle[key])
    if not isfinite(value):
        raise ValueError("Candles must contain finite OHLC values")
    return value


def _ohlc(candles: Sequence[Mapping[str, Any]]):
    rows = []
    for candle in candles:
        row = tuple(_value(candle, key) for key in ("open", "high", "low", "close"))
        if row[1] < row[2] or not (row[2] <= row[0] <= row[1]) or not (row[2] <= row[3] <= row[1]):
            raise ValueError("Invalid OHLC candle")
        rows.append(row)
    return rows


def _ema(values, period):
    alpha = 2.0 / (period + 1.0)
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1.0 - alpha) * result[-1])
    return result


def _sma(values, period):
    return sum(values[-period:]) / period


def _rsi(values, period=14):
    if len(values) <= period:
        return None
    gains, losses = [], []
    for before, after in zip(values[-period - 1:-1], values[-period:]):
        change = after - before
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def _rsi_series(values, period=14):
    result = [None] * len(values)
    for index in range(period, len(values)):
        result[index] = _rsi(values[:index + 1], period)
    return result


def _atr(rows, period=14):
    true_ranges = []
    previous_close = None
    for _, high, low, close in rows:
        true_ranges.append(
            high - low if previous_close is None
            else max(high - low, abs(high - previous_close), abs(low - previous_close))
        )
        previous_close = close
    if len(true_ranges) < period:
        return None
    return _sma(true_ranges, period)


def analyze_candles(
    candles: Sequence[Mapping[str, Any]],
    *,
    timeframe: str = "M5",
    reward_risk: float = 2.0,
    min_stop_atr: float = 0.6,
    max_stop_atr: float = 2.5,
) -> Optional[CFDSignal]:
    """Return one confirmed trend-pullback signal, or None.

    Rules:
    - Long: EMA20 > EMA50 > EMA200, EMA50 rising, close crosses back above EMA20,
      breaks the prior candle high, and RSI(14) crosses above 50.
    - Short: inverse conditions.
    - Stop: recent 5-candle swing plus 0.2 ATR buffer, bounded to 0.6–2.5 ATR.
    - Target: fixed 2R from entry. No martingale, gale, or order sizing is applied.
    """
    if reward_risk <= 0 or min_stop_atr <= 0 or max_stop_atr < min_stop_atr:
        raise ValueError("Invalid risk parameters")
    rows = _ohlc(candles)
    if len(rows) < 205:
        return None

    closes = [row[3] for row in rows]
    ema20, ema50, ema200 = _ema(closes, 20), _ema(closes, 50), _ema(closes, 200)
    rsi_values = _rsi_series(closes, 14)
    atr = _atr(rows, 14)
    if atr is None or atr <= 0 or rsi_values[-1] is None or rsi_values[-2] is None:
        return None

    previous, current = rows[-2], rows[-1]
    prev_close, close = previous[3], current[3]
    swing_rows = rows[-5:]
    buffer = 0.2 * atr
    distance_floor = min_stop_atr * atr
    distance_ceiling = max_stop_atr * atr
    rsi_up = rsi_values[-2] <= 50.0 < rsi_values[-1]
    rsi_down = rsi_values[-2] >= 50.0 > rsi_values[-1]

    long_trend = ema20[-1] > ema50[-1] > ema200[-1] and ema50[-1] > ema50[-2]
    long_pullback = prev_close <= ema20[-2] and close > ema20[-1] and close > previous[1]
    if long_trend and long_pullback and rsi_up:
        stop = min(row[2] for row in swing_rows) - buffer
        distance = close - stop
        if distance_floor <= distance <= distance_ceiling:
            return CFDSignal(
                side="BUY",
                entry=close,
                stop_loss=stop,
                take_profit=close + reward_risk * distance,
                risk_distance=distance,
                reward_risk=reward_risk,
                timeframe=str(timeframe),
            )

    short_trend = ema20[-1] < ema50[-1] < ema200[-1] and ema50[-1] < ema50[-2]
    short_pullback = prev_close >= ema20[-2] and close < ema20[-1] and close < previous[2]
    if short_trend and short_pullback and rsi_down:
        stop = max(row[1] for row in swing_rows) + buffer
        distance = stop - close
        if distance_floor <= distance <= distance_ceiling:
            return CFDSignal(
                side="SELL",
                entry=close,
                stop_loss=stop,
                take_profit=close - reward_risk * distance,
                risk_distance=distance,
                reward_risk=reward_risk,
                timeframe=str(timeframe),
            )
    return None


def signal_as_dict(signal: Optional[CFDSignal]):
    """Serialize a signal for a dashboard or simulation log."""
    return asdict(signal) if signal is not None else None

@dataclass
class BankSessionLimits:
    """Session-level stop win/loss measured against starting account equity.

    Feed update_equity() the account equity in BRL, including unrealized P/L.
    Once either limit is reached, the guard stays stopped until explicitly reset.
    The caller must close open positions and block new entries when stopped_by
    becomes STOP_WIN or STOP_LOSS. There is deliberately no elapsed-time exit.
    """
    starting_equity_brl: float
    stop_loss_brl: float = 200.0
    stop_win_brl: float = 50.0
    current_pnl_brl: float = 0.0
    stopped_by: Optional[str] = None

    def __post_init__(self):
        values = (self.starting_equity_brl, self.stop_loss_brl, self.stop_win_brl)
        if any(not isfinite(float(value)) for value in values):
            raise ValueError("Session limits must be finite")
        if self.starting_equity_brl <= 0 or self.stop_loss_brl <= 0 or self.stop_win_brl <= 0:
            raise ValueError("Starting equity and stop limits must be positive")

    @property
    def can_open_position(self) -> bool:
        return self.stopped_by is None

    def update_equity(self, equity_brl: float) -> str:
        """Update from current equity; return CONTINUE, STOP_WIN, or STOP_LOSS."""
        equity = float(equity_brl)
        if not isfinite(equity):
            raise ValueError("Equity must be finite")
        self.current_pnl_brl = equity - self.starting_equity_brl
        if self.stopped_by is None:
            if self.current_pnl_brl >= self.stop_win_brl:
                self.stopped_by = "STOP_WIN"
            elif self.current_pnl_brl <= -self.stop_loss_brl:
                self.stopped_by = "STOP_LOSS"
        return self.stopped_by or "CONTINUE"

    def reset(self, starting_equity_brl: float):
        """Start a fresh session explicitly; limits do not reset on their own."""
        starting_equity = float(starting_equity_brl)
        if not isfinite(starting_equity) or starting_equity <= 0:
            raise ValueError("Starting equity must be positive and finite")
        self.starting_equity_brl = starting_equity
        self.current_pnl_brl = 0.0
        self.stopped_by = None
\n