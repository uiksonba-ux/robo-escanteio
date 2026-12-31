import unittest
from decimal import Decimal as D
from gestao_gale_practice import entrada, atualizar, disponivel


class GestaoTest(unittest.TestCase):
    def test_perdas_e_recuperacao(self):
        nivel, pendente = 0, D("0")
        for esperado in ("2", "4", "8"):
            self.assertEqual(entrada(pendente), D(esperado))
            nivel, pendente = atualizar(nivel, pendente, "loss", -D(esperado))
        self.assertEqual((nivel, pendente, entrada(pendente)), (3, D("14"), D("16")))
        nivel, pendente = atualizar(nivel, pendente, "win", D("13.28"))
        self.assertEqual((nivel, pendente, entrada(pendente)), (2, D("0.72"), D("2.72")))

    def test_win_minimo_e_empate(self):
        self.assertEqual(atualizar(0, D("0"), "win", D("1.6")), (0, D("0")))
        self.assertEqual(atualizar(2, D("6"), "draw", D("0")), (2, D("6")))

    def test_stop(self):
        self.assertEqual(disponivel("540.71", "532.78"), D("407.93"))
        self.assertEqual(disponivel("132.78", "532.78"), D("0"))
        self.assertEqual(disponivel("130", "532.78"), D("0"))

    def test_invalidos(self):
        for valor in ("NaN", "Infinity", "-1"):
            with self.assertRaises(ValueError):
                entrada(valor)
        with self.assertRaises(ValueError):
            atualizar(1, D("2"), "win", D("-1"))


if __name__ == "__main__":
    unittest.main()
