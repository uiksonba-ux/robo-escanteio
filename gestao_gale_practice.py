"""Gestão de uma banca PRACTICE com recuperação pelo prejuízo líquido."""
from decimal import Decimal, ROUND_HALF_UP

BASE = Decimal("2.00")
STOP_LOSS = Decimal("400.00")


def dinheiro(valor):
    valor = Decimal(str(valor))
    if not valor.is_finite():
        raise ValueError("valor_invalido")
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def entrada(pendente):
    pendente = dinheiro(pendente)
    if pendente < 0:
        raise ValueError("pendente_invalido")
    return BASE + pendente


def atualizar(nivel, pendente, resultado, lucro):
    pendente, lucro = dinheiro(pendente), dinheiro(lucro)
    if nivel < 0 or pendente < 0:
        raise ValueError("estado_invalido")
    if resultado == "loss" and lucro < 0:
        return nivel + 1, pendente - lucro
    if resultado == "win" and lucro > 0:
        return max(0, nivel - 1), max(Decimal("0.00"), pendente - lucro)
    if resultado == "draw" and lucro == 0:
        return nivel, pendente
    raise ValueError("resultado_inconsistente")


def disponivel(saldo, partida):
    saldo, partida = dinheiro(saldo), dinheiro(partida)
    if partida <= STOP_LOSS or saldo < 0:
        raise ValueError("saldo_invalido")
    return max(Decimal("0.00"), min(saldo, saldo - (partida - STOP_LOSS)))
