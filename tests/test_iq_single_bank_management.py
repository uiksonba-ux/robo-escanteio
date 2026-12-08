import copy
import unittest

import robo


class IQPracticeSingleBankProgressionTests(unittest.TestCase):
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

    def test_single_bank_starts_with_two_real_stake_and_zero_gales(self):
        self.assertEqual(robo.BANCAS, ["BANCA 1"])
        self.assertEqual(robo.QTD_BANCAS, 1)
        self.assertEqual(robo.ENTRADA_BASE_BRL, 2.00)
        self.assertEqual(robo.GALES_INICIAIS, 0)
        self.assertIsNone(robo.MAX_GALES)
        self.assertEqual(robo.MULTIPLICADOR_GALE, 3.0)
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)

    def test_each_loss_adds_two_gales_without_changing_base_entry(self):
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "loss"), 2)
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "loss"), 4)
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)

    def test_each_win_reduces_one_gale_and_never_below_zero(self):
        robo.estado_frentes[robo.BANCA_PRINCIPAL]["gale_progression_level"] = 3
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "win"), 2)
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "win"), 1)
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "win"), 0)
        self.assertEqual(robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "win"), 0)

    def test_signal_direction_is_kept_for_all_gales(self):
        self.assertEqual(robo.direcao_inicial_banca(robo.BANCA_PRINCIPAL, "put"), "put")
        self.assertEqual(robo.direcao_banca_no_nivel(robo.BANCA_PRINCIPAL, "put", 5), "put")


if __name__ == "__main__":
    unittest.main()
