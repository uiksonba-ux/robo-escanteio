import copy
import unittest

import robo


class IQPracticeTenBankFixedGaleTests(unittest.TestCase):
    def setUp(self):
        self.saved_states = copy.deepcopy(robo.estado_frentes)
        self.saved_banks = list(robo.BANCAS)
        self.saved_recoveries = list(robo.BANCAS_RECUPERACAO)
        robo.estado_frentes[robo.BANCA_PRINCIPAL].update({
            "gale_progression_level": 0,
            "gale_atual": 0,
            "gales_reativos": 0,
        })

    def tearDown(self):
        for bank, saved in self.saved_states.items():
            robo.estado_frentes[bank].clear()
            robo.estado_frentes[bank].update(saved)

    def test_ten_banks_start_with_two_reais_and_two_gales(self):
        self.assertEqual(robo.BANCAS, [f"BANCA {i}" for i in range(1, 11)])
        self.assertEqual(robo.QTD_BANCAS, 10)
        self.assertEqual(robo.ENTRADA_BASE_BRL, 2.00)
        self.assertEqual(robo.GALES_INICIAIS, 2)
        self.assertEqual(robo.MAX_GALES, 2)
        self.assertEqual(robo.MULTIPLICADOR_GALE, 3.0)
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)

    def test_loss_keeps_two_gales_without_changing_base_entry(self):
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "loss"), 2)
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "loss"), 2)
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)

    def test_win_keeps_two_gales(self):
        robo.estado_frentes[robo.BANCA_PRINCIPAL]["gale_progression_level"] = 3
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "win"), 2)
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "win"), 2)

    def test_signal_direction_is_kept_for_all_gales(self):
        self.assertEqual(robo.direcao_inicial_banca(robo.BANCA_PRINCIPAL, "put"), "put")
        self.assertEqual(robo.direcao_banca_no_nivel(robo.BANCA_PRINCIPAL, "put", 5), "put")


if __name__ == "__main__":
    unittest.main()
