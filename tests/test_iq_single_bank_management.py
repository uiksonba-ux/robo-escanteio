import copy
import unittest
from unittest.mock import patch

import robo


class IQPracticeSingleBankManagementTests(unittest.TestCase):
    def setUp(self):
        self.banca = "BANCA 1"
        self.saved_state = copy.deepcopy(robo.estado_frentes[self.banca])
        self.saved_entry = robo.entrada_base_atual_brl
        self.saved_total = robo.entrada_compartilhada_total_brl
        self.saved_debt = robo.divida_recuperacao_compartilhada_centavos
        self.saved_operations = copy.deepcopy(robo.operacoes_ativas)
        self.saved_pending = copy.deepcopy(robo.ordens_pendentes)
        self.saved_reservations = copy.deepcopy(robo.reservas_pendentes)

        robo.entrada_base_atual_brl = 2.00
        robo.entrada_compartilhada_total_brl = 2.00
        robo.divida_recuperacao_compartilhada_centavos = 0
        robo.operacoes_ativas.clear()
        robo.ordens_pendentes.clear()
        robo.reservas_pendentes.clear()
        robo.envios_indeterminados.clear()
        robo.estado_frentes[self.banca].update({
            "ocupada": False,
            "envio_indeterminado": False,
            "gale_progression_level": 2,
            "gale_atual": 2,
            "gales_reativos": 2,
            "entrada_atual": 2.00,
            "resultado_liquido": 0.0,
        })

    def tearDown(self):
        robo.estado_frentes[self.banca].clear()
        robo.estado_frentes[self.banca].update(self.saved_state)
        robo.entrada_base_atual_brl = self.saved_entry
        robo.entrada_compartilhada_total_brl = self.saved_total
        robo.divida_recuperacao_compartilhada_centavos = self.saved_debt
        robo.operacoes_ativas.clear()
        robo.operacoes_ativas.update(self.saved_operations)
        robo.ordens_pendentes.clear()
        robo.ordens_pendentes.update(self.saved_pending)
        robo.reservas_pendentes.clear()
        robo.reservas_pendentes.update(self.saved_reservations)

    def test_starts_with_one_bank_two_gales_and_two_real_base(self):
        self.assertEqual(robo.BANCAS, [self.banca])
        self.assertEqual(robo.QTD_BANCAS, 1)
        self.assertEqual(robo.GALES_INICIAIS, 2)
        self.assertIsNone(robo.MAX_GALES)
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)
        self.assertFalse(robo.snapshot_gestao_global()["recuperacao_compartilhada"])

    def test_net_win_reduces_entry_and_gales(self):
        robo.entrada_base_atual_brl = 4.00
        robo.entrada_compartilhada_total_brl = 4.00
        robo.estado_frentes[self.banca]["gale_progression_level"] = 4

        next_gales = robo.atualizar_progressao_gale(self.banca, 0, "win")

        self.assertEqual(next_gales, 3)
        self.assertEqual(robo.entrada_base_atual_brl, 3.00)
        self.assertEqual(robo.obter_entrada_base_brl(), 3.00)

    def test_net_loss_adds_two_reais_and_two_gales_without_a_cap(self):
        robo.entrada_base_atual_brl = 3.00
        robo.entrada_compartilhada_total_brl = 3.00
        robo.estado_frentes[self.banca]["gale_progression_level"] = 3

        next_gales = robo.atualizar_progressao_gale(self.banca, 0, "loss")

        self.assertEqual(next_gales, 5)
        self.assertEqual(robo.entrada_base_atual_brl, 5.00)
        self.assertTrue(robo.snapshot_gestao_global()["gales_sem_limite"])

    def test_win_respects_two_real_and_zero_gale_floors(self):
        robo.estado_frentes[self.banca]["gale_progression_level"] = 0
        robo.atualizar_progressao_gale(self.banca, 0, "win")

        self.assertEqual(robo.estado_frentes[self.banca]["gale_progression_level"], 0)
        self.assertEqual(robo.entrada_base_atual_brl, 2.00)

    def test_gale_above_two_is_not_rejected_by_a_fixed_limit(self):
        context = {
            "ultimo_nivel_local": 2,
            "entrada": 2.00,
            "entrada_brl": 2.00,
            "prejuizo_alocado": 0.0,
            "resultado_centavos": -1400,
        }
        robo.operacoes_ativas[self.banca] = context
        robo.estado_frentes[self.banca]["gale_progression_level"] = 4

        with patch.object(robo, "garantir_practice", return_value=True), \
             patch.object(robo, "obter_saldo_atual", return_value=1000.00), \
             patch.object(robo, "converter_brl_para_conta", side_effect=lambda valor, cliente=None: float(valor)), \
             patch.object(robo, "pre_stop_loss_atingido", return_value=False), \
             patch.object(robo, "executar_ordem", return_value=(False, "rejected")) as send:
            result = robo.enviar_ordem_gerida(
                self.banca, "EURUSD", "call", 1, nivel=3
            )

        self.assertFalse(result[0])
        self.assertEqual(result[1], "rejected")
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
