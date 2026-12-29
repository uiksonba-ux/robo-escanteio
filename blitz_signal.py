"""Pure, fail-closed helpers for the IQ Option Blitz 5s/30s strategy.

This module deliberately does not place orders. The currently installed
iqoptionapi package has no verified Blitz order/result interface.
"""
from dataclasses import dataclass
from typing import Iterable, Optional


@dataclass(frozen=True)
class CandleSignal:
    direction: str
    third_candle_from: int
    first_candle_from: int
    second_candle_from: int


def candle_direction(candle: dict) -> Optional[str]:
    try:
        opened = float(candle["open"])
        closed = float(candle["close"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if closed > opened:
        return "call"
    if closed < opened:
        return "put"
    return None


def signal_on_third_candle(candles: Iterable[dict], now: float) -> Optional[CandleSignal]:
    """Signal while the third 5s candle is forming, after two closed candles."""
    rows = sorted(
        (c for c in candles if isinstance(c, dict)),
        key=lambda c: int(c.get("from", 0)),
    )
    if len(rows) < 3:
        return None
    first, second, third = rows[-3:]
    try:
        first_at = int(first["from"])
        second_at = int(second["from"])
        third_at = int(third["from"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if second_at != first_at + 5 or third_at != second_at + 5:
        return None
    if not (third_at <= float(now) < third_at + 5):
        return None
    if float(now) < second_at + 5:
        return None
    first_direction = candle_direction(first)
    second_direction = candle_direction(second)
    if first_direction is None or first_direction != second_direction:
        return None
    return CandleSignal(
        direction=first_direction,
        third_candle_from=third_at,
        first_candle_from=first_at,
        second_candle_from=second_at,
    )
