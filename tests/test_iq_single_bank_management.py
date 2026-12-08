import copy
import unittest

import robo


class IQPracticeSharedRecoveryManagementTests(unittest.TestCase):
    def setUp(self):
        self.saved_states = copy.deepcopy(robo.estado_frentes)
        self.saved_entry = robo.entrada_base_atual_brl
        self.saved_total = robo.entrada_compartilhada_total_brl
        self.saved_debt = robo.divida_recuperacao_compartilhada_centavos
        self.saved_mode = robo.modo_recuperacao_compartilhada
        self.saved_recoveries = set(robo.recuperacoes_em_curso)

        robo.entrada_base_atual_brl = 10.00
        robo.entrada_compartilhada_total_brl = 10.00
        robo.divida_recuperacao_compartilhada_centavos = 0
        robo.modo_recuperacao_compartilhada = False
        robo.recuperacoes_em_curso.clear()
        for dados in robo.estado_frentes.values():
            dados.update({
                "ocupada": False,
                "envio_indeterminado": False,
                "gale_progression_level": 2,
                "gale_atual": 2,
                "gales_reativos": 2,
                "entrada_atual": 10.00,
                "resultado_liquido": 0.0,
                "recuperacao_pendente": 0.0,
            })

    def tearDown(self):
        for banca, saved in self.saved_states.items():
            robo.estado_frentes[banca].clear()
            robo.estado_frentes[banca].update(saved)
        robo.entrada_base_atual_brl = self.saved_entry
        robo.entrada_compartilhada_total_brl = self.saved_total
        robo.divida_recuperacao_compartilhada_centavos = self.saved_debt
        robo.modo_recuperacao_compartilhada = self.saved_mode
        robo.recuperacoes_em_curso.clear()
        robo.recuperacoes_em_curso.update(self.saved_recoveries)

    def test_starts_with_main_bank_at_ten_and_two_x2_gales(self):
        self.assertEqual(robo.BANCAS, ["BANCA 1", "BANCA 2", "BANCA 3", "BANCA 4"])
        self.assertEqual(robo.QTD_BANCAS, 4)
        self.assertEqual(robo.GALES_INICIAIS, 2)
        self.assertEqual(robo.MAX_GALES, 2)
        self.assertEqual(robo.MULTIPLICADOR_GALE, 2.0)
        self.assertEqual(robo.obter_entrada_base_brl(), 10.00)
        self.assertEqual(robo.bancas_ativas_locked(), [robo.BANCA_PRINCIPAL])

    def test_debt_below_nine_keeps_recovery_banks_inactive(self):
        robo.divida_recuperacao_compartilhada_centavos = 899

        self.assertEqual(robo.bancas_ativas_locked(), [robo.BANCA_PRINCIPAL])
        self.assertFalse(robo.modo_recuperacao_compartilhada)

    def test_nine_recovery_debt_activates_three_equal_three_real_stakes(self):
        robo.divida_recuperacao_compartilhada_centavos = 900

        self.assertEqual(robo.bancas_ativas_locked(), robo.BANCAS_RECUPERACAO)
        parcelas = robo.recuperacao_compartilhada_por_banca_locked()
        self.assertEqual([parcelas[b] for b in robo.BANCAS_RECUPERACAO], [3.00, 3.00, 3.00])
        self.assertTrue(robo.modo_recuperacao_compartilhada)

    def test_recovery_stake_has_two_real_minimum(self):
        robo.divida_recuperacao_compartilhada_centavos = 900
        robo.bancas_ativas_locked()

        self.assertEqual(
            robo.obter_entrada_base(banca=robo.BANCAS_RECUPERACAO[0]),
            3.00,
        )
        robo.divida_recuperacao_compartilhada_centavos = 0
        self.assertEqual(robo.obter_parcela_divida_compartilhada_brl(
            robo.BANCAS_RECUPERACAO[0]
        ), 0.0)

    def test_completed_sequence_keeps_two_gales_and_fixed_main_stake(self):
        next_gales = robo.atualizar_progressao_gale(robo.BANCA_PRINCIPAL, 0, "loss")

        self.assertEqual(next_gales, 2)
        self.assertEqual(
            robo.estado_frentes[robo.BANCA_PRINCIPAL]["gale_progression_level"],
            2,
        )
        self.assertEqual(robo.obter_entrada_base_brl(), 10.00)


if __name__ == "__main__":
    unittest.main()
