import copy
import unittest

import robo


class IQPracticeTenBankManagementTests(unittest.TestCase):
    """Regression tests for the ten-bank PRACTICE strategy on main."""

    def setUp(self):
        self.saved_states = copy.deepcopy(robo.estado_frentes)
        self.saved_pre_stop = robo.pre_stop_loss_pendente
        self.saved_session_result = robo.lucro_liquido_pareado_centavos
        self.saved_recovery_mode = robo.modo_recuperacao_compartilhada
        self.saved_recoveries = set(robo.recuperacoes_em_curso)

        with robo.estado_lock:
            robo.pre_stop_loss_pendente = None
            robo.lucro_liquido_pareado_centavos = 0
            robo.modo_recuperacao_compartilhada = False
            for banca in robo.BANCAS:
                dados = robo.estado_frentes[banca]
                dados.update({
                    "ocupada": False,
                    "envio_indeterminado": False,
                    "gale_progression_level": 0,
                    "gale_atual": 0,
                    "gales_reativos": 0,
                    "entrada_proxima_brl": robo.ENTRADA_BASE_BRL,
                    "recuperacao_pendente": 0.0,
                    "em_recuperacao": False,
                })

    def tearDown(self):
        with robo.estado_lock:
            for banca, saved in self.saved_states.items():
                robo.estado_frentes[banca].clear()
                robo.estado_frentes[banca].update(saved)
            robo.pre_stop_loss_pendente = self.saved_pre_stop
            robo.lucro_liquido_pareado_centavos = self.saved_session_result
            robo.modo_recuperacao_compartilhada = self.saved_recovery_mode
            robo.recuperacoes_em_curso.clear()
            robo.recuperacoes_em_curso.update(self.saved_recoveries)

    def test_ten_bank_practice_configuration(self):
        expected = [f"BANCA {index}" for index in range(1, 11)]
        self.assertEqual(robo.BANCAS, expected)
        self.assertEqual(robo.BANCAS_SINAL, expected)
        self.assertEqual(robo.QTD_BANCAS, 10)
        self.assertEqual(robo.QTD_BANCAS_SINAL, 10)
        self.assertEqual(robo.CONTA, "PRACTICE")
        self.assertEqual(robo.ENTRADA_BASE_BRL, 2.00)
        self.assertEqual(robo.GALES_INICIAIS, 0)
        self.assertEqual(robo.MAX_GALES, 10)
        self.assertEqual(robo.RECUPERACAO_PERCENTUAL, 1.0)
        for banca in expected:
            self.assertEqual(robo.multiplicador_por_banca(banca), 2.0)

    def test_each_available_bank_can_be_selected_independently(self):
        with robo.estado_lock:
            self.assertEqual(robo.bancas_ativas_locked(), robo.BANCAS)

    def test_fixed_two_real_base_entry_and_full_loss_recovery(self):
        self.assertEqual(robo.calcular_entrada_principal_brl(150.00), 2.00)
        self.assertEqual(robo.calcular_entrada_principal_brl(550.00), 2.00)
        self.assertEqual(robo.calcular_entrada_recuperacao(10.00, 0.80), 12.00)
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)

    def test_loss_adds_one_gale_and_win_removes_one(self):
        banca = robo.BANCA_PRINCIPAL
        self.assertEqual(robo.atualizar_progressao_gale(banca, 0, "loss", 0), 1)
        self.assertEqual(robo.atualizar_progressao_gale(banca, 1, "win", 0), 0)
        self.assertEqual(robo.atualizar_progressao_gale(banca, 0, "win", 0), 0)

    def test_gale_progression_is_capped_at_ten(self):
        banca = robo.BANCA_PRINCIPAL
        with robo.estado_lock:
            robo.estado_frentes[banca]["gale_progression_level"] = robo.MAX_GALES
        self.assertEqual(
            robo.atualizar_progressao_gale(banca, robo.MAX_GALES, "loss", robo.MAX_GALES),
            robo.MAX_GALES,
        )

    def test_signal_direction_is_preserved_through_recovery_levels(self):
        banca = robo.BANCA_PRINCIPAL
        self.assertEqual(robo.direcao_inicial_banca(banca, "put"), "put")
        self.assertEqual(robo.direcao_banca_no_nivel(banca, "put", 10), "put")


if __name__ == "__main__":
    unittest.main()
