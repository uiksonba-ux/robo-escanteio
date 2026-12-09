import copy
import unittest

import robo


class IQPracticeConditionalRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.saved_states = copy.deepcopy(robo.estado_frentes)
        self.saved_session_result = robo.lucro_liquido_pareado_centavos
        self.saved_stop_win = robo.stop_win_pareado_pendente
        robo.lucro_liquido_pareado_centavos = 0
        robo.stop_win_pareado_pendente = False
        robo.estado_frentes[robo.BANCA_PRINCIPAL].update({
            "gale_progression_level": 0,
            "gale_atual": 0,
            "gales_reativos": 0,
        })

    def tearDown(self):
        for bank, saved in self.saved_states.items():
            robo.estado_frentes[bank].clear()
            robo.estado_frentes[bank].update(saved)
        robo.lucro_liquido_pareado_centavos = self.saved_session_result
        robo.stop_win_pareado_pendente = self.saved_stop_win

    def test_main_and_recovery_bank_configuration(self):
        self.assertEqual(robo.BANCAS, ["BANCA 1", "BANCA RECUPERACAO"])
        self.assertEqual(robo.QTD_BANCAS, 2)
        self.assertEqual(robo.ENTRADA_BASE_BRL, 2.00)
        self.assertEqual(robo.GALES_INICIAIS, 2)
        self.assertEqual(robo.MAX_GALES, 2)
        self.assertEqual(robo.multiplicador_por_banca(robo.BANCA_PRINCIPAL), 3.0)
        self.assertEqual(robo.multiplicador_por_banca(robo.BANCA_RECUPERACAO), 2.0)

    def test_recovery_bank_only_activates_with_negative_session_result(self):
        with robo.estado_lock:
            self.assertEqual(robo.bancas_ativas_locked(), [robo.BANCA_PRINCIPAL])
            robo.lucro_liquido_pareado_centavos = -900
            self.assertEqual(robo.bancas_ativas_locked(), robo.BANCAS)
            self.assertEqual(robo.entrada_por_banca_brl_locked(robo.BANCA_RECUPERACAO), 9.00)
            robo.lucro_liquido_pareado_centavos = -50
            self.assertEqual(robo.entrada_por_banca_brl_locked(robo.BANCA_RECUPERACAO), 2.00)

    def test_main_entry_uses_one_percent_or_two_reais_minimum(self):
        practice = type("Practice", (), {"currency": "BRL"})()
        self.assertEqual(robo.calcular_entrada_principal_brl(150.00, practice), 2.00)
        self.assertEqual(robo.calcular_entrada_principal_brl(550.00, practice), 5.50)

    def test_loss_keeps_two_gales_without_changing_main_entry(self):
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
