import ast
import math
import time
import unittest
from pathlib import Path


source = Path(__file__).with_name("robo.py").read_text(encoding="utf-8")
tree = ast.parse(source)
names = {"media", "ema", "rsi", "macd", "confirmar_indicadores_m1",
         "agregar_candles_30s"}
module = ast.Module(body=[n for n in tree.body
                          if isinstance(n, ast.FunctionDef) and n.name in names],
                    type_ignores=[])
scope = {"math": math, "time": time}
exec(compile(module, "trial_helpers", "exec"), scope)


def candles(direction=1, count=60):
    return [{"from": i * 60, "close": 200 + direction * i}
            for i in range(count)]


class ConfirmationTests(unittest.TestCase):
    def test_uptrend_confirms_call_only(self):
        confirm = scope["confirmar_indicadores_m1"]
        self.assertIn("TENDENCIA_EMA", confirm("call", candles(), 3600))
        self.assertEqual(confirm("put", candles(), 3600), ())

    def test_downtrend_confirms_put_only(self):
        confirm = scope["confirmar_indicadores_m1"]
        self.assertIn("MACD_MOMENTO", confirm("put", candles(-1), 3600))
        self.assertEqual(confirm("call", candles(-1), 3600), ())

    def test_open_and_future_candles_ignored(self):
        confirm = scope["confirmar_indicadores_m1"]
        history = candles(count=60)
        self.assertEqual(confirm("call", history, 3570), ())
        self.assertEqual(confirm("call", history + [{"from": 3600, "close": -999}], 3600),
                         confirm("call", history, 3600))

    def test_missing_or_nonfinite_history_rejected(self):
        confirm = scope["confirmar_indicadores_m1"]
        history = candles(count=61)
        del history[30]
        self.assertEqual(confirm("call", history, 3660), ())
        history = candles()
        history[-1]["close"] = float("nan")
        self.assertEqual(confirm("call", history, 3600), ())

    def test_flat_prices_rejected(self):
        history = [{"from": i * 60, "close": 100} for i in range(60)]
        self.assertEqual(scope["confirmar_indicadores_m1"]("call", history, 3600), ())

    def test_aggregation_requires_six_complete_bars(self):
        bars = [{"from": i, "open": i + 1, "close": i + 2, "max": i + 3, "min": i}
                for i in range(0, 60, 5)]
        self.assertEqual(len(scope["agregar_candles_30s"](bars)), 2)
        del bars[2]
        self.assertEqual([x["from"] for x in scope["agregar_candles_30s"](bars)], [30])


if __name__ == "__main__":
    unittest.main()

