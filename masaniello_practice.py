"""Dimensionamento binomial 5/10 para uma sessão PRACTICE."""
from decimal import Decimal, ROUND_DOWN
from functools import lru_cache

PAYOUT = 0.83
ALVO = 5
LIMITE = 10


@lru_cache(None)
def prob(operacoes, wins):
    if wins >= ALVO:
        return 1.0
    if LIMITE - operacoes < ALVO - wins:
        return 0.0
    p = 1 / (1 + PAYOUT)
    return p * prob(operacoes + 1, wins + 1) + (1 - p) * prob(operacoes + 1, wins)


def fracao(operacoes, wins):
    if operacoes >= LIMITE or wins >= ALVO or prob(operacoes, wins) <= 0:
        return 0.0
    return (prob(operacoes + 1, wins + 1) - prob(operacoes + 1, wins)) / ((1 + PAYOUT) * prob(operacoes, wins))


def centavos(valor):
    return float(Decimal(str(max(0, valor))).quantize(Decimal('0.01'), rounding=ROUND_DOWN))


def entrada(capital, operacoes, wins, limite_disponivel):
    return centavos(min(capital * fracao(operacoes, wins), limite_disponivel, capital))


def parar(saldo, referencia):
    return saldo >= referencia + 5 or saldo <= referencia - 50
