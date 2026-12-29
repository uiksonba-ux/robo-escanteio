from blitz_signal import signal_on_third_candle


def bars(directions=("up", "up", "flat")):
    rows = []
    for index, direction in enumerate(directions):
        opened = 1.0
        closed = 1.1 if direction == "up" else 0.9 if direction == "down" else 1.0
        rows.append({"from": 100 + index * 5, "open": opened, "close": closed,
                     "max": max(opened, closed), "min": min(opened, closed)})
    return rows


def test_two_up_candles_signal_call_on_third():
    signal = signal_on_third_candle(bars(), 110.2)
    assert signal is not None
    assert signal.direction == "call"
    assert signal.third_candle_from == 110


def test_two_down_candles_signal_put_on_third():
    signal = signal_on_third_candle(bars(("down", "down", "flat")), 110.2)
    assert signal is not None
    assert signal.direction == "put"


def test_opposite_candles_do_not_signal():
    assert signal_on_third_candle(bars(("up", "down", "flat")), 110.2) is None


def test_no_signal_before_third_candle_opens():
    assert signal_on_third_candle(bars(), 109.9) is None


def test_non_contiguous_candles_do_not_signal():
    rows = bars()
    rows[1]["from"] += 1
    assert signal_on_third_candle(rows, 110.2) is None
