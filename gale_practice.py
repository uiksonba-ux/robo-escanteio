"""Recuperação de perdas em PRACTICE, sem limite fixo de níveis."""
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

BASE = Decimal("2.00")
CENTAVO = Decimal("0.01")


def dinheiro(valor):
    return Decimal(str(valor)).quantize(CENTAVO, rounding=ROUND_HALF_UP)


def entrada(pendente, payout):
    taxa = Decimal(str(payout))
    if not taxa.is_finite() or not 0 < taxa <= 1:
        raise ValueError("payout_invalido")
    recuperacao = (dinheiro(pendente) / taxa).quantize(CENTAVO, rounding=ROUND_CEILING)
    return max(BASE, recuperacao)


def atualizar(nivel, pendente, resultado, lucro):
    lucro = dinheiro(lucro)
    pendente = dinheiro(pendente)
    if resultado == "loss" and lucro < 0:
        return nivel + 1, pendente - lucro
    if resultado == "win" and lucro > 0:
        return max(0, nivel - 1), max(Decimal("0.00"), pendente - lucro)
    if resultado == "draw" and lucro == 0:
        return nivel, pendente
    raise ValueError("resultado_inconsistente")
