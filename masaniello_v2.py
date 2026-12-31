"""Dimensionamento binomial 5/10 para uma sessão PRACTICE."""
from decimal import Decimal, ROUND_DOWN
from functools import lru_cache

ALVO = 5
LIMITE = 10
MAX_GALE = 5


@lru_cache(None)
def prob(operacoes, wins, payout):
    if wins >= ALVO:
        return 1.0
    if LIMITE - operacoes < ALVO - wins:
        return 0.0
    p = 1 / (1 + payout)
    return p * prob(operacoes + 1, wins + 1, payout) + (1 - p) * prob(operacoes + 1, wins, payout)


def fracao(operacoes, wins, payout):
    if not 0 < payout <= 1 or operacoes >= LIMITE or wins >= ALVO:
        return 0.0
    prob_atual = prob(operacoes, wins, payout)
    if prob_atual <= 0:
        return 0.0
    return (prob(operacoes + 1, wins + 1, payout) -
            prob(operacoes + 1, wins, payout)) / ((1 + payout) * prob_atual)


def centavos(valor):
    return float(Decimal(str(max(0, valor))).quantize(Decimal('0.01'), rounding=ROUND_DOWN))


def entrada(capital, operacoes, wins, limite_disponivel, payout):
    return centavos(min(capital * fracao(operacoes, wins, payout), limite_disponivel, capital))


def parar(saldo, referencia):
    return saldo >= referencia + 5 or saldo <= referencia - 50


def proximo_gale(gale, resultado):
    if resultado == "win":
        return 0
    if resultado == "loss":
        return gale + 1
    return gale
