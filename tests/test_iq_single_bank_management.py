import copy
import unittest
from unittest.mock import patch

import robo


class IQPracticePairedRecoveryManagementTests(unittest.TestCase):
    def setUp(self):
        self.saved_states = copy.deepcopy(robo.estado_frentes)
        self.saved_debt = robo.divida_recuperacao_compartilhada_centavos
        self.saved_mode = robo.modo_recuperacao_compartilhada
        self.saved_profit = robo.lucro_liquido_pareado_centavos
        self.saved_stop = robo.stop_win_pareado_pendente
        self.saved_pairs = copy.deepcopy(robo.pares_compartilhados)
        self.saved_recoveries = set(robo.recuperacoes_em_curso)
        robo.divida_recuperacao_compartilhada_centavos = 0
        robo.modo_recuperacao_compartilhada = False
        robo.lucro_liquido_pareado_centavos = 0
        robo.stop_win_pareado_pendente = False
        robo.pares_compartilhados.clear()
        robo.recuperacoes_em_curso.clear()
        for data in robo.estado_frentes.values():
            data.update(ocupada=False, envio_indeterminado=False,
                        gale_progression_level=2, gale_atual=2,
                        gales_reativos=2, recuperacao_pendente=0.0)

    def tearDown(self):
        for banca, saved in self.saved_states.items():
            robo.estado_frentes[banca].clear()
            robo.estado_frentes[banca].update(saved)
        robo.divida_recuperacao_compartilhada_centavos = self.saved_debt
        robo.modo_recuperacao_compartilhada = self.saved_mode
        robo.lucro_liquido_pareado_centavos = self.saved_profit
        robo.stop_win_pareado_pendente = self.saved_stop
        robo.pares_compartilhados.clear()
        robo.pares_compartilhados.update(self.saved_pairs)
        robo.recuperacoes_em_curso.clear()
        robo.recuperacoes_em_curso.update(self.saved_recoveries)

    def test_two_banks_use_fixed_opposite_directions_and_two_x2_gales(self):
        self.assertEqual(robo.BANCAS, [robo.BANCA_CALL, robo.BANCA_PUT])
        self.assertEqual(robo.QTD_BANCAS, 2)
        self.assertEqual(robo.GALES_INICIAIS, 2)
        self.assertEqual(robo.MAX_GALES, 2)
        self.assertEqual(robo.MULTIPLICADOR_GALE, 2.0)
        self.assertEqual(robo.direcao_inicial_banca(robo.BANCA_CALL, "put"), "call")
        self.assertEqual(robo.direcao_inicial_banca(robo.BANCA_PUT, "call"), "put")
        self.assertEqual(robo.direcao_banca_no_nivel(robo.BANCA_CALL, "call", 2), "call")
        self.assertEqual(robo.direcao_banca_no_nivel(robo.BANCA_PUT, "put", 2), "put")

    def test_shared_debt_is_split_equally_and_added_to_each_base_entry(self):
        robo.divida_recuperacao_compartilhada_centavos = 1000
        shares = robo.recuperacao_compartilhada_por_banca_locked()
        self.assertEqual(shares, {robo.BANCA_CALL: 5.00, robo.BANCA_PUT: 5.00})
        self.assertEqual(robo.obter_entrada_base_brl(), 2.00)
        self.assertEqual(robo.obter_entrada_base(banca=robo.BANCA_CALL), 7.00)
        self.assertEqual(robo.obter_entrada_base(banca=robo.BANCA_PUT), 7.00)

    def test_both_banks_must_be_free_before_new_pair(self):
        self.assertEqual(robo.bancas_ativas_locked(), robo.BANCAS)
        robo.estado_frentes[robo.BANCA_PUT]["ocupada"] = True
        self.assertEqual(robo.bancas_ativas_locked(), [])

    def test_pair_debt_updates_only_after_both_sequences_finish(self):
        pair_id = "pair-test"
        robo.pares_compartilhados[pair_id] = {"resultados": {}}
        with patch.object(robo, "converter_conta_para_brl", side_effect=lambda v, cliente=None: v):
            robo.registrar_resultado_entrada_compartilhada(pair_id, robo.BANCA_CALL, -500)
            self.assertEqual(robo.divida_recuperacao_compartilhada_centavos, 0)
            robo.registrar_resultado_entrada_compartilhada(pair_id, robo.BANCA_PUT, -500)
        self.assertEqual(robo.divida_recuperacao_compartilhada_centavos, 1000)
        self.assertEqual(robo.lucro_liquido_pareado_centavos, -1000)
        self.assertNotIn(pair_id, robo.pares_compartilhados)


if __name__ == "__main__":
    unittest.main()
