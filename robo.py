import os
import time
import math
import logging
import threading
import hmac
import socket
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import requests
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request
from iq_option_client import IQOptionClient
from iq_blitz_client import IQBlitzAdapter, BlitzAdapterError  # legado isolado; worker Digital não utiliza


# ============================================================
# VERSÃO
# ============================================================

VERSAO = "BASKARAIDO-IQ-PRACTICE-DIGITAL-30S-CANDLES-M1-EXECUTOR"

app = Flask(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("baskaraido-iq")

# O worker PRACTICE precisa compartilhar o mesmo processo que atende o painel.
# O Gunicorn pode pré-carregar este módulo no processo master antes do fork;
# por isso a thread não deve ser iniciada durante a importação do módulo.
_worker_start_lock = threading.Lock()
_worker_thread = None


def iniciar_worker_em_processo_web():
    """Inicia o robô uma vez no processo Gunicorn que também serve a API."""
    global _worker_thread
    with _worker_start_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return _worker_thread

        thread = threading.Thread(
            target=worker,
            daemon=True,
            name="worker-iq-practice",
        )
        thread.start()
        _worker_thread = thread
        log.info("BACKGROUND_WORKER_STARTED | pid=%s | conta=PRACTICE", os.getpid())
        return thread


# ============================================================
# HELPERS DE CONFIGURAÇÃO DO RENDER
# ============================================================

def env_float(nome, padrao, minimo=None):
    try:
        valor = float(os.getenv(nome, str(padrao)))
    except (TypeError, ValueError):
        valor = float(padrao)
        log.warning("%s inválido; usando padrão %s", nome, padrao)

    if not math.isfinite(valor):
        valor = float(padrao)
        log.warning("%s não finito; usando padrão %s", nome, padrao)

    if minimo is not None and valor < minimo:
        log.warning("%s abaixo do mínimo; usando %s", nome, minimo)
        valor = minimo

    return valor


def env_int(nome, padrao, minimo=None, maximo=None):
    try:
        valor = int(os.getenv(nome, str(padrao)))
    except (TypeError, ValueError):
        valor = int(padrao)
        log.warning("%s inválido; usando padrão %s", nome, padrao)

    if minimo is not None and valor < minimo:
        log.warning("%s abaixo do mínimo; usando %s", nome, minimo)
        valor = minimo

    if maximo is not None and valor > maximo:
        log.warning("%s acima do máximo; usando %s", nome, maximo)
        valor = maximo

    return valor


def env_bool(nome, padrao=False):
    valor = os.getenv(
        nome,
        "true" if padrao else "false"
    ).strip().lower()

    return valor in ("1", "true", "yes", "on", "sim")


# ============================================================
# CONFIGURAÇÕES
# ============================================================

IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()
IQ_PASSWORD = os.getenv("IQ_PASSWORD", "").strip()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

PORT = env_int("PORT", 10000, 1)


# ============================================================
# SEGURANÇA
# ============================================================

# CONTA FIXA DE TREINO.
# NÃO transformar em variável de ambiente.
CONTA = "PRACTICE"

EXECUTAR_ORDENS = env_bool(
    "EXECUTAR_ORDENS",
    False
)

# Chave específica Digital. Mantida desligada até validação completa do executor.
IQ_DIGITAL_EXECUTAR_ORDENS = env_bool(
    "IQ_DIGITAL_EXECUTAR_ORDENS",
    False
)
# Compatibilidade: nenhuma ordem Blitz deve ser enviada nesta versão.
IQ_BLITZ_EXECUTAR_ORDENS = False


# ============================================================
# ESTRATÉGIA
# ============================================================

# Estratégia vigente mantida.
# Apenas parâmetros operacionais ficam configuráveis no Render.

SCORE_MIN = env_int(
    "SCORE_MIN",
    65,
    0,
    100
)

DIFERENCA_MINIMA = env_int(
    "DIFERENCA_MINIMA",
    15,
    0,
    100
)

INTERVALO_ANALISE = env_int(
    "INTERVALO_ANALISE",
    20,
    1
)

INTERVALO_ENTRE_ATIVOS = env_float(
    "INTERVALO_ENTRE_ATIVOS",
    0.7,
    0.1
)

TEMPO_BLOQUEIO = env_int(
    "TEMPO_BLOQUEIO",
    300,
    1
)


# ============================================================
# GESTÃO PELO RENDER
# ============================================================

ENTRADA_MINIMA = 2.00

MULTIPLICADOR_GALE = 2.0
PERCENTUAL_ENTRADA_PRINCIPAL = env_float("ENTRADA_PERCENTUAL", 0.0, 0.0)
MULTIPLICADORES_POR_GALES = {0: 1.0}
MULTIPLICADORES_POR_BANCA = {f"BANCA {i}": 2.0 for i in range(1, 11)}
RECUPERACAO_ATE_WIN = False
GALES_FIXOS = 0
GALES_INICIAIS = 0
GALES_MINIMOS = 0
GALES_POR_CICLO = 0
MAX_GALES = 10
PERDAS_PARA_AUMENTAR_GALE = 1
BOOTSTRAP_GALE_PROGRESS = env_int("BOOTSTRAP_GALE_PROGRESS", 0, 0, MAX_GALES)
BOOTSTRAP_PERDAS_DESDE_GALE = env_int("BOOTSTRAP_PERDAS_DESDE_GALE", 0, 0, PERDAS_PARA_AUMENTAR_GALE - 1)
STOP_WIN_PERCENTUAL = Decimal("0.00")
STOP_WIN_BANCA_BRL = 0.00
RECUPERACAO_PERCENTUAL = 1.0
PRE_STOP_LOSS_BRL = Decimal("0.00")
PRE_STOP_LOSS_PERCENTUAL = Decimal("0.00")
PORTFOLIO_EXPIRY_GRACE_SECONDS = 300
QTD_BANCAS = 1
QTD_BANCAS_SINAL = 1
ENTRADA_BASE_BRL = 2.00
EXPOSICAO_MAXIMA_SINAL_BRL = ENTRADA_BASE_BRL * sum(MULTIPLICADORES_POR_BANCA["BANCA 1"] ** nivel for nivel in range(MAX_GALES + 1))
ENTRADA_COMPARTILHADA_INICIAL_BRL = 2.00
ENTRADA_PERCENTUAL = 0.00
entrada_compartilhada_total_brl = ENTRADA_COMPARTILHADA_INICIAL_BRL
entrada_base_atual_brl = ENTRADA_BASE_BRL
entrada_compartilhada_inicializada = False
divida_recuperacao_compartilhada_centavos = 0
perdas_brutas_bancas_sinal_centavos = 0
resultado_liquido_recuperacao_centavos = 0
# A estratégia nova começa sem dívida nem sinais bloqueados por recuperação.
sinais_perdedores_pendentes = set()
modo_recuperacao_compartilhada = False
pre_stop_loss_pendente = None
lucro_liquido_pareado_centavos = 0
pares_compartilhados = {}
META_LUCRO_BRL = 0.00
META_LUCRO_OPERACAO_BRL = 0.00
LIMIAR_RECUPERACAO_COMPARTILHADA_CENTAVOS = 0
ENTRADA_MINIMA_RECUPERACAO_BRL = 2.00



# ============================================================
# HORÁRIO BRASIL
# ============================================================

FUSO_BRASIL = ZoneInfo("America/Sao_Paulo")


def agora_brasil():
    return datetime.now(FUSO_BRASIL)


# ============================================================
# ENTRADA BASE
# ============================================================

def converter_brl_para_conta(valor_brl, cliente=None):
    """Converte BRL para a moeda da conta IQ Option PRACTICE."""
    cliente = cliente or api or _cliente_conectando
    if cliente is None:
        return round(float(valor_brl), 2)
    moeda_conta = getattr(cliente, "currency", None)
    if not moeda_conta or moeda_conta == "BRL":
        return round(float(valor_brl), 2)
    taxa_usd_brl = getattr(cliente, "usd_to_brl", None)
    try:
        taxa_usd_brl = Decimal(str(taxa_usd_brl))
    except Exception:
        taxa_usd_brl = Decimal("0")
    if not taxa_usd_brl.is_finite() or taxa_usd_brl <= 0:
        raise ValueError("Cotação BRL/conta indisponível")
    return float(
        (Decimal(str(valor_brl)) / taxa_usd_brl).quantize(
            Decimal("0.01"), rounding=ROUND_UP
        )
    )

def converter_conta_para_brl(valor_conta, cliente=None):
    """Converte a moeda da conta IQ Option para reais."""
    cliente = cliente or api or _cliente_conectando
    moeda_conta = getattr(cliente, "currency", None) if cliente is not None else None
    if not moeda_conta or moeda_conta == "BRL":
        return round(float(valor_conta), 2)
    try:
        taxa = Decimal(str(getattr(cliente, "usd_to_brl", None)))
    except Exception:
        taxa = Decimal("0")
    if not taxa.is_finite() or taxa <= 0:
        raise ValueError("Cotação para BRL indisponível")
    return float((Decimal(str(valor_conta)) * taxa).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    ))




def calcular_entrada_principal_brl(saldo_conta=None, cliente=None):
    """A entrada inicial fixa desta estratégia é R$ 2 por banca."""
    del saldo_conta, cliente
    return float(ENTRADA_BASE_BRL)


def obter_entrada_base_sem_recuperacao_brl(saldo=None, cliente=None):
    return calcular_entrada_principal_brl(saldo, cliente)

def obter_parcela_divida_compartilhada_brl(banca=None):
    del banca
    return 0.0


def obter_entrada_base_brl(saldo=None, cliente=None, banca=None):
    del saldo, cliente
    if banca in estado_frentes:
        with estado_lock:
            return max(ENTRADA_MINIMA, float(
                estado_frentes[banca].get("entrada_proxima_brl", ENTRADA_BASE_BRL)
            ))
    return float(ENTRADA_BASE_BRL)


def obter_entrada_compartilhada_base_brl(saldo=None, cliente=None):
    return calcular_entrada_principal_brl(saldo, cliente)

def obter_entrada_base(saldo=None, banca=None):
    valor_brl = obter_entrada_base_brl(saldo, api or _cliente_conectando, banca)
    return converter_brl_para_conta(valor_brl, api or _cliente_conectando)



# TIMEFRAMES
# ============================================================

# M4 and M6-M9 are aggregated from complete M1 candles because IQ Option
# does not offer those candle granularities directly.
_TIMEFRAMES_NATIVOS = {1}
TIMEFRAMES = {
    timeframe: {
        "segundos": 5,
        "expiracao": 1,
        "granularidade_candles": 5,
        "quantidade_candles": 120,
        "agrupar_minutos": 1,
    }
    for timeframe in (30,)
}


# ============================================================
# BANCAS
# ============================================================

BANCAS_SINAL = ["BANCA 1"]
BANCA_PRINCIPAL = BANCAS_SINAL[0]
BANCA_RECUPERACAO = None
BANCAS = BANCAS_SINAL
BANCAS_RECUPERACAO = []


def direcao_inicial_banca(banca, direcao_sinal):
    del banca
    return str(direcao_sinal).strip().lower()


def direcao_banca_no_nivel(banca, direcao_base, nivel):
    del banca, nivel
    return str(direcao_base).strip().lower()



TIMEFRAME_POR_BANCA = {
    banca: tuple(sorted(TIMEFRAMES))
    for banca in BANCAS
}



# ============================================================
# ATIVOS
# ============================================================

# Catálogo dinâmico dos ativos disponíveis pela API IQ Option Options.\nATIVOS = []


# ============================================================
# ESTADO GLOBAL
# ============================================================

api = None
blitz_api = None
blitz_api_lock = threading.RLock()
blitz_practice_last_check = 0.0
ativos_blitz_cache = []
ativos_blitz_cache_at = 0.0
_blitz_orders = {}
_blitz_connect_attempt = None

api_lock = threading.RLock()
connect_lock = threading.Lock()
estado_lock = threading.RLock()

ativos_em_uso = set()
proxima_banca_indice = 0
bloqueados = {}
ativos_validos = set()
contador_sinais = 0
reservas_pendentes = {}  # Reservas ainda não enviadas à corretora
vitorias_progressao = 0
perdas_progressao = 0
entradas_globais_aceitas = 0
entradas_normais_desde_reset = 0
sinais_fechados_janela_global = 0
wins_base_janela_global = 0
losses_base_janela_global = 0
contador_entrada_lock = threading.Lock()
resultado_global_centavos = 0
pre_stop_loss_base_resultado_centavos = 0
ultimo_saldo_demo = None
saldo_inicial_demo = None
saldo_referencia_stop_win = None
perdas_desde_ultimo_gale = BOOTSTRAP_PERDAS_DESDE_GALE
recuperacoes_em_curso = set()
operacoes_ativas = {}
ordens_pendentes = {}
ordens_liquidadas = set()
operacoes_concluidas = set()
historico_operacoes = []  # últimos 100 sinais encerrados; volátil junto ao processo PRACTICE
envios_indeterminados = {}


# ============================================================
# ESTATÍSTICAS
# ============================================================

stats = {

    "wins": 0,
    "losses": 0,

    "win_direto": 0,
    "win_g1": 0,
    "win_g2": 0,
    "win_g3": 0,
    "win_g4": 0,
    "win_g5": 0,
    "win_g6": 0,

    "ordens_aceitas": 0,
    "ordens_recusadas": 0,
}


# ============================================================
# ESTADO DAS BANCAS
# ============================================================

estado_frentes = {

    banca: {

        "ocupada": False,

        "ativo": None,
        "direcao": None,
        "score": None,

        "timeframe": None,
        "expiracao": None,

        "order_id": None,

        "wins": 0,
        "losses": 0,
        "wins_base_janela": 0,
        "losses_base_janela": 0,
        "sinais_fechados_janela": 0,

        "win_direto": 0,
        "win_g1": 0,
        "win_g2": 0,
        "win_g3": 0,
        "win_g4": 0,
        "win_g5": 0,
        "win_g6": 0,

        "ordens_aceitas": 0,
        "ordens_recusadas": 0,

        "ultimo_sinal": None,

        "ciclo_gestao": 0,

        "entrada_atual": ENTRADA_MINIMA,
        "pair_id": None,
        "entrada_compartilhada_total_brl": ENTRADA_COMPARTILHADA_INICIAL_BRL,
        "gale_atual": 0,
        "gale_progression_level": GALES_FIXOS,
        "gales_reativos": GALES_FIXOS,

        "prejuizo_acumulado": 0.0,
        "pre_stop_loss_count": 0,
        "pre_stop_loss_ativo": False,
        "pre_stop_loss_ultima_perda": 0.0,
        "recuperacao_pendente": 0.0,
        "entradas_recuperacao_restantes": 0,
        "recuperacao_estendida": False,

        "em_recuperacao": False,
        "ciclo_em_execucao": False,
        "resultado_liquido": 0.0,
        "entrada_proxima_brl": ENTRADA_BASE_BRL,
        "lucro_ciclo_stop_win_brl": 0.0,
        "stop_win_count": 0,
        "envio_indeterminado": False,
    }

    for banca in BANCAS
}



# ============================================================
# TELEGRAM
# ============================================================

def telegram(texto):

    if not TELEGRAM_TOKEN or not CHAT_ID:
        return

    try:

        requests.post(
            f"https://api.telegram.org/bot"
            f"{TELEGRAM_TOKEN}/sendMessage",

            data={
                "chat_id": CHAT_ID,
                "text": texto,
            },

            timeout=10,
        )

    except Exception as e:

        log.warning(
            "TELEGRAM ERRO | %s",
            type(e).__name__
        )


# ============================================================
# CONEXÃO
# ============================================================

# Chamadas de leitura/conexão da biblioteca não oficial podem esperar sem limite.
# Cada chave tem um único worker; uma chamada atrasada nunca gera workers em série.
_chamadas_api_lock = threading.Lock()
_chamadas_api = {}
_cliente_conectando = None
_sessao_lock = threading.RLock()
PRAZO_CONSULTA_API = 5.0
PRAZO_CATALOGO_API = 20.0
PRAZO_ENVIO_DIGITAL = 10.0
PRAZO_RESULTADO_DIGITAL = 900.0


def chamada_api_limitada(chave, funcao, timeout=5.0, cliente=None):
    cliente = cliente if cliente is not None else api
    identificador = (id(cliente), chave)
    with _chamadas_api_lock:
        chamada = _chamadas_api.get(identificador)
        if chamada is None:
            chamada = {"evento": threading.Event(), "estado": None, "valor": None}
            _chamadas_api[identificador] = chamada

            def executar():
                try:
                    chamada["valor"] = funcao()
                    chamada["estado"] = "ok"
                except Exception as erro:
                    # IQ OptionAPIError.code é sanitizado pelo adapter; não registrar mensagens upstream.
                    codigo = getattr(erro, "code", None)
                    chamada["valor"] = codigo if isinstance(codigo, str) else type(erro).__name__
                    chamada["estado"] = "erro"
                finally:
                    chamada["evento"].set()

            threading.Thread(target=executar, daemon=True,
                             name="iq-consulta-" + str(chave)[:30]).start()
    if not chamada["evento"].wait(max(0, timeout)):
        return "timeout", None
    with _chamadas_api_lock:
        if _chamadas_api.get(identificador) is chamada:
            _chamadas_api.pop(identificador, None)
    return chamada["estado"], chamada["valor"]


def conectado():
    if api is None:
        return False
    estado, resposta = chamada_api_limitada("check_connect", api.check_connect,
                                            timeout=1.0)
    return estado == "ok" and resposta is True


def _confirmar_practice_sincrono(cliente):
    # O adaptador fixa e confirma o saldo PRACTICE antes de qualquer ordem.
    return cliente.get_balance_mode() == "PRACTICE"

def _confirmar_practice(cliente):
    confirmado = cliente is not None and cliente.check_connect() and _confirmar_practice_sincrono(cliente)
    if not confirmado:
        log.error("CONTA IQ OPTION PRACTICE NAO CONFIRMADA")
    return confirmado

def _conectar_na_sessao(cliente):
    return cliente.connect()


class _EnvioNaoRealizado(Exception):
    """Falha anterior à única invocação: nenhuma ordem saiu desta tentativa."""


def _enviar_na_sessao_practice(cliente, funcao):
    with _sessao_lock:
        if api is not cliente or not _confirmar_practice_sincrono(cliente):
            raise _EnvioNaoRealizado()
        return funcao()


def _saldo_practice_sincrono(cliente, exigir_atual=True):
    with _sessao_lock:
        if (exigir_atual and api is not cliente) or not _confirmar_practice_sincrono(cliente):
            raise ValueError("demo_nao_confirmada")
        return cliente.get_balance()


def aplicar_stop_win_se_atingido():
    """Stop win controlado de forma individual em finalizar_operacao_global."""
    return False


def conectar():
    global api, ultimo_saldo_demo, saldo_inicial_demo, saldo_referencia_stop_win, _cliente_conectando, ATIVOS
    global entrada_compartilhada_total_brl, entrada_compartilhada_inicializada
    if not IQ_EMAIL or not IQ_PASSWORD:
        log.error("IQ_EMAIL ou IQ_PASSWORD ausente.")
        return False
    if not connect_lock.acquire(timeout=1):
        log.warning("CONEXAO IQ OPTION EM ANDAMENTO | nova tentativa adiada")
        return False
    try:
        if conectado():
            nova = api
            if ATIVOS:
                return True
        else:
            if _cliente_conectando is None:
                _cliente_conectando = IQOptionClient(
                    IQ_EMAIL, IQ_PASSWORD, base_stake_amount=ENTRADA_BASE_BRL
                )
            nova = _cliente_conectando
            estado, resposta = chamada_api_limitada(
                "connect", lambda: _conectar_na_sessao(nova), 30.0, nova
            )
            if estado != "ok":
                log.error("CONEXAO IQ OPTION INDISPONIVEL | estado=%s | motivo=%s",
                          estado, str(resposta)[:80] if resposta is not None else "sem_detalhe")
                if estado != "timeout":
                    _cliente_conectando = None
                return False
            _cliente_conectando = None
            ok = isinstance(resposta, (tuple, list)) and len(resposta) >= 1 and resposta[0] is True
            if not ok or not _confirmar_practice(nova):
                return False
            # Preserve the verified PRACTICE session while the live catalog loads.
            # A catalog timeout will retry against this same connection, not relogin.
            with _sessao_lock:
                api = nova

        estado, saldo = chamada_api_limitada("balance", nova.get_balance, PRAZO_CONSULTA_API, nova)
        if estado != "ok" or isinstance(saldo, bool):
            log.warning("SALDO PRACTICE INDISPONIVEL | estado=%s", estado)
            return False
        saldo = float(saldo)
        if not math.isfinite(saldo) or saldo < 0:
            return False

        estado, simbolos = chamada_api_limitada(
            "iq_active_symbols", lambda: nova.get_active_symbols(refresh=True),
            PRAZO_CATALOGO_API, nova
        )
        if estado != "ok" or not isinstance(simbolos, dict) or not simbolos:
            log.error("CATALOGO IQ OPTION INDISPONIVEL | estado=%s | resposta=%s | tentativa_nova_em=10s",
                      estado, type(simbolos).__name__)
            return False
        ativos = sorted(simbolos)
        if not _sessao_lock.acquire(timeout=PRAZO_CONSULTA_API):
            log.error("SESSAO OCUPADA | publicacao_da_conexao_adiada")
            return False
        try:
            api = nova
            ATIVOS = ativos
        finally:
            _sessao_lock.release()
        with estado_lock:
            ultimo_saldo_demo = saldo
            if saldo_inicial_demo is None:
                saldo_inicial_demo = saldo
            if saldo_referencia_stop_win is None:
                saldo_referencia_stop_win = saldo_inicial_demo

        if not entrada_compartilhada_inicializada:
            entrada_compartilhada_total_brl = obter_entrada_compartilhada_base_brl(saldo, nova)
            entrada_compartilhada_inicializada = True
            log.info(
                "ENTRADAS INICIAIS | bancas=%s | base_por_banca=R$ %.2f | gales_iniciais=%s | max=%s | x%.1f",
                QTD_BANCAS, ENTRADA_BASE_BRL, GALES_INICIAIS, MAX_GALES, MULTIPLICADOR_GALE,
            )
        entrada = obter_entrada_base(saldo)
        moeda = nova.currency
        with estado_lock:
            for dados_banca in estado_frentes.values():
                dados_banca["entrada_atual"] = entrada
        log.info("IQ OPTION CONECTADA | conta=PRACTICE confirmada | moeda=%s | ativos=%s | usd_brl=%.4f",
                 moeda, len(ativos), float(nova.usd_to_brl))
        telegram(
            "🤖 Baskaraido Trader PRO ONLINE\n"
            "🧪 Corretora: IQ Option | Conta: PRACTICE confirmada\n"
            f"💰 Saldo PRACTICE: {saldo:.2f} {moeda}\n"
            f"💵 Entrada principal: R$ {calcular_entrada_principal_brl(saldo, nova):.2f} ({entrada:.2f} {moeda})\n"
            "🏦 Uma banca virtual, um sinal por vez\n"
            "⏱ Sinal em candles de 30 segundos (montados de candles de 5 segundos) | Contrato Digital M1\n"
            f"📊 Ativos Digital disponíveis: {len(ativos)}\n"
            "💰 Entrada fixa de R$ 2\n"
            "🔄 A entrada permanece fixa em R$ 2 após WIN ou LOSS\n"
            "🛑 Sem stop loss e sem stop win\n"
            "🏁 Sem stop win\n"
            "💵 Entrada fixa de R$ 2 por operação; sem gale\n"
            "⏳ Aguardar o vencimento do contrato Blitz de 30 segundos"
        )
        return True
    except Exception as erro:
        log.error("ERRO CONEXAO IQ OPTION | tipo=%s", type(erro).__name__)
        return False
    finally:
        connect_lock.release()

def garantir_conexao():
    return conectado() or conectar()


def testar_conectividade_iq(host, porta=443, timeout=4.0):
    """Diagnóstico TCP sem credenciais: separa DNS/egress de falha de login."""
    inicio = time.monotonic()
    try:
        enderecos = socket.getaddrinfo(host, porta, type=socket.SOCK_STREAM)
    except Exception as erro:
        return {"dns": False, "tcp": False, "erro": type(erro).__name__,
                "duracao": round(time.monotonic() - inicio, 2)}
    ultimo_erro = "sem_endereco"
    for familia, tipo, protocolo, _, endereco in enderecos[:4]:
        try:
            with socket.socket(familia, tipo, protocolo) as sock:
                sock.settimeout(timeout)
                sock.connect(endereco)
            return {"dns": True, "tcp": True, "erro": None,
                    "duracao": round(time.monotonic() - inicio, 2)}
        except Exception as erro:
            ultimo_erro = type(erro).__name__
    return {"dns": True, "tcp": False, "erro": ultimo_erro,
            "duracao": round(time.monotonic() - inicio, 2)}


def codigo_erro_blitz_seguro(erro):
    """Traduz erros de login em códigos úteis sem expor mensagens/credenciais."""
    mensagem = str(erro or "").lower()
    if "captcha" in mensagem:
        return "captcha_ou_verificacao_interativa"
    if "2fa" in mensagem or "two factor" in mensagem or "otp" in mensagem:
        return "autenticacao_de_dois_fatores"
    if any(p in mensagem for p in ("credential", "password", "unauthorized", "authentication failed", "invalid login")):
        return "credenciais_rejeitadas_ou_login"
    if "ws-connect" in mensagem:
        return "timeout_handshake_websocket"
    if "fase 'http'" in mensagem or "timeout http" in mensagem:
        return "timeout_login_http"
    if "timeout" in mensagem or "timed out" in mensagem:
        return "timeout_do_broker"
    if any(p in mensagem for p in ("websocket", "tls", "dns", "connection refused", "network")):
        return "falha_de_rede_ou_websocket"
    if any(p in mensagem for p in ("practice", "balance", "account")):
        return "falha_de_conta_ou_saldo"
    return type(erro).__name__


def garantir_blitz_practice(force_check=False):
    """Conecta à sessão Blitz em thread limitada; evita travar o worker Gunicorn."""
    global blitz_api, blitz_practice_last_check, _blitz_connect_attempt
    with blitz_api_lock:
        if blitz_api is not None:
            try:
                if force_check or time.monotonic() - blitz_practice_last_check >= 10:
                    saldo = blitz_api.assert_practice()
                    blitz_practice_last_check = time.monotonic()
                    log.info("SESSAO BLITZ VERIFICADA | conta=PRACTICE | moeda=%s",
                             str(saldo.get("currency", "desconhecida")))
                return True
            except Exception as erro:
                log.warning("SESSAO BLITZ PERDIDA | tipo=%s", type(erro).__name__)
                try:
                    blitz_api.close()
                except Exception:
                    pass
                blitz_api = None
                blitz_practice_last_check = 0.0

        tentativa = _blitz_connect_attempt
        if tentativa is None:
            tentativa = {"evento": threading.Event(), "adapter": None, "erro": None}
            _blitz_connect_attempt = tentativa
            inicio_conexao = time.monotonic()
            log.info("SESSAO BLITZ CONEXAO INICIADA | conta=PRACTICE | timeout_seg=150 | retries_limitados=true")

            def conectar_blitz():
                try:
                    testes_rede = {}
                    for host_iq in ("auth.iqoption.com", "api.iqoption.com",
                                    "iqoption.com", "ws.iqoption.com"):
                        teste = testar_conectividade_iq(host_iq)
                        testes_rede[host_iq] = teste
                        log.info(
                            "REDE IQ DIAGNOSTICO | host=%s | dns=%s | tcp_443=%s | erro=%s | duracao_seg=%s",
                            host_iq, teste["dns"], teste["tcp"], teste["erro"], teste["duracao"],
                        )
                    if not testes_rede["auth.iqoption.com"]["tcp"]:
                        # Teste sem credenciais: verifica se o host WSS acessível
                        # também publica o endpoint HTTP de login.
                        try:
                            resposta_endpoint = requests.get(
                                "https://ws.iqoption.com/api/v2/login",
                                timeout=5,
                                allow_redirects=False,
                                headers={"Accept": "application/json"},
                            )
                            status_endpoint = resposta_endpoint.status_code
                        except Exception as erro_endpoint:
                            status_endpoint = "erro_" + type(erro_endpoint).__name__
                        log.info(
                            "IQ ENDPOINT ALTERNATIVO | host=ws.iqoption.com | path=/api/v2/login | status_sem_credenciais=%s",
                            status_endpoint,
                        )
                        tentativa["erro"] = "rede_sem_acesso_auth_iqoption_com"
                        return
                    cliente = IQBlitzAdapter.connect_practice(
                        IQ_EMAIL, IQ_PASSWORD, allow_orders=False
                    )
                    saldo = cliente.assert_practice()
                    tentativa["adapter"] = cliente
                    tentativa["saldo"] = saldo
                except Exception as erro:
                    tentativa["erro"] = codigo_erro_blitz_seguro(erro)
                    log.warning("SESSAO BLITZ FALHA TECNICA | codigo=%s | duracao_seg=%.1f",
                                tentativa["erro"], time.monotonic() - inicio_conexao)
                finally:
                    tentativa["evento"].set()

            threading.Thread(
                target=conectar_blitz,
                daemon=True,
                name="conexao-iq-blitz-practice",
            ).start()

    if not tentativa["evento"].wait(25.0):
        log.error("SESSAO BLITZ TIMEOUT | conta=PRACTICE | tentativa_unica_em_andamento=true")
        return False

    with blitz_api_lock:
        if _blitz_connect_attempt is tentativa:
            _blitz_connect_attempt = None
        cliente = tentativa.get("adapter")
        erro = tentativa.get("erro")
        if cliente is None:
            log.error("SESSAO BLITZ INDISPONIVEL | codigo=%s",
                      erro or "falha_sem_detalhe")
            return False
        blitz_api = cliente
        blitz_practice_last_check = time.monotonic()
        saldo = tentativa.get("saldo") or {}
        log.info("SESSAO BLITZ CONECTADA | conta=PRACTICE | moeda=%s | ordens_habilitadas=false",
                 str(saldo.get("currency", "desconhecida")))
        return True


def listar_ativos_blitz():
    global ativos_blitz_cache, ativos_blitz_cache_at
    if not garantir_blitz_practice():
        return []
    agora = time.monotonic()
    if ativos_blitz_cache and agora - ativos_blitz_cache_at < 10:
        return list(ativos_blitz_cache)
    try:
        ativos = sorted(
            str(item["symbol"]).upper()
            for item in blitz_api.blitz_assets(30, refresh=True)
            if item.get("symbol")
        )
        ativos_blitz_cache = ativos
        ativos_blitz_cache_at = agora
        log.info("CATALOGO BLITZ ATUALIZADO | ativos_30s=%s", len(ativos))
        return list(ativos)
    except Exception as erro:
        log.warning("CATALOGO BLITZ INDISPONIVEL | tipo=%s", type(erro).__name__)
        return list(ativos_blitz_cache)


def obter_candles_blitz(ativo, quantidade=120):
    """Obtém candles fechados de 5s pela mesma sessão Blitz PRACTICE."""
    try:
        if not garantir_blitz_practice():
            return []
        blitz_api.get_blitz_asset(ativo, seconds=30)
        candles = blitz_api.candles(ativo, interval=5, count=max(3, int(quantidade)))
        if not isinstance(candles, list):
            return []
        return candles[-int(quantidade):]
    except Exception as erro:
        log.warning("CANDLES BLITZ 5S INDISPONIVEIS | ativo=%s | tipo=%s",
                    ativo, type(erro).__name__)
        return []


def garantir_practice():
    return garantir_conexao() and _confirmar_practice(api)


def obter_saldo_atual():
    global ultimo_saldo_demo
    try:
        if not garantir_practice():
            return None
        cliente = api
        estado, resposta = chamada_api_limitada("balance", lambda: _saldo_practice_sincrono(cliente),
                                                PRAZO_CONSULTA_API, cliente)
        if estado != "ok" or isinstance(resposta, bool):
            log.warning("SALDO PRACTICE INDISPONIVEL | estado=%s", estado)
            return None
        saldo = float(resposta)
        if not math.isfinite(saldo) or saldo < 0:
            return None
        with estado_lock:
            ultimo_saldo_demo = saldo
        return round(saldo, 2)
    except Exception as erro:
        log.warning("SALDO PRACTICE INDISPONIVEL | tipo=%s", type(erro).__name__)
        return None


def texto_saldo():

    saldo = obter_saldo_atual()

    if saldo is None:
        return "indisponível"

    return f"{saldo:.2f} {getattr(api, 'currency', '')}".strip()


# ============================================================
# BLOQUEIO
# ============================================================

def chave_bloqueio(
    ativo,
    expiracao
):

    return (
        ativo,
        expiracao
    )


def esta_bloqueado(
    ativo,
    expiracao
):

    chave = chave_bloqueio(
        ativo,
        expiracao
    )

    limite = bloqueados.get(
        chave
    )

    if limite is None:
        return False

    if time.time() >= limite:

        bloqueados.pop(
            chave,
            None
        )

        return False

    return True


def bloquear(
    ativo,
    expiracao,
    motivo
):

    bloqueados[
        chave_bloqueio(
            ativo,
            expiracao
        )
    ] = (
        time.time()
        + TEMPO_BLOQUEIO
    )

    log.warning(
        "BLOQUEADO | %s | "
        "DIGITAL M%s | %ss | %s",

        ativo,
        expiracao,
        TEMPO_BLOQUEIO,
        motivo
    )


# ============================================================
# CANDLES
# ============================================================

_candles_receptor_lock = threading.Lock()

sinais_blitz_processados = set()


def _consultar_candles_correlacionados(cliente, ativo, segundos, quantidade, agora):
    """Usa request_id do canal get-candles; None significa SDK incompatível."""
    import json
    import types

    baixo = getattr(cliente, "api", None)
    if not isinstance(getattr(baixo, "digital_option_placed_id", None), dict):
        return None
    websocket = getattr(baixo, "websocket", None)
    enviar = getattr(baixo, "send_websocket_request", None)
    if websocket is None or not callable(enviar):
        return None
    with _candles_receptor_lock:
        receptor = getattr(websocket, "_robo_candles_receptor", None)
        if receptor is None:
            original = getattr(websocket, "on_message", None)
            if not isinstance(original, types.MethodType):
                return None
            receptor = {"lock": threading.Lock(), "pedidos": {}}

            def receber(_websocket, mensagem):
                try:
                    # Só conserva candles dos nossos pedidos ainda pendentes.
                    # Não registra payloads de sessão ou de qualquer resposta.
                    dados = json.loads(mensagem)
                    if isinstance(dados, dict) and dados.get("name") == "candles":
                        chave = str(dados.get("request_id", ""))
                        with receptor["lock"]:
                            pedido = receptor["pedidos"].get(chave)
                            corpo = dados.get("msg")
                            if pedido is not None and isinstance(corpo, dict):
                                candles = corpo.get("candles")
                                if isinstance(candles, list):
                                    pedido["dados"] = candles
                                    pedido["evento"].set()
                except (ValueError, TypeError):
                    pass
                finally:
                    original(mensagem)

            # websocket-client 0.56.0 busca wss.on_message em cada frame e
            # invoca callback bound com apenas message. Preserva essa assinatura.
            websocket.on_message = types.MethodType(receber, websocket)
            websocket._robo_candles_receptor = receptor

    mapa = cliente.get_all_ACTIVES_OPCODE()
    if not isinstance(mapa, dict) or ativo not in mapa:
        return "ativo_sem_id_confirmado", None
    request_id = "robo-candles-" + str(time.monotonic_ns())
    pedido = {"evento": threading.Event(), "dados": None}
    with receptor["lock"]:
        receptor["pedidos"][request_id] = pedido
    try:
        corpo = {"name": "get-candles", "version": "2.0", "body": {
            "active_id": int(mapa[ativo]), "split_normalization": True,
            "size": segundos, "to": int(agora), "count": quantidade,
            "": mapa[ativo]}}

        def enviar_pedido():
            enviar(name="sendMessage", msg=corpo, request_id=request_id)
            return request_id

        estado, enviado = chamada_api_limitada("candles_raw:envio", enviar_pedido,
                                               PRAZO_CONSULTA_API, cliente)
        if estado != "ok":
            return estado, None
        if enviado != request_id:
            return "envio_anterior_concluido", None
        if not pedido["evento"].wait(PRAZO_CONSULTA_API):
            return "timeout_resposta_sem_request_id_confirmado", None
        return "ok", pedido["dados"]
    finally:
        with receptor["lock"]:
            receptor["pedidos"].pop(request_id, None)


def obter_candles(ativo, segundos, quantidade=100):
    if not garantir_conexao():
        return []
    try:
        cliente = api
        if not ativo_digital_disponivel(ativo):
            return []
        estado, dados = chamada_api_limitada(
            "candles:" + ativo + ":" + str(segundos),
            lambda: cliente.get_candles(ativo, segundos, quantidade, int(time.time())),
            PRAZO_CONSULTA_API, cliente
        )
        if estado != "ok" or not isinstance(dados, list):
            log.warning("CANDLES INDISPONIVEIS | ativo=%s | segundos=%s | estado=%s", ativo, segundos, estado)
            return []
        agora = int(time.time())
        candles = []
        for candle in dados:
            try:
                inicio = int(candle.get("from", 0))
                if inicio + segundos > agora and segundos != 5:
                    continue
                candles.append({
                    "from": inicio, "open": float(candle["open"]),
                    "close": float(candle["close"]), "max": float(candle["max"]),
                    "min": float(candle["min"]),
                })
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
        if len(candles) >= 60:
            with estado_lock:
                ativos_validos.add(ativo)
        return candles
    except Exception as erro:
        log.debug("CANDLES IQ OPTION ERRO | %s | %s", ativo, type(erro).__name__)
        return []



# ============================================================
# INDICADORES
# ============================================================

def media(lista):

    if not lista:
        return 0

    return (
        sum(lista)
        / len(lista)
    )


def desvio(lista):

    if not lista:
        return 0

    m = media(lista)

    return math.sqrt(

        sum(
            (x - m) ** 2
            for x in lista
        )

        / len(lista)
    )


def ema(
    valores,
    periodo
):

    if len(valores) < periodo:
        return None

    resultado = media(
        valores[:periodo]
    )

    k = 2 / (
        periodo + 1
    )

    for preco in valores[periodo:]:

        resultado = (
            preco * k
            + resultado * (1 - k)
        )

    return resultado


def rsi(
    valores,
    periodo=14
):

    if len(valores) < periodo + 1:
        return None

    ganhos = []
    perdas = []

    inicio = (
        len(valores)
        - periodo
    )

    for i in range(
        inicio,
        len(valores)
    ):

        d = (
            valores[i]
            - valores[i - 1]
        )

        if d >= 0:

            ganhos.append(d)
            perdas.append(0)

        else:

            ganhos.append(0)
            perdas.append(
                abs(d)
            )

    g = media(
        ganhos
    )

    p = media(
        perdas
    )

    if p == 0:
        return 100

    rs = g / p

    return (
        100
        - 100 / (1 + rs)
    )


def macd(valores):

    e12 = ema(
        valores,
        12
    )

    e26 = ema(
        valores,
        26
    )

    if (
        e12 is None
        or e26 is None
    ):
        return None

    return (
        e12 - e26
    )


def agrupar_candles(candles, minutos):
    """Monta candles M4/M6-M9 a partir de candles M1 completos e contíguos."""
    largura = int(minutos) * 60
    if largura <= 60 or largura % 60:
        return candles

    por_inicio = {}
    for candle in sorted(candles, key=lambda item: int(item["from"])):
        inicio = int(candle["from"])
        inicio = inicio - inicio % 60
        por_inicio[inicio] = candle

    intervalos = sorted({inicio - inicio % largura for inicio in por_inicio})
    agregados = []
    for intervalo in intervalos:
        inicios = range(intervalo, intervalo + largura, 60)
        partes = [por_inicio.get(inicio) for inicio in inicios]
        if any(parte is None for parte in partes):
            continue
        agregados.append({
            "from": intervalo,
            "open": float(partes[0]["open"]),
            "close": float(partes[-1]["close"]),
            "max": max(float(parte["max"]) for parte in partes),
            "min": min(float(parte["min"]) for parte in partes),
        })

    # Keep only the newest uninterrupted run to avoid treating a missing
    # minute as if it were an ordinary candle.
    trecho = []
    for candle in agregados:
        if trecho and candle["from"] != trecho[-1]["from"] + largura:
            trecho = []
        trecho.append(candle)
    return trecho


# ============================================================
# ESTRATÉGIA ATUAL
# ============================================================

# Três filtros independentes, avaliados em previsões virtuais por candle.
FILTROS_NOMES = ("TENDENCIA_EMA", "MOMENTUM_RSI", "MACD_MOMENTO")
FILTROS_MIN_AMOSTRAS = 20
FILTROS_JANELA = 100
FILTROS_ACERTO_MINIMO = 0.50
filtros_resultados = {nome: deque(maxlen=FILTROS_JANELA) for nome in FILTROS_NOMES}
filtros_pendentes = {}


def snapshot_filtros():
    with estado_lock:
        detalhes = {}
        for nome in FILTROS_NOMES:
            amostras = list(filtros_resultados[nome])
            detalhes[nome] = {
                "acertos": sum(amostras),
                "amostras": len(amostras),
                "assertividade": (sum(amostras) / len(amostras)) if amostras else None,
                "janela": FILTROS_JANELA,
            }
        elegiveis = [
            (sum(filtros_resultados[nome]) / len(filtros_resultados[nome]), nome)
            for nome in FILTROS_NOMES
            if len(filtros_resultados[nome]) >= FILTROS_MIN_AMOSTRAS
        ]
        lider = max(elegiveis, default=(None, None))
        return {"filtros": detalhes, "filtro_lider": lider[1],
                "assertividade_lider": lider[0],
                "amostras_minimas": FILTROS_MIN_AMOSTRAS}


def analisar(candles, ativo=None, timeframe=None):
    # A última vela recebida pode ainda estar aberta: só pontua velas fechadas.
    if len(candles) < 61:
        return None
    velas_fechadas = candles[:-1]
    closes = [float(c["close"]) for c in velas_fechadas]
    if len(closes) < 60:
        return None
    ultimo = velas_fechadas[-1]
    preco = closes[-1]

    ema20, ema50 = ema(closes, 20), ema(closes, 50)
    direcao_ema = None
    if ema20 is not None and ema50 is not None:
        if ema20 > ema50 and preco > ema20:
            direcao_ema = "call"
        elif ema20 < ema50 and preco < ema20:
            direcao_ema = "put"

    valor_rsi = rsi(closes)
    direcao_rsi = None
    if valor_rsi is not None:
        if 50 < valor_rsi <= 65:
            direcao_rsi = "call"
        elif 35 <= valor_rsi < 50:
            direcao_rsi = "put"

    valor_macd = macd(closes)
    direcao_macd = None
    if valor_macd is not None:
        if valor_macd > 0:
            direcao_macd = "call"
        elif valor_macd < 0:
            direcao_macd = "put"

    previsoes = {
        "TENDENCIA_EMA": direcao_ema,
        "MOMENTUM_RSI": direcao_rsi,
        "MACD_MOMENTO": direcao_macd,
    }
    chave = (str(ativo or "SEM_ATIVO").upper(), int(timeframe or 1))
    timestamp = ultimo.get("from", ultimo.get("timestamp", ultimo.get("to")))
    if timestamp is None:
        timestamp = str(ultimo.get("close"))
    timestamp = str(timestamp)

    with estado_lock:
        anterior = filtros_pendentes.get(chave)
        if anterior and anterior["timestamp"] != timestamp:
            movimento = preco - float(anterior["close"])
            if movimento != 0:
                resultado = "call" if movimento > 0 else "put"
                for nome, previsao in anterior["previsoes"].items():
                    if previsao in {"call", "put"}:
                        filtros_resultados[nome].append(previsao == resultado)
        filtros_pendentes[chave] = {
            "timestamp": timestamp,
            "close": preco,
            "previsoes": previsoes,
        }

        todos_candidatos = []
        candidatos_preferidos = []
        for nome in FILTROS_NOMES:
            direcao = previsoes[nome]
            if direcao not in {"call", "put"}:
                continue
            amostras = list(filtros_resultados[nome])
            assertividade_real = (
                sum(amostras) / len(amostras) if amostras else 0.5
            )
            amostras_maduras = len(amostras) >= FILTROS_MIN_AMOSTRAS
            assertividade = assertividade_real if amostras_maduras else 0.5
            candidato = {
                "direcao": direcao,
                "score": int(round(assertividade * 100)),
                "oposto": int(round((1 - assertividade) * 100)),
                "filtro": nome,
                "assertividade_filtro": round(assertividade * 100, 2),
                "amostras_filtro": len(amostras),
            }
            todos_candidatos.append(candidato)
            if amostras_maduras and assertividade_real >= FILTROS_ACERTO_MINIMO:
                candidatos_preferidos.append(candidato)
        # Prioriza filtros maduros acima do limite; se nenhum atingir o limite,
        # mantém o scanner operando pelo melhor sinal disponível.
        candidatos = candidatos_preferidos or todos_candidatos
        candidatos.sort(key=lambda item: (-item["assertividade_filtro"], item["filtro"]))
        if not candidatos:
            return None
        lider = candidatos[0]

    return {
        **lider,
        "candidatos": candidatos,
        "motivos": [item["filtro"] for item in candidatos],
    }

# Consulta de disponibilidade em thread daemon: a biblioteca não oficial
# pode bloquear nesta chamada. Cache impede consultas concorrentes repetidas.
_disponibilidade_lock = threading.Lock()
_disponibilidade_cache = {"dados": None, "ate": 0.0, "consultando": False, "tentar_apos": 0.0}

def listar_ativos_otc():
    """Retorna os símbolos abertos autorizados pelo catálogo IQ Option."""
    cliente = api
    if cliente is None:
        return list(ATIVOS)
    try:
        return sorted(cliente.get_active_symbols())
    except Exception as erro:
        log.warning("CATALOGO IQ OPTION INDISPONIVEL | tipo=%s", type(erro).__name__)
        return []


def ativo_digital_disponivel(ativo):
    """Confirma catálogo aberto para Options; contratos são revalidados antes da compra."""
    cliente = api
    if cliente is None or not isinstance(ativo, str):
        return None
    try:
        return bool(cliente.is_symbol_tradeable(ativo))
    except Exception:
        return None


_payout_cache = {}
_envios_digitais = {}
_clientes_por_ordem = {}
_envios_digitais_lock = threading.Lock()


def obter_payout_digital(ativo, expiracao, direcao=None, valor=None):
    cliente = api
    if cliente is None or int(expiracao) not in (1, 5, 15):
        return None
    if direcao is not None and str(direcao).strip().lower() not in ("call", "put"):
        return None
    chave = (id(cliente), str(ativo).upper(), int(expiracao))
    registro = _payout_cache.get(chave)
    if registro and time.monotonic() < registro["ate"]:
        return registro["payout"]
    estado, payout = chamada_api_limitada(
        "iq_payout:" + str(ativo) + ":" + str(expiracao),
        lambda: cliente.get_digital_payout(ativo, expiracao),
        PRAZO_CONSULTA_API, cliente
    )
    if estado != "ok" or isinstance(payout, bool):
        log.warning("PAYOUT IQ OPTION INDISPONIVEL | ativo=%s | M%s | estado=%s",
                    ativo, expiracao, estado)
        return None
    try:
        payout = float(payout)
    except (TypeError, ValueError, OverflowError):
        return None
    # IQOptionClient retorna a razão líquida do payout, por exemplo 0,82.
    if not math.isfinite(payout) or payout <= 0:
        return None
    _payout_cache[chave] = {"payout": payout, "ate": time.monotonic() + 15}
    return payout

def _motivo_recusa_seguro(resposta):
    # Não registrar payload arbitrário, que pode incluir dados da conta/sessão.
    codigos = {"error_place_digital_order", "insufficient_funds", "not_enough_money",
               "instrument_not_found", "instrument_expired", "instrument_suspended"}
    mensagens = {"rejected", "not enough money", "insufficient funds", "instrument not found"}
    if isinstance(resposta, dict):
        codigo = resposta.get("code")
        mensagem = resposta.get("message")
        return ((codigo if isinstance(codigo, str) and codigo in codigos else "recusa_iq_option") +
                (":" + mensagem if isinstance(mensagem, str) and mensagem in mensagens else ""))
    return "recusa_iq_option"


def _normalizar_confirmacao(resposta):
    if isinstance(resposta, (tuple, list)) and len(resposta) >= 2:
        ok, identificador = resposta[:2]
        if ok is False:
            return False, _motivo_recusa_seguro(identificador)
        if ok is not True:
            return None, "resposta_de_envio_sem_confirmacao"
    elif isinstance(resposta, int) and not isinstance(resposta, bool):
        identificador = resposta
        if identificador <= 0:
            return False, "recusa_iq_option"
    elif isinstance(resposta, dict):
        if isinstance(resposta.get("code"), str) and resposta.get("code") in {"error_place_digital_order", "insufficient_funds", "not_enough_money",
                                    "instrument_not_found", "instrument_expired", "instrument_suspended"}:
            return False, _motivo_recusa_seguro(resposta)
        return None, "resposta_de_envio_sem_confirmacao"
    else:
        return None, "resposta_de_envio_sem_confirmacao"
    valido = ((isinstance(identificador, int) and not isinstance(identificador, bool) and identificador > 0)
              or (isinstance(identificador, str) and identificador.isdigit() and int(identificador) > 0))
    return (True, identificador) if valido else (None, "identificador_de_ordem_nao_confirmado")


def _extrato_corresponde_ao_envio(transacoes, envio):
    """Retorna compras PRACTICE ainda não atribuídas que correspondem ao envio incerto."""
    if not isinstance(transacoes, list):
        return None
    app_id = str(getattr(envio.get("cliente"), "app_id", ""))
    inicio = float(envio.get("submitted_at", 0)) - 3
    simbolo = str(envio.get("ativo", "")).upper()
    direcao = str(envio.get("direcao", "")).upper()
    stake = round(float(envio.get("valor", 0)), 2)
    shortcode_prefix = f"{direcao}_{simbolo}_"
    # Várias bancas podem comprar o mesmo ativo, direção e valor em sequência.
    # Nunca atribua à nova tentativa um contrato que já pertence a outra ordem.
    with estado_lock:
        contratos_ja_atribuidos = {
            str(order_id) for order_id in set(ordens_pendentes) | set(ordens_liquidadas)
        }
    encontrados = set()
    for item in transacoes:
        if not isinstance(item, dict):
            continue
        if str(item.get("action_type", "")).lower() != "buy":
            continue
        if str(item.get("app_id", "")) != app_id:
            continue
        try:
            instante = float(item.get("transaction_time"))
            valor = abs(float(item.get("amount")))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(instante) or not math.isfinite(valor):
            continue
        if instante < inicio or abs(round(valor, 2) - stake) > 0.01:
            continue
        shortcode = str(item.get("shortcode", "")).upper()
        if not shortcode.startswith(shortcode_prefix):
            continue
        contract_id = item.get("contract_id")
        if isinstance(contract_id, bool):
            continue
        try:
            contract_id = int(contract_id)
        except (TypeError, ValueError, OverflowError):
            continue
        if contract_id > 0 and str(contract_id) not in contratos_ja_atribuidos:
            encontrados.add(contract_id)
    return sorted(encontrados)


def _consultar_compra_no_extrato(banca, envio):
    """Concilia um buy de resultado incerto sem nunca o reenviar."""
    agora = time.monotonic()
    proxima = float(envio.get("statement_next_at", 0))
    if agora < proxima:
        return None, "aguardando_conciliacao_no_extrato"

    tentativa = int(envio.get("statement_attempt", 0))
    chave = envio.get("statement_key")
    if chave is None:
        chave = f"statement:{banca}:{int(envio.get('submitted_at', 0))}:{tentativa}"
        envio["statement_key"] = chave
    cliente = envio["cliente"]
    desde = max(1, int(float(envio.get("submitted_at", time.time())) - 5))
    estado, transacoes = chamada_api_limitada(
        chave, lambda: cliente.get_statement(desde),
        PRAZO_CONSULTA_API, cliente
    )
    if estado == "timeout":
        return None, "extrato_demora_conciliacao_pendente"
    envio.pop("statement_key", None)
    envio["statement_attempt"] = tentativa + 1
    if estado != "ok":
        envio["statement_next_at"] = agora + min(15, (3, 5, 8, 10, 15)[min(tentativa, 4)])
        log.warning("CONCILIACAO PRACTICE INDISPONIVEL | banca=%s | codigo=%s | proxima_tentativa_segundos=%.0f",
                    banca, str(transacoes)[:40], envio["statement_next_at"] - agora)
        return None, "extrato_demora_conciliacao_pendente"

    encontrados = _extrato_corresponde_ao_envio(transacoes, envio)
    if encontrados is None:
        envio["statement_next_at"] = agora + 5
        return None, "extrato_demora_conciliacao_pendente"
    if len(encontrados) == 1:
        log.info("CONCILIACAO PRACTICE CONFIRMADA | banca=%s | contrato=%s | conta=PRACTICE",
                 banca, encontrados[0])
        return True, encontrados[0]
    if len(encontrados) > 1:
        log.error("CONCILIACAO PRACTICE AMBIGUA | banca=%s | candidatos=%s | nao_reenviar=sim",
                  banca, len(encontrados))
        envio["statement_next_at"] = agora + 15
        return None, "mais_de_uma_compra_correspondente"

    envio["statement_no_match_count"] = int(envio.get("statement_no_match_count", 0)) + 1
    idade = time.time() - float(envio.get("submitted_at", time.time()))
    if idade >= 60 and envio["statement_no_match_count"] >= 2:
        log.warning("COMPRA PRACTICE AUSENTE NO EXTRATO | banca=%s | idade_segundos=%.0f | nova_entrada_liberada=true",
                    banca, idade)
        return False, "compra_nao_encontrada_no_extrato"
    espera = min(15, (3, 5, 8, 10, 15)[min(tentativa, 4)])
    envio["statement_next_at"] = agora + espera
    return None, "extrato_demora_conciliacao_pendente"


def consultar_confirmacao_envio(banca):
    with _envios_digitais_lock:
        envio = _envios_digitais.get(banca)
    if envio is None:
        return None, "envio_sem_registro"
    if envio.get("falha_envio"):
        ok, resultado = _consultar_compra_no_extrato(banca, envio)
        if ok is None:
            return None, resultado
    elif "resposta_terminal" in envio:
        ok, resultado = _normalizar_confirmacao(envio["resposta_terminal"])
    elif envio["modo"] == "raw_v2":
        if envio.get("request_id") is None:
            # O envio pode ter sido aceito mesmo sem o request_id retornar.
            # Nunca invoque buy novamente; reconcilie pelo extrato PRACTICE.
            envio["falha_envio"] = True
            return None, "request_id_ausente_conciliacao_no_extrato"
            if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
                envio["falha_envio"] = True
                return None, "request_id_nao_confirmado"
            envio["request_id"] = request_id
        if envio["request_id"] in envio.get("request_ids_anteriores", ()):
            envio["falha_envio"] = True
            return None, "request_id_reutilizado_sem_confirmacao"
        respostas = envio["cliente"].api.digital_option_placed_id
        resposta = respostas.get(envio["request_id"])
        if resposta is None:
            return None, "aguardando_confirmacao_iq_option"
        ok, resultado = _normalizar_confirmacao(resposta)
    else:
        estado, resposta = chamada_api_limitada(
            envio["chave"], envio["funcao"],
            timeout=PRAZO_ENVIO_DIGITAL, cliente=envio["cliente"]
        )
        if estado != "ok":
            if estado == "erro" and resposta == "_EnvioNaoRealizado":
                with _envios_digitais_lock:
                    _envios_digitais.pop(banca, None)
                return False, "practice_ou_sessao_alterada_antes_do_envio"
            if estado == "erro":
                envio["falha_envio"] = True
            return None, "envio_v2_sem_confirmacao"
        envio["resposta_terminal"] = resposta
        ok, resultado = _normalizar_confirmacao(resposta)
    if ok is not None:
        if ok:
            # Algumas respostas da API podem repetir um identificador antigo.
            # Nesse caso, confirme a compra no extrato antes de registrar ou liberar a banca.
            with estado_lock:
                ids_conhecidos = {str(x) for x in set(ordens_pendentes) | set(ordens_liquidadas)}
            if str(resultado) in ids_conhecidos:
                envio["falha_envio"] = True
                envio.pop("resposta_terminal", None)
                envio["statement_next_at"] = 0
                log.warning(
                    "ID DE ORDEM REPETIDO | banca=%s | ativo=%s | order_id=%s | "
                    "confirmacao_pelo_extrato=true",
                    banca, envio.get("ativo"), resultado,
                )
                return None, "order_id_repetido_conciliar_extrato"
        with _envios_digitais_lock:
            _envios_digitais.pop(banca, None)
        if ok:
            _clientes_por_ordem[resultado] = envio["cliente"]
            with estado_lock:
                stats["ordens_aceitas"] += 1
                estado_frentes[banca]["ordens_aceitas"] += 1
            log.info("ORDEM ACEITA | banca=%s | ativo=%s | order_id=%s | conta=PRACTICE",
                     banca, envio["ativo"], resultado)
        else:
            with estado_lock:
                stats["ordens_recusadas"] += 1
                estado_frentes[banca]["ordens_recusadas"] += 1
            log.warning("ORDEM RECUSADA | banca=%s | ativo=%s | motivo=%s",
                        banca, envio["ativo"], resultado)
            bloquear(envio["ativo"], envio["expiracao"], resultado)
    return ok, resultado


def _preparar_envio_v2(cliente, ativo, valor, direcao, expiracao, profit_target=None):
    metodo = getattr(cliente, "buy_digital_spot_v2", None)
    if not callable(metodo):
        return None, "biblioteca_sem_buy_digital_spot_v2"
    return {
        "modo": "wrapper_v2",
        "funcao": lambda: _enviar_na_sessao_practice(
            cliente, lambda: metodo(ativo, valor, direcao, expiracao)
        ),
    }, None


def executar_ordem(banca, ativo, valor, direcao, expiracao, profit_target=None):
    """Envia uma compra Digital M1; em timeout, reconcilia a mesma compra."""
    def recusar(motivo):
        log.warning("ORDEM DIGITAL NAO ENVIADA | banca=%s | ativo=%s | motivo=%s",
                    banca, ativo, motivo)
        return False, motivo

    with _envios_digitais_lock:
        envio_ja_pendente = banca in _envios_digitais
    if envio_ja_pendente:
        return consultar_confirmacao_envio(banca)

    try:
        ativo = str(ativo).strip().upper()
        direcao = str(direcao).strip().lower()
        valor = round(float(valor), 2)
        expiracao = int(expiracao)
    except (TypeError, ValueError, OverflowError):
        return recusar("parametros_invalidos")

    if expiracao != 1:
        return recusar("expiracao_digital_deve_ser_1_minuto")
    if not EXECUTAR_ORDENS:
        return recusar("EXECUTAR_ORDENS=false")
    if not IQ_DIGITAL_EXECUTAR_ORDENS:
        return recusar("IQ_DIGITAL_EXECUTAR_ORDENS=false")
    if not math.isfinite(valor) or valor < ENTRADA_MINIMA:
        return recusar("valor_invalido_ou_abaixo_do_minimo")
    if direcao not in ("call", "put"):
        return recusar("direcao_invalida")
    if esta_bloqueado(ativo, expiracao):
        return recusar("ativo_bloqueado")
    if not garantir_practice():
        return recusar("sessao_iq_practice_indisponivel")

    cliente = api
    if cliente is None or not _confirmar_practice(cliente):
        return recusar("conta_practice_nao_confirmada")
    if ativo_digital_disponivel(ativo) is not True:
        return recusar("ativo_digital_indisponivel")
    payout = obter_payout_digital(ativo, 1, direcao, valor)
    try:
        payout = float(payout)
    except (TypeError, ValueError, OverflowError):
        return recusar("payout_digital_indisponivel")
    if not math.isfinite(payout) or payout <= 0:
        return recusar("payout_digital_indisponivel")

    preparado, erro = _preparar_envio_v2(cliente, ativo, valor, direcao, 1, profit_target)
    if preparado is None:
        return recusar(erro or "executor_digital_indisponivel")

    chave = f"digital_buy:{banca}:{time.time_ns()}"
    envio = {
        **preparado,
        "cliente": cliente,
        "chave": chave,
        "ativo": ativo,
        "direcao": direcao,
        "valor": valor,
        "expiracao": 1,
        "submitted_at": time.time(),
        "request_ids_anteriores": (),
        "statement_attempt": 0,
        "statement_next_at": 0,
    }
    with _envios_digitais_lock:
        if banca in _envios_digitais:
            return None, "envio_digital_ja_pendente"
        _envios_digitais[banca] = envio

    ok, resultado = consultar_confirmacao_envio(banca)
    if ok is True:
        log.info(
            "ORDEM DIGITAL ACEITA | banca=%s | ativo=%s | direcao=%s | "
            "valor=%.2f | expiracao=M1 | payout=%.3f | order_id=%s | conta=PRACTICE",
            banca, ativo, direcao, valor, payout, resultado,
        )
    elif ok is False:
        log.warning("ORDEM DIGITAL RECUSADA | banca=%s | ativo=%s | motivo=%s",
                    banca, ativo, resultado)
    else:
        log.warning("ORDEM DIGITAL AGUARDANDO CONFIRMACAO | banca=%s | ativo=%s | "
                    "mesma_compra_em_conciliacao=true | conta=PRACTICE", banca, ativo)
    return ok, resultado

def _ler_resultado_digital(cliente, order_id):
    baixo = getattr(cliente, "api", None)
    order_async = getattr(baixo, "order_async", None)
    if isinstance(order_async, dict):
        registro = order_async.get(order_id)
        if registro is None:
            try:
                registro = order_async.get(int(order_id))
            except (TypeError, ValueError, OverflowError):
                registro = None
        dados = registro.get("position-changed", {}).get("msg") if isinstance(registro, dict) else None
        if isinstance(dados, dict):
            if dados.get("status") != "closed":
                return False, None
            if dados.get("close_reason") == "expired":
                try:
                    if isinstance(dados["close_profit"], bool) or isinstance(dados["invest"], bool):
                        return False, None
                    return True, float(dados["close_profit"]) - float(dados["invest"])
                except (KeyError, TypeError, ValueError):
                    return False, None
            if dados.get("close_reason") == "default":
                return True, dados.get("pnl_realized")
            return False, None
    estado, resposta = chamada_api_limitada(
        "resultado:" + str(order_id),
        lambda: cliente.check_win_digital_v2(order_id),
        PRAZO_CONSULTA_API, cliente,
    )
    return resposta if estado == "ok" else (False, None)


def aguardar_resultado(order_id):
    blitz_cliente = _blitz_orders.get(str(order_id))
    if blitz_cliente is not None:
        inicio = time.monotonic()
        while time.monotonic() - inicio < PRAZO_RESULTADO_DIGITAL:
            try:
                resultado_blitz = blitz_cliente.wait_result(str(order_id), timeout_secs=8)
                status = resultado_blitz["status"]
                lucro = float(resultado_blitz["net"])
                if status not in ("win", "loss", "draw") or not math.isfinite(lucro):
                    raise ValueError("resultado_blitz_invalido")
                _blitz_orders.pop(str(order_id), None)
                log.info("RESULTADO BLITZ %s | order_id=%s | liquido=%.2f | conta=PRACTICE",
                         status.upper(), order_id, lucro)
                return status, lucro
            except BlitzAdapterError as erro:
                if str(erro) != "resultado_blitz_pendente":
                    log.warning("RESULTADO BLITZ AINDA NAO CONFIRMADO | order_id=%s | tipo=%s",
                                order_id, type(erro).__name__)
            except Exception as erro:
                log.warning("RESULTADO BLITZ AINDA NAO CONFIRMADO | order_id=%s | tipo=%s",
                            order_id, type(erro).__name__)
            time.sleep(0.5)
        log.error("RESULTADO BLITZ PENDENTE | order_id=%s | banca deve permanecer bloqueada",
                  order_id)
        return "timeout", 0

    inicio = time.monotonic()
    while time.monotonic() - inicio < PRAZO_RESULTADO_DIGITAL:
        try:
            if not garantir_conexao():
                time.sleep(2)
                continue
            cliente_original = _clientes_por_ordem.get(order_id)
            resposta = _ler_resultado_digital(cliente_original or api, order_id)
            fechado = isinstance(resposta, (tuple, list)) and len(resposta) >= 2 and resposta[0] is True
            if not fechado and cliente_original is not None and cliente_original is not api:
                resposta = _ler_resultado_digital(api, order_id)
            if isinstance(resposta, (tuple, list)) and len(resposta) >= 2 and resposta[0] is True:
                if isinstance(resposta[1], bool):
                    raise ValueError("resultado booleano")
                lucro = float(resposta[1])
                if not math.isfinite(lucro):
                    raise ValueError("resultado nao finito")
                resultado = "win" if lucro > 0 else "loss" if lucro < 0 else "draw"
                log.info("RESULTADO %s | order_id=%s | lucro=%.2f | fonte=IQ OPTION",
                         resultado.upper(), order_id, lucro)
                _clientes_por_ordem.pop(order_id, None)
                return resultado, lucro
        except Exception as erro:
            log.warning("RESULTADO AINDA NAO CONFIRMADO | order_id=%s | tipo=%s",
                         order_id, type(erro).__name__)
        time.sleep(1)
    log.warning("RESULTADO PENDENTE | order_id=%s | prazo_esgotado_sem_liquidacao", order_id)
    return "timeout", 0


# ============================================================
# ESTATÍSTICAS
# ============================================================

def taxa(
    wins,
    losses
):

    total = (
        wins + losses
    )

    if total == 0:
        return 0

    return round(
        wins / total * 100,
        2
    )


def gales_por_assertividade(percentual):
    """Faixas antigas: <50%=4, 50-<60=3, 60-<70=2, 70-<80=1, >=80=0."""
    valor = max(0.0, min(100.0, float(percentual)))
    if valor < 50: return 4
    if valor < 60: return 3
    if valor < 70: return 2
    if valor < 80: return 1
    return 0


def taxa_global_real(wins, losses):
    """Percentual global baseado apenas nos WINs e LOSSes reais."""
    return taxa(wins, losses)


def placar_global_janela_real():
    """Placar real desde o último bloco de 300 sinais encerrados."""
    with estado_lock:
        return (
            max(0, stats["wins"] - wins_base_janela_global),
            max(0, stats["losses"] - losses_base_janela_global),
        )


def taxa_global_janela_real():
    wins_reais, losses_reais = placar_global_janela_real()
    return taxa(wins_reais, losses_reais)


def taxa_banca_real(banca):
    """Percentual real da banca desde o último reset global de 300 sinais."""
    with estado_lock:
        dados = estado_frentes[banca]
        wins_reais = max(0, dados["wins"] - dados["wins_base_janela"])
        losses_reais = max(0, dados["losses"] - dados["losses_base_janela"])
        return taxa(wins_reais, losses_reais)


def registrar_operacao_fechada_assertividade(banca):
    """Conta operações fechadas para as janelas de assertividade."""
    global sinais_fechados_janela_global
    global wins_base_janela_global, losses_base_janela_global
    with estado_lock:
        dados = estado_frentes[banca]
        dados["sinais_fechados_janela"] += 1
        sinais_fechados_janela_global += 1

        if sinais_fechados_janela_global >= 100:
            wins_base_janela_global = stats["wins"]
            losses_base_janela_global = stats["losses"]
            sinais_fechados_janela_global = 0

        if dados["sinais_fechados_janela"] < 100:
            return False
        wins_janela = max(0, dados["wins"] - dados["wins_base_janela"])
        losses_janela = max(0, dados["losses"] - dados["losses_base_janela"])
        dados["wins_base_janela"] = dados["wins"]
        dados["losses_base_janela"] = dados["losses"]
        dados["sinais_fechados_janela"] = 0
        log.info("JANELA ESTATISTICA REINICIADA | banca=%s | operacoes_da_banca=100 | placar_janela=%sW/%sL",
                 banca, wins_janela, losses_janela)
        return True

def registrar_win(
    banca,
    nivel
):

    with estado_lock:

        stats[
            "wins"
        ] += 1

        estado_frentes[
            banca
        ][
            "wins"
        ] += 1

        chave = (
            "win_direto"
            if nivel == 0
            else f"win_g{nivel}"
        )

        if chave in stats:

            stats[
                chave
            ] += 1

        if chave in estado_frentes[banca]:

            estado_frentes[
                banca
            ][
                chave
            ] += 1


def registrar_loss(
    banca
):

    with estado_lock:

        stats[
            "losses"
        ] += 1

        estado_frentes[
            banca
        ][
            "losses"
        ] += 1


def atualizar_progressao_gale(banca, gales_da_sequencia, resultado, nivel_final):
    """Atualiza os gales da próxima sequência pelo resultado líquido fechado."""
    del gales_da_sequencia, nivel_final
    with estado_lock:
        dados = estado_frentes[banca]
        atual = int(dados.get("gale_progression_level", GALES_INICIAIS))
        if resultado == "loss":
            proximo = min(MAX_GALES, atual + 2)
        elif resultado == "win":
            proximo = max(GALES_MINIMOS, atual - 1)
        else:
            proximo = atual
        dados["gale_progression_level"] = proximo
        dados["gale_atual"] = 0
        dados["gales_reativos"] = proximo
        dados["entrada_atual"] = converter_brl_para_conta(
            float(dados.get("entrada_proxima_brl", ENTRADA_BASE_BRL)), api
        )
    return proximo


def gales_configurados_banca_locked(banca):
    dados = estado_frentes[banca]
    return max(
        GALES_MINIMOS,
        min(MAX_GALES, int(dados.get("gale_progression_level", GALES_INICIAIS))),
    )


def multiplicador_por_banca(banca):
    return float(MULTIPLICADORES_POR_BANCA.get(banca, MULTIPLICADOR_GALE))


def multiplicador_por_gales(quantidade_gales, banca=None):
    del quantidade_gales
    return multiplicador_por_banca(banca) if banca else MULTIPLICADOR_GALE

def valores_do_ciclo(
    entrada,
    quantidade_gales=None,
    multiplicador=None
):

    if quantidade_gales is None:
        quantidade_gales = GALES_POR_CICLO

    if multiplicador is None:
        multiplicador = MULTIPLICADOR_GALE

    return [

        round(
            float(entrada)
            * (
                multiplicador
                ** nivel
            ),
            2
        )

        for nivel in range(
            quantidade_gales + 1
        )
    ]


# ============================================================
# GESTÃO INDIVIDUAL POR BANCA E RESUMO GLOBAL
# ============================================================

def em_centavos(valor):
    numero = Decimal(str(valor))
    if not numero.is_finite():
        raise ValueError("Valor financeiro não finito")
    return int((numero * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))




def percentual_lucro_atual_locked():
    """Variação do saldo atual em relação ao saldo PRACTICE inicial da gestão."""
    if ultimo_saldo_demo is None or saldo_inicial_demo is None:
        return 0.0
    try:
        saldo_atual = Decimal(str(ultimo_saldo_demo))
        saldo_inicial = Decimal(str(saldo_inicial_demo))
        if (not saldo_atual.is_finite() or not saldo_inicial.is_finite()
                or saldo_inicial <= 0 or saldo_atual < 0):
            return 0.0
        return float((saldo_atual - saldo_inicial) / saldo_inicial)
    except Exception:
        return 0.0


def quantidade_bancas_sinal_por_faixa_locked():
    """Quantidade fixa de bancas independentes."""
    return len(BANCAS_SINAL)


def saldo_negativo_sessao_brl_locked():
    """Esta estratégia não tem recuperação nem dívida compartilhada."""
    return 0.0


def entrada_por_banca_brl_locked(banca):
    dados = estado_frentes[banca]
    return max(ENTRADA_MINIMA, float(
        dados.get("entrada_proxima_brl", ENTRADA_BASE_BRL)
    ))


def recuperacao_compartilhada_por_banca_locked():
    return {banca: 0.0 for banca in BANCAS}


def _banca_ocupada_locked(banca):
    dados = estado_frentes[banca]
    return (
        dados["ocupada"] or banca in operacoes_ativas
        or dados["envio_indeterminado"] or banca in reservas_pendentes
        or any(ordem["banca"] == banca for ordem in ordens_pendentes.values())
    )


def bancas_recuperacao_ocupadas_locked():
    """Retorna as bancas que têm ciclo, envio ou ordem ainda em aberto."""
    return [banca for banca in BANCAS if _banca_ocupada_locked(banca)]


def atualizar_modo_recuperacao_locked():
    global modo_recuperacao_compartilhada
    modo_recuperacao_compartilhada = False
    recuperacoes_em_curso.clear()


def bancas_ativas_locked():
    """A banca única continua livre para sinais ou recuperação."""
    atualizar_modo_recuperacao_locked()
    if pre_stop_loss_pendente is not None:
        return []
    return [banca for banca in BANCAS_SINAL if not _banca_ocupada_locked(banca)]
def prejuizo_global_atual():
    return recuperacao_pendente_total()


def prejuizo_banca_atual(banca):
    return recuperacao_pendente_banca(banca)

def recuperacao_pendente_total():
    with estado_lock:
        return round(sum(
            max(0.0, float(estado_frentes[banca].get("recuperacao_pendente", 0.0)))
            for banca in BANCAS_SINAL
        ), 2)


def recuperacao_pendente_banca(banca):
    with estado_lock:
        return estado_frentes[banca]["recuperacao_pendente"]


def prejuizo_global_atual():
    return recuperacao_pendente_total()


def prejuizo_banca_atual(banca):
    return recuperacao_pendente_banca(banca)

def obter_meta_lucro_conta():
    """Retorna a meta do contrato na moeda da conta IQ Option PRACTICE."""
    try:
        valor = float(getattr(api, "profit_target", 0.0))
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return valor if math.isfinite(valor) and valor > 0 else 0.0


def calcular_alvo_recuperacao(prejuizo):
    """Aplica o percentual à perda individual concluída da banca."""
    valor = Decimal(str(prejuizo))
    percentual = Decimal(str(RECUPERACAO_PERCENTUAL))
    if not valor.is_finite() or not percentual.is_finite():
        raise ValueError("Alvo de recuperação inválido")
    return float(max(Decimal("0"), valor) * percentual)


def calcular_entrada_recuperacao(perda_anterior, payout_liquido, saldo=None, lucro_alvo=None):
    """Usa a entrada base mais 100% da dívida individual acumulada."""
    del payout_liquido, saldo, lucro_alvo
    return round(ENTRADA_BASE_BRL + calcular_alvo_recuperacao(perda_anterior), 2)


def obter_limite_pre_stop_loss_conta(saldo=None):
    """Calcula o limite configurado de perda; zero desativa o pré-stop."""
    try:
        referencia = saldo if saldo is not None else ultimo_saldo_demo
        if referencia is None:
            return 0.0
        valor = Decimal(str(referencia))
        if not valor.is_finite() or valor <= 0:
            return 0.0
        return float((valor * PRE_STOP_LOSS_PERCENTUAL).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ))
    except Exception as erro:
        log.warning("PRE-STOP SEM SALDO DE REFERENCIA | tipo=%s", type(erro).__name__)
        return 0.0


def obter_limite_pre_stop_loss_brl(saldo=None):
    """Converte o limite de perda configurado para reais para exibição."""
    try:
        limite_conta = obter_limite_pre_stop_loss_conta(saldo)
        return float(converter_conta_para_brl(limite_conta, api))
    except Exception as erro:
        log.warning("PRE-STOP SEM CONVERSAO BRL | tipo=%s", type(erro).__name__)
        return 0.0


def pre_stop_loss_atingido(perda_confirmada, proxima_entrada=0.0, saldo=None):
    """Retorna se a perda acumulada e a próxima entrada alcançam o limite percentual."""
    if pre_stop_loss_pendente is not None:
        return True
    if PRE_STOP_LOSS_BRL <= 0 and PRE_STOP_LOSS_PERCENTUAL <= 0:
        return False
    limite_centavos = em_centavos(obter_limite_pre_stop_loss_conta(saldo))
    if limite_centavos <= 0:
        return False
    perda_centavos = max(0, em_centavos(perda_confirmada))
    proxima_centavos = max(0, em_centavos(proxima_entrada))
    return perda_centavos >= limite_centavos or perda_centavos + proxima_centavos > limite_centavos

def reiniciar_gestao_banca_apos_pre_stop(banca, perda_operacao):
    """Reinicia a entrada da banca após o pré-stop global."""
    global pre_stop_loss_pendente, divida_recuperacao_compartilhada_centavos
    global pre_stop_loss_base_resultado_centavos
    global perdas_brutas_bancas_sinal_centavos, resultado_liquido_recuperacao_centavos
    global sinais_perdedores_pendentes
    with estado_lock:
        for nome in BANCAS:
            dados = estado_frentes[nome]
            if nome == banca:
                dados["pre_stop_loss_count"] += 1
                dados["pre_stop_loss_ultima_perda"] = round(float(perda_operacao), 2)
            dados["pre_stop_loss_ativo"] = False
            dados["resultado_liquido"] = 0.0
            dados["prejuizo_acumulado"] = 0.0
            dados["recuperacao_pendente"] = 0.0
            dados["em_recuperacao"] = False
            dados["gale_progression_level"] = GALES_FIXOS
            dados["gale_atual"] = 0
            dados["gales_reativos"] = GALES_FIXOS
            dados["entradas_recuperacao_restantes"] = 0
            dados["recuperacao_estendida"] = False
            dados["lucro_ciclo_stop_win_brl"] = 0.0
        pre_stop_loss_base_resultado_centavos = resultado_global_centavos
        divida_recuperacao_compartilhada_centavos = 0
        perdas_brutas_bancas_sinal_centavos = 0
        resultado_liquido_recuperacao_centavos = 0
        sinais_perdedores_pendentes.clear()
        pre_stop_loss_pendente = None
        pair_id = estado_frentes[banca].get("pair_id")
        pair = pares_compartilhados.get(pair_id) if pair_id else None
        if pair is not None:
            pair["pre_stop_reiniciar"] = True
        atualizar_modo_recuperacao_locked()
    log.warning(
        "PRE-STOP LOSS | banca=%s | perda_conta=%.2f | limite_conta=%.2f | limite_brl=%.2f | "
        "ciclo_reiniciado=true | recuperacao_zerada=true | historico_global_preservado=true | conta=PRACTICE",
        banca, perda_operacao, obter_limite_pre_stop_loss_conta(), obter_limite_pre_stop_loss_brl()
    )
    telegram(
        f"🛑 PRÉ STOP-LOSS | {banca}\n"
        f"Limite atual (50% do saldo): R$ {obter_limite_pre_stop_loss_brl():.2f}. "
        "O ciclo das bancas foi reiniciado, a pendência de recuperação foi zerada "
        "e o robô continua operando após o reset. IQ Option PRACTICE"
    )
    return True

def prejuizo_global_conta_centavos_locked():
    """Calcula a queda líquida da estratégia desde o início da sessão."""
    resultado_desde_base = (
        int(resultado_global_centavos) - int(pre_stop_loss_base_resultado_centavos)
    )
    realizado = max(0, -resultado_desde_base)
    em_aberto = sum(
        max(0, -int(contexto.get("resultado_centavos", 0)))
        for contexto in operacoes_ativas.values()
    )
    return realizado + em_aberto


def processar_pre_stop_loss(banca, ativo):
    """Bloqueia novas entradas e reinicia após fecharem os ciclos abertos."""
    global pre_stop_loss_pendente
    with estado_lock:
        contexto = operacoes_ativas.get(banca)
        perda = prejuizo_global_conta_centavos_locked() / 100
        outras_ativas = any(nome != banca for nome in operacoes_ativas)
        if envios_indeterminados or ordens_pendentes or reservas_pendentes or outras_ativas:
            if pre_stop_loss_pendente is None:
                pre_stop_loss_pendente = {
                    "banca": banca, "ativo": ativo, "perda": round(perda, 2)
                }
            log.warning(
                "PRE-STOP AGUARDA | banca=%s | demais operações encerram sem novas entradas",
                banca,
            )
            return False
    if contexto is not None and finalizar_operacao_global(banca) is None:
        return False
    return reiniciar_gestao_banca_apos_pre_stop(banca, perda)


def verificar_pre_stop_loss():
    """Aplica o pré-stop quando não houver operação pendente."""
    with estado_lock:
        if operacoes_ativas or ordens_pendentes or envios_indeterminados or reservas_pendentes:
            return False
        if pre_stop_loss_pendente is not None:
            pendente = dict(pre_stop_loss_pendente)
        else:
            perda_centavos = prejuizo_global_conta_centavos_locked()
            if not pre_stop_loss_atingido(perda_centavos / 100, 0.0, ultimo_saldo_demo):
                return False
            banca = BANCA_PRINCIPAL
            pendente = {
                "banca": banca,
                "ativo": estado_frentes[banca].get("ativo") or "PRE-STOP",
                "perda": perda_centavos / 100,
            }
    return reiniciar_gestao_banca_apos_pre_stop(
        pendente["banca"], pendente["perda"]
    )

def snapshot_gestao_global():
    with estado_lock:
        assertividade_filtros = snapshot_filtros()
        entradas_brl = {
            banca: entrada_por_banca_brl_locked(banca)
            for banca in BANCAS_SINAL
        }
        entradas_por_gale = {
            banca: {
                nivel: round(entradas_brl[banca] * multiplicador_por_banca(banca) ** nivel, 2)
                for nivel in range(gales_configurados_banca_locked(banca) + 1)
            }
            for banca in BANCAS_SINAL
        }
        lucro_ciclo_por_banca = {
            banca: round(float(estado_frentes[banca].get("lucro_ciclo_stop_win_brl", 0.0)), 2)
            for banca in BANCAS_SINAL
        }
        lucro_liquido_por_banca = {
            banca: round(float(estado_frentes[banca].get("resultado_liquido", 0.0)), 2)
            for banca in BANCAS_SINAL
        }
        recuperacao_por_banca = {
            banca: round(max(0.0, float(estado_frentes[banca].get("recuperacao_pendente", 0.0))), 2)
            for banca in BANCAS_SINAL
        }
        recuperacao_total = round(sum(recuperacao_por_banca.values()), 2)
        assertividade_por_banca = {
            banca: taxa_banca_real(banca) for banca in BANCAS_SINAL
        }
        gales_por_banca = {banca: gales_configurados_banca_locked(banca) for banca in BANCAS_SINAL}
        direcao_por_banca = {
            banca: estado_frentes[banca].get("direcao") or "aguardando sinal"
            for banca in BANCAS_SINAL
        }
        entrada_principal_brl = entradas_brl[BANCA_PRINCIPAL]
        multiplicador = MULTIPLICADORES_POR_BANCA[BANCA_PRINCIPAL]
        exposicao_por_banca = {
            banca: sum(entradas_por_gale[banca].values())
            for banca in BANCAS_SINAL
        }
        exposicao_maxima = max(exposicao_por_banca.values(), default=0.0)
        saldo_referencia = saldo_referencia_stop_win or saldo_inicial_demo
        return {
            "entrada_base": converter_brl_para_conta(entrada_principal_brl, api),
            "entrada_total_compartilhada_brl": sum(entradas_brl.values()),
            "exposicao_maxima_sinal_brl": exposicao_maxima,
            "saldo_minimo_para_entradas_iniciais_brl": sum(entradas_brl.values()),
            "saldo_minimo_para_sequencia_completa_brl": sum(exposicao_por_banca.values()),
            "entrada_por_banca_brl": entrada_principal_brl,
            "entradas_por_banca_brl": entradas_brl,
            "entrada_base_usd": None,
            "entrada_base_brl": ENTRADA_BASE_BRL,
            "entrada_minima_brl": ENTRADA_MINIMA,
            "entrada_minima_principal_brl": ENTRADA_MINIMA,
            "moeda_entrada": getattr(api, "currency", "BRL"),
            "entrada_percentual": 0.0,
            "entrada_percentual_principal": 0.0,
            "meta_lucro_brl": None,
            "stop_win_brl": None if STOP_WIN_BANCA_BRL <= 0 else STOP_WIN_BANCA_BRL,
            "stop_win_conta": None,
            "stop_win_por_banca_brl": {},
            "lucro_ciclo_por_banca_brl": lucro_ciclo_por_banca,
            "regra_stop_win": "Desativado.",
            "saldo_referencia_stop_win": saldo_referencia,
            "lucro_liquido_sessao_brl": lucro_liquido_pareado_centavos / 100,
            "stop_win_pareado_pendente": False,
            "lucro_liquido_global": resultado_global_centavos / 100,
            "resultado_liquido_global": resultado_global_centavos / 100,
            "prejuizo_global": 0.0,
            "prejuizo_neto_por_banca": lucro_liquido_por_banca,
            "perdas_brutas_banca1_brl": 0.0,
            "perdas_brutas_bancas_sinal_brl": 0.0,
            "resultado_liquido_recuperacao_brl": 0.0,
            "recuperacao_pendente_global": recuperacao_total,
            "divida_recuperacao_compartilhada_brl": 0.0,
            "modo_recuperacao_compartilhada": False,
            "limiar_ativacao_recuperacao_brl": 0.0,
            "recuperacao_pendente_por_banca": recuperacao_por_banca,
            "recuperacoes_em_curso": [banca for banca, valor in recuperacao_por_banca.items() if valor > 0],
            "entradas_globais_aceitas": entradas_globais_aceitas,
            "reinicializacao_gales_por_contagem": False,
            "regra_gales": "Por banca: sequência fechada em WIN reduz 1 gale (mínimo 0); em LOSS aumenta 1 (máximo 10); empate mantém; multiplicador 2x.",
            "gales_sem_limite": False,
            "max_gales_por_banca": {banca: MAX_GALES for banca in BANCAS_SINAL},
            "multiplicador_gale": multiplicador,
            "multiplicadores_por_banca": MULTIPLICADORES_POR_BANCA,
            "direcao_por_banca": direcao_por_banca,
            "recuperacao_por_dobra": False,
            "recuperacao_compartilhada": False,
            "recuperacao_percentual": RECUPERACAO_PERCENTUAL,
            "pre_stop_loss_brl": obter_limite_pre_stop_loss_brl(ultimo_saldo_demo),
            "assertividade_global": taxa_global_janela_real(),
            "wins_ciclo_assertividade": placar_global_janela_real()[0],
            "losses_ciclo_assertividade": placar_global_janela_real()[1],
            "sinais_encerrados_no_ciclo_assertividade": sinais_fechados_janela_global,
            "limite_reset_assertividade_global": 100,
            "gales_proximos": gales_configurados_banca_locked(BANCA_PRINCIPAL),
            "assertividade_por_banca": assertividade_por_banca,
            "gales_por_banca": gales_por_banca,
            "gale_atual_por_banca": {banca: int(estado_frentes[banca].get("gale_progression_level", GALES_INICIAIS)) for banca in BANCAS_SINAL},
            "prejuizo_por_banca": {banca: 0.0 for banca in BANCAS_SINAL},
            "sequencia_gales": list(range(gales_por_banca.get(BANCA_PRINCIPAL, GALES_INICIAIS) + 1)),
            "entradas_por_gale": entradas_por_gale[BANCA_PRINCIPAL],
            "entradas_por_gale_por_banca": entradas_por_gale,
            "quantidade_bancas": len(BANCAS_SINAL),
            "quantidade_bancas_sinal_ativas": len(BANCAS_SINAL),
            "faixa_lucro_percentual_atual": round(percentual_lucro_atual_locked() * 100, 2),
            "faixas_bancas": "Uma banca; Blitz 30s com velas de 5s; ordem bloqueada até validar API Blitz PRACTICE.",
            "bancas_sinal_ativas": list(BANCAS_SINAL),
            "filtros_sinais": assertividade_filtros["filtros"],
            "filtro_lider": assertividade_filtros["filtro_lider"],
            "assertividade_filtro_lider": assertividade_filtros["assertividade_lider"],
            "filtros_minimo_amostras": FILTROS_MIN_AMOSTRAS,
            "pre_stop_loss_conta": obter_limite_pre_stop_loss_conta(ultimo_saldo_demo),
            "pre_stop_loss_percentual": float(PRE_STOP_LOSS_PERCENTUAL * 100),
            "pre_stop_loss_tipo": "desativado",
            "regra_pre_stop_loss": "Stop loss desativado.",
            "multiplicadores_por_gales": {str(n): multiplicador ** n for n in range(MAX_GALES + 1)},
            "envio_indeterminado": dict(next(iter(envios_indeterminados.values())) if envios_indeterminados else {}) or None,
            "envios_indeterminados": [dict(item) for item in envios_indeterminados.values()],
            "envios_indeterminados_count": len(envios_indeterminados),
            "ordens_pendentes": len(ordens_pendentes),
            "ciclos": "Cada banca usa entrada-base de R$ 10; gale atualiza após o resultado líquido da sequência fechada; sem limites de stop win ou stop loss.",
            "regra_recuperacao": "Recuperação desativada.",
            "wins_progressao": vitorias_progressao,
            "losses_progressao": perdas_progressao,
        }


def marcar_envio_indeterminado(banca, ativo, nivel, valor, motivo):
    """Isola a banca e o ativo até confirmar se a ordem foi aceita."""
    with estado_lock:
        envios_indeterminados[banca] = {"banca": banca, "ativo": ativo, "nivel": nivel,
                                        "valor": valor, "motivo": str(motivo)}
        estado_frentes[banca]["envio_indeterminado"] = True
    log.error("ENVIO INDETERMINADO | %s | esta perna do par e o ativo ficam reservados até conciliação", banca)


def enviar_ordem_gerida(banca, ativo, direcao, expiracao, nivel=0):
    """Envia a entrada inicial ou um dos gales configurados com multiplicador x2."""
    global entradas_globais_aceitas, ultimo_saldo_demo
    with contador_entrada_lock:
        with estado_lock:
            contexto = operacoes_ativas.get(banca)
            if banca in envios_indeterminados:
                log.warning("SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=envio_indeterminado", banca, ativo)
                return False, "banca_com_envio_indeterminado", contexto
            # A outra perna do par permanece reservada até também encerrar.
            if any(o["banca"] == banca for o in ordens_pendentes.values()):
                log.warning("SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=ordem_ja_pendente", banca, ativo)
                return False, "ordem_ja_pendente", contexto
            if (nivel == 0 and contexto is not None) or (nivel > 0 and contexto is None):
                log.warning("SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=operacao_incompativel", banca, ativo)
                return False, "operacao_incompativel", contexto
            max_gales_banca = gales_configurados_banca_locked(banca)
            if nivel < 0 or nivel > max_gales_banca:
                log.warning("SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=max_gales | nivel=%s | max=%s", banca, ativo, nivel, max_gales_banca)
                return False, "max_gales_alcancado", contexto
            if nivel > 0 and nivel != contexto["ultimo_nivel_local"] + 1:
                log.warning("SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=nivel_invalido | nivel=%s", banca, ativo, nivel)
                return False, "nivel_invalido", contexto

        if not garantir_practice():
            log.warning("SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=sem_conexao_practice", banca, ativo)
            return False, "sem_conexao_practice", contexto
        try:
            saldo = float(obter_saldo_atual())
            if not math.isfinite(saldo) or saldo < 0:
                raise ValueError("saldo inválido")
        except Exception:
            log.warning("SALDO PRACTICE INDISPONIVEL | %s", banca)
            return False, "saldo_indisponivel", contexto

        prejuizo_aplicado = 0.0
        try:
            if nivel == 0:
                with estado_lock:
                    pair_id = estado_frentes[banca].get("pair_id")
                    pair = pares_compartilhados.get(pair_id, {})
                    entrada_total_brl = float(pair.get("entrada_total_brl", entrada_compartilhada_total_brl))
                    entrada_brl = float(pair.get("entradas_por_banca", {}).get(
                        banca, estado_frentes[banca].get("entrada_proxima_brl", ENTRADA_BASE_BRL)
                    ))
                base_para_entrada = converter_brl_para_conta(entrada_brl, api)
                prejuizo_aplicado = float(pair.get("prejuizo_por_banca", {}).get(
                    banca, float(estado_frentes[banca].get("prejuizo_acumulado", 0.0))
                ))
                log.info(
                    "ENTRADA GERENCIADA | banca=%s | modo=%s | alocacao_total=R$ %.2f | "
                    "entrada_banca=R$ %.2f | stake_conta=%.2f %s",
                    banca, pair.get("modo", "principal"), entrada_total_brl,
                    entrada_brl, base_para_entrada, getattr(api, "currency", "BRL"),
                )
            else:
                prejuizo_aplicado = float(contexto.get("prejuizo_alocado", 0.0))
                entrada_brl = float(contexto.get("entrada_brl", ENTRADA_BASE_BRL))
                base_para_entrada = float(contexto["entrada"])
            entrada_operacao = round(base_para_entrada * (multiplicador_por_banca(banca) ** int(nivel)), 2)
        except (ArithmeticError, TypeError, ValueError, OverflowError):
            log.error("ENTRADA BLOQUEADA | banca=%s | motivo=calculo_entrada_ou_recuperacao", banca)
            return False, "calculo_entrada_indisponivel", operacoes_ativas.get(banca)
        if not math.isfinite(entrada_operacao) or entrada_operacao <= 0:
            return False, "entrada_invalida", operacoes_ativas.get(banca)

        with estado_lock:
            ultimo_saldo_demo = saldo
            if nivel == 0:
                assertividade_atual = taxa_banca_real(banca)
                contexto = {
                    "posicao": 0,
                    "numero": estado_frentes[banca]["ciclo_gestao"] + 1,
                    "gales": max_gales_banca,
                    "assertividade_banca": assertividade_atual,
                    "base": base_para_entrada,
                    "entrada": base_para_entrada,
                    "entrada_brl": entrada_brl,
                    "entrada_compartilhada_total_brl": entrada_total_brl,
                    "prejuizo_alocado": prejuizo_aplicado,
                    "modo_recuperacao": pair.get("modo") == "recuperacao_apos_loss",
                    "meta_lucro_contrato": 0.0,
                    "payout_recuperacao": None,
                    "multiplicador": multiplicador_por_banca(banca),
                    "resultado_centavos": 0,
                    "primeira_ordem": None,
                    "ultimo_nivel": -1,
                    "ultimo_nivel_local": -1,
                    "ativo": ativo,
                }
            valor = round(float(entrada_operacao), 2)

        with estado_lock:
            comprometido = sum(o["valor"] for o in ordens_pendentes.values())
            disponivel = saldo - comprometido - sum(reservas_pendentes.values())
            perda_atual_centavos = prejuizo_global_conta_centavos_locked()
            bloqueio_pre_stop = pre_stop_loss_atingido(perda_atual_centavos / 100, valor, saldo)
            if bloqueio_pre_stop:
                log.warning("SINAL BLOQUEADO | banca=%s | motivo=pre_stop_loss | perda_atual=%.2f | proxima_entrada=%.2f | limite_conta=%.2f | limite_brl=%.2f", banca, perda_atual_centavos / 100, valor, obter_limite_pre_stop_loss_conta(saldo), obter_limite_pre_stop_loss_brl(saldo) or 0.0)
            if bloqueio_pre_stop:
                reservas_pendentes.pop(banca, None)
            elif valor > disponivel or valor < converter_brl_para_conta(ENTRADA_MINIMA, api):
                log.warning(
                    "SINAL BLOQUEADO | banca=%s | ativo=%s | motivo=saldo_insuficiente | "
                    "nivel=%s | valor=%s | saldo=%.2f | disponivel=%.2f",
                    banca, ativo, nivel, valor, saldo, disponivel,
                )
                return False, "saldo_insuficiente", operacoes_ativas.get(banca)
            if not bloqueio_pre_stop:
                reservas_pendentes[banca] = valor
                log.info(
                    "SALDO RESERVADO | banca=%s | ativo=%s | nivel=%s | valor=%.2f | "
                    "saldo=%.2f | disponivel=%.2f | recuperacao=%.2f | conta=PRACTICE",
                    banca, ativo, nivel, valor, saldo, disponivel, max(0.0, -float(estado_frentes[banca]["resultado_liquido"])),
                )
                if nivel == 0:
                    log.info(
                        "ENTRADA BASE | banca=%s | stake_conta=%.2f | moeda=%s | multiplicador=x%.1f;gales_na_sequencia=%s",
                        banca, valor, getattr(api, "currency", "BRL"), multiplicador_por_banca(banca),
                        int(estado_frentes[banca]["gale_progression_level"]),
                    )
                else:
                    log.info(
                        "GALE | banca=%s | ativo=%s | gale=G%s | base_usd=%.2f | "
                        "multiplicador=x%s | stake_conta=%.2f",
                        banca, ativo, nivel, contexto["entrada"], contexto.get("multiplicador", multiplicador_por_banca(banca)), valor,
                    )

        if bloqueio_pre_stop:
            processar_pre_stop_loss(banca, ativo)
            return False, "pre_stop_loss", operacoes_ativas.get(banca)

        try:
            ok, order_id = executar_ordem(
                banca, ativo, valor, direcao, expiracao, profit_target=0.0
            )
        except Exception as erro:
            ok, order_id = None, type(erro).__name__

        with estado_lock:
            if ok is None:
                marcar_envio_indeterminado(banca, ativo, nivel, valor, order_id)
                envios_indeterminados[banca]["contexto"] = dict(contexto)
                return None, order_id, contexto
            if not ok:
                reservas_pendentes.pop(banca, None)
                log.warning(
                    "RESERVA LIBERADA | banca=%s | ativo=%s | nivel=%s | motivo=ordem_nao_aceita",
                    banca, ativo, nivel,
                )
                return False, order_id, operacoes_ativas.get(banca)
            return confirmar_ordem_gerida(banca, ativo, nivel, valor, order_id, contexto)


def confirmar_ordem_gerida(banca, ativo, nivel, valor, order_id, contexto):
    """Confirmação imediata ou tardia compartilha a mesma transição contábil."""
    global entradas_globais_aceitas
    with estado_lock:
        id_repetido = any(
            str(conhecido) == str(order_id)
            for conhecido in set(ordens_pendentes) | set(ordens_liquidadas)
        )
        if not isinstance(order_id, (int, str)) or isinstance(order_id, bool) or not order_id or id_repetido:
            marcar_envio_indeterminado(banca, ativo, nivel, valor, "identificador de ordem inválido ou repetido")
            envios_indeterminados[banca]["contexto"] = dict(contexto)
            return None, "order_id_invalido_ou_repetido", contexto
        reservas_pendentes.pop(banca, None)
        if nivel == 0:
            entradas_globais_aceitas += 1
            contexto["primeira_ordem"] = order_id
            operacoes_ativas[banca] = contexto
            dados = estado_frentes[banca]
        contexto["ultimo_nivel_local"] = nivel
        contexto["ultimo_nivel"] = contexto["posicao"] + nivel
        ordens_pendentes[order_id] = {"banca": banca, "valor": valor,
                                      "nivel": contexto["ultimo_nivel"]}
        estado_frentes[banca].update(order_id=order_id, entrada_atual=contexto["entrada"],
                                     gale_atual=nivel,
                                     ciclo_gestao=contexto["numero"],
                                     em_recuperacao=contexto["prejuizo_alocado"] > 0)
        if contexto["prejuizo_alocado"] > 0:
            recuperacoes_em_curso.add(banca)
        return True, order_id, dict(contexto)


def reconciliar_envio_gerido(banca):
    """Consulta a requisição original; timeout nunca libera uma ordem incerta."""
    with contador_entrada_lock:
        with estado_lock:
            pendente = envios_indeterminados.get(banca)
            if not pendente:
                return False, "sem_envio_indeterminado", operacoes_ativas.get(banca)
            contexto = operacoes_ativas.get(banca) if pendente["nivel"] > 0 else pendente.get("contexto")
            if contexto is None:
                return None, "reconciliacao_manual_necessaria", None
        try:
            ok, resposta = consultar_confirmacao_envio(banca)
        except Exception as erro:
            log.warning("CONFIRMACAO PENDENTE | banca=%s | motivo=%s", banca, type(erro).__name__)
            return None, "confirmacao_indisponivel", contexto
        with estado_lock:
            if ok is None:
                return None, resposta, contexto
            if ok:
                confirmado = confirmar_ordem_gerida(banca, pendente["ativo"], pendente["nivel"],
                                                    pendente["valor"], resposta, contexto)
                if confirmado[0] is not True:
                    return confirmado
                log.info("ORDEM ACEITA TARDIA | banca=%s | ativo=%s | order_id=%s | conta=PRACTICE", banca, pendente["ativo"], resposta)
            else:
                reservas_pendentes.pop(banca, None)
                if pendente["nivel"] == 0 and banca in recuperacoes_em_curso:
                    recuperacoes_em_curso.discard(banca)
                confirmado = (False, resposta, operacoes_ativas.get(banca))
                log.warning("ORDEM RECUSADA TARDIA | banca=%s | ativo=%s | reserva_liberada=true | conta=PRACTICE", banca, pendente["ativo"])
            envios_indeterminados.pop(banca, None)
            estado_frentes[banca]["envio_indeterminado"] = False
            return confirmado


def aguardar_confirmacao_envio_gerido(banca):
    while True:
        ok, resposta, contexto = reconciliar_envio_gerido(banca)
        if ok is not None:
            return ok, resposta, contexto
        log.warning("CONFIRMACAO PENDENTE | banca=%s | reserva_mantida=true | mesmo_envio=true", banca)
        time.sleep(5)


def registrar_resultado_ordem(order_id, resultado, lucro):
    """Cada ordem é conciliada uma vez; só o sinal encerrado entra no ledger."""
    valor = em_centavos(lucro)
    if resultado not in ("win", "loss", "draw") or (resultado == "win" and valor <= 0) or (resultado == "loss" and valor >= 0) or (resultado == "draw" and valor != 0):
        raise ValueError("Resultado de ordem inconsistente")
    with estado_lock:
        if order_id in ordens_liquidadas:
            return False
        ordem = ordens_pendentes[order_id]
        contexto = operacoes_ativas[ordem["banca"]]
        contexto["resultado_centavos"] += valor
        contexto["ultimo_resultado_ordem"] = resultado.upper()
        contexto["houve_win_na_operacao"] = bool(contexto.get("houve_win_na_operacao")) or resultado == "win"
        contexto["ultimo_lucro_ordem_centavos"] = valor
        ordens_liquidadas.add(order_id)
        ordens_pendentes.pop(order_id)
        estado_frentes[ordem["banca"]]["order_id"] = None
        return True



def registrar_resultado_entrada_compartilhada(pair_id, banca, resultado_centavos):
    """Registra o resultado de cada sinal independente no saldo da sessão."""
    global lucro_liquido_pareado_centavos
    if not pair_id:
        return
    with estado_lock:
        trade = pares_compartilhados.get(pair_id)
        if trade is None or banca in trade["resultados"]:
            return
        try:
            resultado_brl_centavos = 0 if resultado_centavos is None else em_centavos(
                converter_conta_para_brl(int(resultado_centavos) / 100.0, api)
            )
        except Exception as erro:
            log.error("RESULTADO SEM CONVERSAO | banca=%s | tipo=%s", banca, type(erro).__name__)
            resultado_brl_centavos = 0
        trade["resultados"][banca] = resultado_brl_centavos
        membros = trade.get("membros", [BANCA_PRINCIPAL])
        if not all(membro in trade["resultados"] for membro in membros):
            return
        resultado_total = sum(trade["resultados"][membro] for membro in membros)
        lucro_liquido_pareado_centavos += resultado_total
        deficit_brl = saldo_negativo_sessao_brl_locked()
        for nome in BANCAS:
            estado_frentes[nome]["recuperacao_pendente"] = deficit_brl if nome == BANCA_RECUPERACAO else 0.0
            estado_frentes[nome]["em_recuperacao"] = nome == BANCA_RECUPERACAO and deficit_brl > 0
        atualizar_modo_recuperacao_locked()
        log.info("RODADA DE SINAIS ENCERRADA | bancas=%s | resultado=R$ %.2f | lucro_sessao=R$ %.2f | deficit_recuperacao=R$ %.2f",
                 len(membros), resultado_total / 100, lucro_liquido_pareado_centavos / 100, deficit_brl)
        pares_compartilhados.pop(pair_id, None)

def finalizar_operacao_global(banca):
    """Fecha a sequência da banca e prepara a próxima entrada com recuperação individual."""
    global resultado_global_centavos, vitorias_progressao, perdas_progressao
    global perdas_brutas_bancas_sinal_centavos, resultado_liquido_recuperacao_centavos
    global divida_recuperacao_compartilhada_centavos, sinais_perdedores_pendentes
    stop_win_banca_atingido = False
    with estado_lock:
        contexto = operacoes_ativas.get(banca)
        if contexto is None or estado_frentes[banca]["envio_indeterminado"] or any(o["banca"] == banca for o in ordens_pendentes.values()):
            return None
        if contexto["primeira_ordem"] not in operacoes_concluidas:
            resultado_global_centavos += contexto["resultado_centavos"]
            operacoes_concluidas.add(contexto["primeira_ordem"])
            dados = estado_frentes[banca]
            resultado_operacao = contexto["resultado_centavos"]
            try:
                resultado_operacao_brl_centavos = em_centavos(
                    converter_conta_para_brl(resultado_operacao / 100.0, api)
                )
            except Exception as erro:
                log.error("RESULTADO DA BANCA SEM CONVERSAO | banca=%s | tipo=%s", banca, type(erro).__name__)
                resultado_operacao_brl_centavos = resultado_operacao
            dados["lucro_ciclo_stop_win_brl"] = round(
                float(dados.get("lucro_ciclo_stop_win_brl", 0.0))
                + resultado_operacao_brl_centavos / 100,
                2,
            )
            if STOP_WIN_BANCA_BRL > 0 and dados["lucro_ciclo_stop_win_brl"] >= STOP_WIN_BANCA_BRL:
                dados["lucro_ciclo_stop_win_brl"] = 0.0
                dados["entrada_proxima_brl"] = ENTRADA_BASE_BRL
                dados["stop_win_count"] = int(dados.get("stop_win_count", 0)) + 1
                stop_win_banca_atingido = True
            dados["entrada_atual"] = converter_brl_para_conta(
                dados["entrada_proxima_brl"], api
            )
            if resultado_operacao > 0:
                registrar_win(banca, int(contexto.get("ultimo_nivel", 0)))
                vitorias_progressao += 1
                pass  # gale progress is updated for each individual contract
            elif resultado_operacao < 0:
                registrar_loss(banca)
                perdas_progressao += 1
                pass  # gale progress is updated for each individual contract
                pass  # As bancas não compartilham losses nem bloqueios de sinal.
            sinais_perdedores_pendentes.clear()
            local = em_centavos(dados["resultado_liquido"]) + resultado_operacao
            dados["resultado_liquido"] = local / 100
            dados["prejuizo_acumulado"] = max(0, -local) / 100
            dados["recuperacao_pendente"] = float(dados["prejuizo_acumulado"])
            dados["entrada_proxima_brl"] = round(
                ENTRADA_BASE_BRL + float(dados["prejuizo_acumulado"]), 2
            )
            dados["entrada_atual"] = converter_brl_para_conta(
                dados["entrada_proxima_brl"], api
            )
            dados["em_recuperacao"] = dados["prejuizo_acumulado"] > 0
            if dados["em_recuperacao"]:
                recuperacoes_em_curso.add(banca)
            else:
                recuperacoes_em_curso.discard(banca)
            historico_operacoes.append({
                "data": agora_brasil().isoformat(),
                "data_sinal": (dados.get("ultimo_sinal") or {}).get("data"),
                "conta": "PRACTICE",
                "banca": banca,
                "operacao": int(contexto.get("numero", 0)),
                "ativo": contexto.get("ativo"),
                "direcao": dados.get("direcao"),
                "score": dados.get("score"),
                "timeframe": dados.get("timeframe"),
                "timeframe_operacao": list(TIMEFRAME_POR_BANCA.get(banca, ())),
                "expiracao": dados.get("expiracao"),
                "resultado": "WIN" if resultado_operacao > 0 else "LOSS" if resultado_operacao < 0 else "EMPATE",
                "resultado_ciclo": "WIN" if resultado_operacao > 0 else "LOSS" if resultado_operacao < 0 else "EMPATE",
                "resultado_ultima_entrada": contexto.get("ultimo_resultado_ordem"),
                "resultado_exibicao": "WIN" if contexto.get("houve_win_na_operacao") else "LOSS" if resultado_operacao < 0 else "EMPATE",
                "lucro_ultima_entrada": int(contexto.get("ultimo_lucro_ordem_centavos", 0)) / 100,
                "resultado_liquido": resultado_operacao / 100,
                "entrada": float(contexto.get("entrada", 0.0)),
                "gale_inicio": int(contexto.get("posicao", 0)),
                "gales": None if RECUPERACAO_ATE_WIN else int(contexto.get("gales", 0)),
                "multiplicador": float(multiplicador_por_gales(contexto.get("gales", 0), banca)),
                "ultimo_nivel": int(contexto.get("ultimo_nivel", 0)),
                "recuperacao": float(contexto.get("prejuizo_alocado", 0.0)),
                "assertividade": float(contexto.get("assertividade_banca", 0.0)),
            })
            del historico_operacoes[:-100]
            registrar_operacao_fechada_assertividade(banca)

        operacoes_ativas.pop(banca)
        estado_frentes[banca]["em_recuperacao"] = (
            float(estado_frentes[banca].get("prejuizo_acumulado", 0.0)) > 0
        )
        if estado_frentes[banca]["em_recuperacao"]:
            recuperacoes_em_curso.add(banca)
        else:
            recuperacoes_em_curso.discard(banca)
        log.info("OPERACAO CONCILIADA | banca=%s | primeira_ordem=%s | resultado_liquido_operacao=%.2f | resultado_liquido_banca=%.2f | proxima_entrada_brl=%.2f | lucro_ciclo_stop_win=%.2f | stop_win_banca_atingido=%s",
                 banca, contexto["primeira_ordem"], contexto["resultado_centavos"] / 100,
                 estado_frentes[banca]["resultado_liquido"],
                 estado_frentes[banca]["entrada_proxima_brl"],
                 estado_frentes[banca]["lucro_ciclo_stop_win_brl"],
                 stop_win_banca_atingido)
        resultado_gestao = snapshot_gestao_global()
    if stop_win_banca_atingido:
        log.info("STOP WIN INDIVIDUAL | banca=%s | alvo=R$ %.2f | entrada_reiniciada=R$ %.2f | continua=true",
                 banca, STOP_WIN_BANCA_BRL, ENTRADA_BASE_BRL)
        telegram(f"🏁 STOP WIN | {banca} atingiu R$ {STOP_WIN_BANCA_BRL:.2f} líquidos. Ciclo reiniciado com entrada de R$ {ENTRADA_BASE_BRL:.2f}; a banca continua operando.")
    return resultado_gestao


def liberar_banca(banca, ativo):
    with estado_lock:
        dados = estado_frentes[banca]
        if banca in operacoes_ativas or dados["envio_indeterminado"] or any(o["banca"] == banca for o in ordens_pendentes.values()):
            return False
        dados.update(ocupada=False, ativo=None, direcao=None, score=None, timeframe=None,
                     expiracao=None, order_id=None, ciclo_em_execucao=False,
                     pair_id=None, entrada_compartilhada_total_brl=entrada_compartilhada_total_brl)
        if not any(item["ocupada"] and item["ativo"] == ativo for item in estado_frentes.values()):
            ativos_em_uso.discard(ativo)
        atualizar_modo_recuperacao_locked()
        return True


def aguardar_resultado_confirmado(order_id):
    """Timeout não encerra a posição; reconcilia sempre o mesmo identificador."""
    while True:
        try:
            resultado, lucro = aguardar_resultado(order_id)
            if resultado in ("win", "loss", "draw"):
                # Valida antes de entregar o resultado ao ciclo.
                valor = em_centavos(lucro)
                if ((resultado == "win" and valor > 0) or
                        (resultado == "loss" and valor < 0) or
                        (resultado == "draw" and valor == 0)):
                    return resultado, valor / 100
        except Exception as erro:
            log.warning("RESULTADO PENDENTE | order_id=%s | motivo=%s | reconciliando_mesma_ordem=true", order_id, type(erro).__name__)
        log.warning("ORDEM SEM RESULTADO CONFIRMADO | order_id=%s | banca e ativo mantidos reservados; outras bancas podem executar sinais normais", order_id)
        time.sleep(5)



def ciclo(banca, ativo, direcao, score, timeframe_analise, expiracao, filtro=None):
    """Executa uma sequência digital com gales progressivos, limitada pelo saldo disponível."""
    ativo = str(ativo).strip().upper()
    with estado_lock:
        dados = estado_frentes[banca]
        if not dados["ocupada"] or dados["ativo"] != ativo or dados["ciclo_em_execucao"]:
            return
        dados["ciclo_em_execucao"] = True
        pair_id = dados.get("pair_id")
    try:
        ok, order_id, contexto = enviar_ordem_gerida(banca, ativo, direcao, expiracao)
        if ok is None:
            ok, order_id, contexto = aguardar_confirmacao_envio_gerido(banca)
        if not ok:
            return

        gales = int(contexto.get("gales", GALES_INICIAIS))
        log.info(
            "GESTAO | banca=%s | operação=%s | entrada_base=R$ %.2f | gales_na_sequencia=%s | "
            "multiplicador=x%.1f | conta=PRACTICE",
            banca, contexto["numero"], float(contexto["entrada_brl"]),
            gales, float(contexto.get("multiplicador", multiplicador_por_banca(banca))),
        )
        with estado_lock:
            estado_frentes[banca]["ultimo_sinal"] = {
                "ativo": ativo,
                "direcao": direcao,
                "score": score,
                "timeframe": timeframe_analise,
                "expiracao": expiracao,
                "ciclo": contexto["numero"],
                "posicao": 0,
                "assertividade_banca": contexto["assertividade_banca"],
                "entrada": contexto["entrada"],
                "gales": gales,
                "gale_atual": 0,
                "direcao_base": direcao,
                "direcao_entrada": direcao,
                "multiplicador": float(contexto.get("multiplicador", multiplicador_por_banca(banca))),
                "recuperacao": float(contexto.get("prejuizo_alocado", 0.0)) > 0,
                "prejuizo_antes": float(contexto.get("prejuizo_alocado", 0.0)),
                "filtro": filtro,
                "assertividade_filtro": score,
                "data": datetime.now(timezone.utc).isoformat(),
            }
        telegram(
            "📊 NOVA OPERAÇÃO | Baskaraido Trader PRO\n"
            f"🏦 {banca}\n💱 {ativo}\n🎯 {direcao.upper()}\n"
            f"📈 Análise M{timeframe_analise} / Digital M{expiracao}\n"
            f"🔥 Filtro: {filtro or 'N/A'} | acerto observado: {score}%\n"
            f"💵 Entrada inicial: R$ {contexto['entrada_brl']:.2f}\n"
            f"🔄 Gales nesta sequência: {gales} | multiplicador 2x\n"
            "🔀 Cada banca acompanha um sinal diferente.\n"
            f"📌 Entrada-base R$ 10; sem recuperação.\n"
            "🛑 Sem stop win e sem stop loss.\n"
            "⏳ Aguardar o vencimento do contrato. IQ Option PRACTICE"
        )

        nivel = 0
        while True:
            direcao_entrada = direcao_banca_no_nivel(banca, direcao, nivel)
            if nivel > 0:
                ok, order_id, _ = enviar_ordem_gerida(
                    banca, ativo, direcao_entrada, expiracao, nivel
                )
                if ok is None:
                    ok, order_id, _ = aguardar_confirmacao_envio_gerido(banca)
                if not ok:
                    log.warning(
                        "SEQUENCIA INTERROMPIDA | banca=%s | ativo=%s | gale=G%s | motivo=%s",
                        banca, ativo, nivel, order_id,
                    )
                    return
                with estado_lock:
                    estado_frentes[banca]["direcao"] = direcao_entrada
                    ultimo = estado_frentes[banca].get("ultimo_sinal")
                    if isinstance(ultimo, dict):
                        ultimo["direcao_entrada"] = direcao_entrada

            resultado, lucro = aguardar_resultado_confirmado(order_id)
            if not registrar_resultado_ordem(order_id, resultado, lucro):
                return
            log.info(
                "RESULTADO %s | banca=%s | ativo=%s | order_id=%s | M%s | gale=G%s | lucro=%.2f | conta=PRACTICE",
                resultado.upper(), banca, ativo, order_id, timeframe_analise,
                nivel, lucro,
            )
            if resultado == "loss" and nivel < gales:
                time.sleep(1)
                nivel += 1
                continue

            with estado_lock:
                resultado_sinal_centavos = operacoes_ativas[banca]["resultado_centavos"]
                liquido = resultado_sinal_centavos / 100
            resultado_sinal = (
                "win" if resultado_sinal_centavos > 0 else
                "loss" if resultado_sinal_centavos < 0 else
                "draw"
            )
            atualizar_progressao_gale(banca, gales, resultado_sinal, nivel)
            registrar_resultado_entrada_compartilhada(
                pair_id, banca, resultado_sinal_centavos
            )
            finalizar_operacao_global(banca)
            estado = estado_frentes[banca]["gale_progression_level"]
            telegram(
                f"🤖 IQ Option PRACTICE | {'✅ WIN' if resultado_sinal == 'win' else '❌ LOSS' if resultado_sinal == 'loss' else '➖ EMPATE'}\n"
                f"🏦 {banca} | {ativo}\n"
                f"⏱ M{timeframe_analise} / Digital M{expiracao}\n"
                f"💵 Resultado líquido da sequência: R$ {liquido:.2f}\n"
                f"🔢 Próxima entrada: R$ {obter_entrada_base_brl(banca=banca):.2f} | {gales_configurados_banca_locked(banca)} gale(s) x{multiplicador_por_banca(banca):.0f}\n"
                f"📊 Total: {stats['wins']} WIN / {stats['losses']} LOSS\n"
                f"💰 Saldo IQ Option PRACTICE: {texto_saldo()}"
            )
            return
    finally:
        with estado_lock:
            contexto_final = operacoes_ativas.get(banca)
            resultado_final_centavos = (
                int(contexto_final.get("resultado_centavos", 0))
                if contexto_final is not None else None
            )
        finalizar_operacao_global(banca)
        with estado_lock:
            ainda_ativa = banca in operacoes_ativas
        if pair_id and not ainda_ativa:
            registrar_resultado_entrada_compartilhada(
                pair_id, banca, resultado_final_centavos
            )
        liberar_banca(banca, ativo)


# ============================================================
# RESERVAR BANCA
# ============================================================


def reservar_bancas_sinais(ativo, candidatos, timeframe, expiracao):
    """Atribui um sinal a uma banca livre, com estado e entrada independentes."""
    global entrada_compartilhada_total_brl, entrada_base_atual_brl
    ativo = str(ativo).strip().upper()
    candidatos_validos = []
    filtros_usados = set()
    for candidato in candidatos or []:
        if not isinstance(candidato, dict):
            continue
        direcao = str(candidato.get("direcao", "")).strip().lower()
        filtro = candidato.get("filtro")
        if direcao not in {"call", "put"} or filtro not in FILTROS_NOMES or filtro in filtros_usados:
            continue
        filtros_usados.add(filtro)
        candidatos_validos.append(dict(candidato))
    candidatos_validos.sort(
        key=lambda item: (-float(item.get("assertividade_filtro", 0)), item["filtro"])
    )
    if not ativo or not candidatos_validos:
        return {}
    try:
        saldo_conta = float(obter_saldo_atual())
        if not math.isfinite(saldo_conta) or saldo_conta < 0:
            raise ValueError("saldo inválido")
        minimo_conta = converter_brl_para_conta(ENTRADA_MINIMA, api)
    except Exception:
        log.info("SINAL ADIADO | motivo=saldo_ou_conversao_indisponivel")
        return {}

    banca = None
    candidato = candidatos_validos[0]
    bloqueio_pre_stop = False
    perda_atual_centavos = 0
    entrada_brl = ENTRADA_BASE_BRL
    stake_conta = minimo_conta
    with estado_lock:
        if pre_stop_loss_pendente is not None or ativo in ativos_em_uso:
            return {}
        bancas_livres = [
            nome for nome in BANCAS_SINAL if not _banca_ocupada_locked(nome)
        ]
        if not bancas_livres:
            return {}
        comprometido = sum(float(v) for v in reservas_pendentes.values())
        disponivel = max(0.0, saldo_conta - comprometido)
        perda_atual_centavos = prejuizo_global_conta_centavos_locked()
        for banca_candidata in bancas_livres:
            entrada_candidata_brl = entrada_por_banca_brl_locked(banca_candidata)
            try:
                stake_candidato = converter_brl_para_conta(entrada_candidata_brl, api)
            except Exception:
                log.info(
                    "SINAL ADIADO | motivo=conversao_entrada_indisponivel | banca=%s",
                    banca_candidata,
                )
                continue
            if pre_stop_loss_atingido(
                perda_atual_centavos / 100, stake_candidato, saldo_conta
            ):
                banca = banca_candidata
                entrada_brl = entrada_candidata_brl
                stake_conta = stake_candidato
                bloqueio_pre_stop = True
                break
            if stake_candidato + 1e-9 < minimo_conta:
                continue
            if stake_candidato > disponivel + 1e-9:
                log.warning(
                    "SINAL ADIADO | motivo=saldo_insuficiente | banca=%s | "
                    "entrada_brl=%.2f | disponivel_conta=%.2f",
                    banca_candidata, entrada_candidata_brl, disponivel,
                )
                continue
            banca = banca_candidata
            entrada_brl = entrada_candidata_brl
            stake_conta = stake_candidato
            break
        if banca is None:
            log.warning(
                "SINAL ADIADO | motivo=nenhuma_banca_cabe_no_saldo | "
                "saldo=%.2f | comprometido=%.2f | bancas_livres=%s",
                saldo_conta, comprometido, len(bancas_livres),
            )
            return {}
        if not bloqueio_pre_stop:
            pair_id = f"{time.monotonic_ns()}:{ativo}:{banca}"
            entrada_compartilhada_total_brl = entrada_brl
            entrada_base_atual_brl = entrada_brl
            pares_compartilhados[pair_id] = {
                "membros": [banca],
                "entrada_total_brl": entrada_brl,
                "entradas_por_banca": {banca: entrada_brl},
                "prejuizo_por_banca": {
                    banca: float(estado_frentes[banca].get("prejuizo_acumulado", 0.0))
                },
                "modo": "sinal_independente",
                "filtro_por_banca": {banca: candidato.get("filtro")},
                "resultados": {},
                "pre_stop_reiniciar": False,
            }
            estado_frentes[banca].update(
                ocupada=True,
                ativo=ativo,
                direcao=candidato["direcao"],
                score=candidato["score"],
                filtro=candidato.get("filtro"),
                timeframe=timeframe,
                expiracao=expiracao,
                pair_id=pair_id,
                entrada_compartilhada_total_brl=entrada_brl,
                entrada_atual=stake_conta,
                recuperacao_pendente=float(estado_frentes[banca].get("prejuizo_acumulado", 0.0)),
                em_recuperacao=float(estado_frentes[banca].get("prejuizo_acumulado", 0.0)) > 0,
            )
            reservas_pendentes[banca] = stake_conta
            ativos_em_uso.add(ativo)
            log.info(
                "BANCA RESERVADA | banca=%s | ativo=%s | entrada_brl=%.2f | gales_fixos=%s | stop_loss=%.0f%%",
                banca, ativo, entrada_brl, GALES_FIXOS, PRE_STOP_LOSS_PERCENTUAL * 100,
            )
    if bloqueio_pre_stop:
        log.warning(
            "SINAL BLOQUEADO | banca=%s | motivo=pre_stop_loss | perda_atual=%.2f | entrada=%.2f",
            banca, perda_atual_centavos / 100, stake_conta,
        )
        processar_pre_stop_loss(banca, ativo)
        return {}
    return {banca: candidato}


def disparar_sinais_bancas(ativo, candidatos, timeframe, expiracao):
    """Envia um único sinal para uma banca livre; outras usam outros ativos."""
    reservas = reservar_bancas_sinais(ativo, candidatos, timeframe, expiracao)
    if not reservas:
        return False
    threads_iniciadas = []
    for banca, candidato in reservas.items():
        direcao = candidato["direcao"]
        score = candidato["score"]
        filtro = candidato.get("filtro")
        try:
            thread = threading.Thread(
                target=ciclo,
                args=(banca, ativo, direcao, score, timeframe, expiracao),
                kwargs={"filtro": filtro},
                daemon=True,
                name=f"operacao-{banca}-{ativo}-M{timeframe}",
            )
            thread.start()
            threads_iniciadas.append(banca)
        except Exception as erro:
            log.error("SINAL SEM THREAD | banca=%s | tipo=%s", banca, type(erro).__name__)
            with estado_lock:
                pair_id = estado_frentes[banca]["pair_id"]
            registrar_resultado_entrada_compartilhada(pair_id, banca, None)
            liberar_banca(banca, ativo)
    filtros = ",".join(candidato.get("filtro", "N/A") for candidato in reservas.values())
    log.info(
        "SINAL OPERADO | filtros=%s | ativo=%s | banca=%s | "
        "entrada_brl=%.2f | gales=%s x%.1f | deficit_recuperacao=%.2f",
        filtros, ativo, ",".join(threads_iniciadas) or "nenhuma",
        entrada_compartilhada_total_brl, GALES_POR_CICLO, MULTIPLICADOR_GALE,
        saldo_negativo_sessao_brl_locked(),
    )
    return len(threads_iniciadas) == len(reservas)


def disparar_sinal(ativo, direcao, score, timeframe, expiracao, filtro=None):
    """Compatibilidade: dispara um candidato, respeitando a faixa atual de bancas."""
    if filtro is None:
        filtro = "TENDENCIA_EMA"
    candidato = {
        "direcao": direcao,
        "score": score,
        "filtro": filtro,
        "assertividade_filtro": float(score),
    }
    return disparar_sinais_bancas(ativo, [candidato], timeframe, expiracao)

# Ranking Digital M1. Cotações ausentes ou antigas nunca entram no ranking.
TOP_PAYOUT_ATIVOS = 3
PAYOUT_RANK_REFRESH_SECONDS = 10.0
PAYOUT_RANK_MAX_AGE_SECONDS = 45.0
_payout_rank_lock = threading.Lock()
_payout_rank_thread = None
_payout_rank_snapshot = (0.0, ())


def selecionar_top_payouts(cotacoes):
    """Ordena payouts líquidos válidos; desempata pelo símbolo."""
    validos = {}
    for ativo, payout in cotacoes:
        if not isinstance(ativo, str) or not ativo or isinstance(payout, bool):
            continue
        try:
            valor = float(payout)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(valor) and valor > 0:
            validos[ativo] = valor
    return tuple(sorted(validos.items(), key=lambda item: (-item[1], item[0]))[:TOP_PAYOUT_ATIVOS])


def obter_top_payouts_digitais():
    with _payout_rank_lock:
        atualizado, ranking = _payout_rank_snapshot
    if not atualizado or time.monotonic() - atualizado > PAYOUT_RANK_MAX_AGE_SECONDS:
        return ()
    return ranking


def _atualizar_ranking_digital():
    global _payout_rank_snapshot

    def consultar(ativo):
        try:
            return ativo, obter_payout_digital(ativo, 1)
        except Exception:
            return ativo, None

    while True:
        inicio = time.monotonic()
        try:
            ativos = listar_ativos_otc() if api is not None else []
            # O pool limita a concorrência das consultas já limitadas pelo cliente.
            with ThreadPoolExecutor(max_workers=4) as pool:
                ranking = selecionar_top_payouts(pool.map(consultar, sorted(set(ativos))))
            with _payout_rank_lock:
                _payout_rank_snapshot = (inicio, ranking)
            log.info("TOP PAYOUT DIGITAL M1 | ativos=%s", ranking)
        except Exception as erro:
            with _payout_rank_lock:
                _payout_rank_snapshot = (0.0, ())
            log.warning("RANKING DIGITAL INDISPONIVEL | tipo=%s", type(erro).__name__)
        time.sleep(PAYOUT_RANK_REFRESH_SECONDS)


def iniciar_ranking_digital():
    global _payout_rank_thread
    with _payout_rank_lock:
        if _payout_rank_thread is None or not _payout_rank_thread.is_alive():
            _payout_rank_thread = threading.Thread(
                target=_atualizar_ranking_digital, name="ranking-digital-m1", daemon=True
            )
            _payout_rank_thread.start()


def agregar_candles_30s(candles_5s):
    """Agrupa seis candles completos e contíguos de 5s em candles de 30s."""
    agora = int(time.time())
    completos = []
    for candle in candles_5s or []:
        try:
            inicio = int(candle["from"])
            if inicio % 5 or inicio + 5 > agora:
                continue
            completos.append({
                "from": inicio,
                "open": float(candle["open"]),
                "close": float(candle["close"]),
                "max": float(candle["max"]),
                "min": float(candle["min"]),
            })
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    completos.sort(key=lambda item: item["from"])
    grupos = {}
    for candle in completos:
        inicio_30 = (candle["from"] // 30) * 30
        grupos.setdefault(inicio_30, []).append(candle)
    resultado = []
    for inicio, grupo in sorted(grupos.items()):
        grupo.sort(key=lambda item: item["from"])
        if len(grupo) != 6:
            continue
        if [item["from"] for item in grupo] != list(range(inicio, inicio + 30, 5)):
            continue
        resultado.append({
            "from": inicio,
            "open": grupo[0]["open"],
            "close": grupo[-1]["close"],
            "max": max(item["max"] for item in grupo),
            "min": min(item["min"] for item in grupo),
        })
    return resultado


def confirmar_indicadores_m1(direcao, candles_m1, inicio_terceira):
    """Confirma com indicadores calculados somente em velas M1 já fechadas."""
    if direcao not in ("call", "put"):
        return ()
    fechados = {}
    for candle in candles_m1 or ():
        try:
            inicio = int(candle["from"])
            fechamento = float(candle["close"])
            if inicio % 60 or inicio + 60 > inicio_terceira or not math.isfinite(fechamento):
                continue
            fechados[inicio] = fechamento
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if len(fechados) < 60:
        return ()
    horarios = sorted(fechados)[-60:]
    if any(b - a != 60 for a, b in zip(horarios, horarios[1:])):
        return ()
    closes = [fechados[t] for t in horarios]
    ema20, ema50 = ema(closes, 20), ema(closes, 50)
    valor_rsi, valor_macd = rsi(closes), macd(closes)
    confirmacoes = []
    if ema20 is not None and ema50 is not None:
        if (direcao == "call" and ema20 > ema50 and closes[-1] > ema20 or
                direcao == "put" and ema20 < ema50 and closes[-1] < ema20):
            confirmacoes.append("TENDENCIA_EMA")
    if valor_rsi is not None:
        if (direcao == "call" and 50 < valor_rsi <= 65 or
                direcao == "put" and 35 <= valor_rsi < 50):
            confirmacoes.append("MOMENTUM_RSI")
    if valor_macd is not None and (
            direcao == "call" and valor_macd > 0 or direcao == "put" and valor_macd < 0):
        confirmacoes.append("MACD_MOMENTO")
    return tuple(confirmacoes)


def registrar_sinal_digital(ativo, direcao, candle_inicio):
    """Encaminha apenas sinais dos ativos no ranking Digital M1 atual."""
    if ativo not in {simbolo for simbolo, _ in obter_top_payouts_digitais()}:
        log.info("SINAL DIGITAL DESCARTADO | ativo=%s | motivo=fora_top_payout", ativo)
        return False
    log.info(
        "SINAL DIGITAL CONFIRMADO | ativo=%s | direcao=%s | terceira_vela_30s=%s | "
        "contrato=M1 | conta=PRACTICE",
        ativo, direcao, candle_inicio,
    )
    if not (EXECUTAR_ORDENS and IQ_DIGITAL_EXECUTAR_ORDENS):
        log.info("SINAL DIGITAL SEM ORDEM | ativo=%s | motivo=chaves_de_execucao_desligadas", ativo)
        return False
    return disparar_sinal(
        ativo=ativo, direcao=direcao, score=100,
        timeframe=30, expiracao=1, filtro="TENDENCIA_EMA",
    )


def scanner_timeframe(timeframe):
    """Procura duas velas completas de 30s na mesma direção e sinaliza no início da terceira."""
    if int(timeframe) != 30:
        log.error("SCANNER DIGITAL RECUSADO | timeframe=%s | esperado=30s", timeframe)
        return
    log.info(
        "SCANNER DIGITAL INICIADO | base=5s | agregacao=30s | "
        "confirmacao=2_velas | contrato=M1 | conta=PRACTICE"
    )
    iniciar_ranking_digital()
    processados = set()
    while True:
        try:
            with scanner_threads_lock:
                scanner_atividade[timeframe] = time.monotonic()
            if not garantir_conexao():
                time.sleep(5)
                continue
            ativos_scanner = [ativo for ativo, _ in obter_top_payouts_digitais()]
            if not ativos_scanner:
                time.sleep(3)
                continue
            for ativo in ativos_scanner:
                with scanner_threads_lock:
                    scanner_atividade[timeframe] = time.monotonic()
                if ativo_digital_disponivel(ativo) is not True:
                    continue
                # Payout é consultado somente depois de um padrão confirmado,
                # dentro do executor; assim a varredura não perde o início da 3ª vela.
                candles_5s = obter_candles(ativo, 5, 180)
                candles_30s = agregar_candles_30s(candles_5s)
                if len(candles_30s) < 2:
                    continue
                agora = int(time.time())
                terceira_inicio = (agora // 30) * 30
                # O padrão continua válido durante a 3ª vela de 30s;
                # isso evita perder sinais enquanto o scanner percorre os ativos.
                if not (terceira_inicio <= agora < terceira_inicio + 30):
                    continue
                anteriores = [c for c in candles_30s if c["from"] < terceira_inicio]
                if len(anteriores) < 2:
                    continue
                primeira, segunda = anteriores[-2], anteriores[-1]
                if primeira["from"] + 30 != segunda["from"] or segunda["from"] + 30 != terceira_inicio:
                    continue
                direcao_1 = "call" if primeira["close"] > primeira["open"] else "put" if primeira["close"] < primeira["open"] else None
                direcao_2 = "call" if segunda["close"] > segunda["open"] else "put" if segunda["close"] < segunda["open"] else None
                if not direcao_1 or direcao_1 != direcao_2:
                    continue
                chave = (ativo, terceira_inicio)
                if chave in processados:
                    continue
                processados.add(chave)
                if len(processados) > 5000:
                    processados = set(sorted(processados, key=lambda item: item[1])[-2500:])
                # Os indicadores usam apenas M1 fechado antes da terceira vela.
                confirmacoes = confirmar_indicadores_m1(
                    direcao_1, obter_candles(ativo, 60, 100), terceira_inicio
                )
                if not confirmacoes:
                    log.info("SINAL 30S SEM CONFIRMACAO M1 | ativo=%s | direcao=%s",
                             ativo, direcao_1)
                    continue
                if int(time.time()) >= terceira_inicio + 30:
                    log.info("SINAL 30S EXPIRADO | ativo=%s", ativo)
                    continue
                log.info("SINAL 30S COM CONFIRMACAO M1 | ativo=%s | direcao=%s | filtros=%s",
                         ativo, direcao_1, confirmacoes)
                registrar_sinal_digital(ativo, direcao_1, terceira_inicio)
                time.sleep(0.05)
            time.sleep(0.15)
        except Exception as erro:
            log.error("SCANNER DIGITAL ERRO | tipo=%s", type(erro).__name__)
            time.sleep(3)


# ============================================================
# SUPERVISOR
# ============================================================

scanner_threads = {}
scanner_atividade = {}

scanner_threads_lock = (
    threading.RLock()
)


def iniciar_scanner(
    timeframe,
    atraso=0
):

    def alvo():

        if atraso:

            time.sleep(
                atraso
            )

        scanner_timeframe(
            timeframe
        )

    thread = threading.Thread(

        target=alvo,

        daemon=True,

        name=f"scanner-M{timeframe}"
    )

    thread.start()

    with scanner_threads_lock:

        scanner_threads[
            timeframe
        ] = thread
        scanner_atividade.setdefault(timeframe, time.monotonic())

    log.info(
        "SCANNER M%s CRIADO | %s",
        timeframe,
        thread.name
    )

    return thread


def supervisor():

    log.info(
        "SUPERVISOR V10 INICIADO"
    )

    ultimo_alerta = {}
    ultima_telemetria = None
    while True:

        try:
            instante = time.monotonic()
            if verificar_pre_stop_loss():
                time.sleep(1)
                continue
            if ultima_telemetria is None or instante - ultima_telemetria >= 60:
                with estado_lock:
                    log.info("ESTADO EXECUCAO | conta=PRACTICE | habilitada=%s | aceitas=%s | recusadas=%s | wins=%s | losses=%s | pendentes=%s | envios_indeterminados=%s | prejuizo_global=%.2f | recuperacoes_em_curso=%s",
                             bool(EXECUTAR_ORDENS and IQ_DIGITAL_EXECUTAR_ORDENS), stats["ordens_aceitas"], stats["ordens_recusadas"],
                             stats["wins"], stats["losses"], len(ordens_pendentes),
                             bool(envios_indeterminados), prejuizo_global_atual(),
                             sorted(recuperacoes_em_curso))
                ultima_telemetria = instante

            with scanner_threads_lock:

                snapshot = dict(
                    scanner_threads
                )
                atividade = dict(scanner_atividade)

            for timeframe in TIMEFRAMES:

                thread = snapshot.get(
                    timeframe
                )

                if (
                    thread is None
                    or not thread.is_alive()
                ):

                    log.error(
                        "SCANNER M%s PAROU | "
                        "REINICIANDO",
                        timeframe
                    )

                    iniciar_scanner(
                        timeframe,
                        0
                    )
                else:
                    agora = time.monotonic()
                    atraso = agora - atividade.get(timeframe, agora)
                    limite = max(120, INTERVALO_ANALISE * 3)
                    if atraso > limite and agora - ultimo_alerta.get(timeframe, 0) >= 60:
                        # Thread viva não é prova de progresso. Não cria outra
                        # varredura concorrente sobre a sessão ainda ocupada.
                        log.error("SCANNER SEM PROGRESSO | M%s | segundos=%.0f | thread_viva=true",
                                  timeframe, atraso)
                        ultimo_alerta[timeframe] = agora

            time.sleep(15)

        except Exception as e:

            log.error(
                "SUPERVISOR ERRO | %s",
                type(e).__name__
            )

            time.sleep(5)


# ============================================================
# WORKER
# ============================================================

def separar_contratos_vencidos(contratos, agora=None):
    """Filtra só linhas vencidas há mais que a margem de liquidação."""
    agora = int(time.time()) if agora is None else int(agora)
    limite = agora - PORTFOLIO_EXPIRY_GRACE_SECONDS
    ativos = []
    vencidos = []
    for contrato in contratos:
        expiry = contrato.get("expiry_time")
        if (isinstance(expiry, int) and not isinstance(expiry, bool)
                and expiry > 0 and expiry <= limite):
            vencidos.append(contrato)
        else:
            # Sem validade confirmada, a posição continua bloqueando o startup.
            ativos.append(contrato)
    return ativos, vencidos


def aguardar_portfolio_demo_sem_posicoes():
    """Espera contratos ainda válidos; ignora registros expirados após a margem."""
    ultimo_aviso = 0.0
    while True:
        if not garantir_practice():
            time.sleep(10)
            continue
        cliente = api
        estado, contratos = chamada_api_limitada(
            "startup_portfolio", cliente.get_portfolio, PRAZO_CONSULTA_API, cliente
        )
        if estado == "ok" and isinstance(contratos, list):
            contratos_ativos, contratos_vencidos = separar_contratos_vencidos(contratos)
            if not contratos_ativos:
                log.info("CARTEIRA PRACTICE SINCRONIZADA | contratos_ativos=0 | registros_vencidos_ignorados=%s | scanners_liberados=true",
                         len(contratos_vencidos))
                return True
            if time.monotonic() - ultimo_aviso >= 60:
                log.warning("AGUARDANDO CONTRATOS PRACTICE ABERTOS | ativos=%s | vencidos_ignorados=%s | tolerancia_vencimento_seg=%s | scanners_liberados=false",
                            len(contratos_ativos), len(contratos_vencidos),
                            PORTFOLIO_EXPIRY_GRACE_SECONDS)
                telegram("🧪 Baskaraido Trader PRO PRACTICE: aguardando "
                         f"{len(contratos_ativos)} contrato(s) ainda válido(s); "
                         f"{len(contratos_vencidos)} registro(s) vencido(s) ignorado(s).")
                ultimo_aviso = time.monotonic()
        else:
            if time.monotonic() - ultimo_aviso >= 60:
                log.error("CARTEIRA PRACTICE NAO SINCRONIZADA | estado=%s | scanners_liberados=false", estado)
                ultimo_aviso = time.monotonic()
        time.sleep(10)


def worker():
    """Inicializa exclusivamente a sessão IQ Option Digital em PRACTICE."""
    log.info(
        "WORKER DIGITAL PRACTICE INICIADO | uma_banca=true | candles=30s | "
        "contrato=M1 | entrada_base=R$2 | gale=loss+2_win-1 | max_gales=10 | "
        "execucao_habilitada=%s",
        bool(EXECUTAR_ORDENS and IQ_DIGITAL_EXECUTAR_ORDENS)
    )
    while not garantir_conexao():
        time.sleep(10)
    iniciar_scanner(30, 0)
    threading.Thread(
        target=supervisor,
        daemon=True,
        name="supervisor-digital",
    ).start()


# ============================================================
# STATUS WEB
# ============================================================

@app.route("/")
def home():

    saldo = None

    try:

        if conectado():

            with api_lock:

                saldo = (
                    api.get_balance()
                )

    except Exception:

        pass

    with estado_lock:

        frentes = {

            nome: {

                **dados,

                "assertividade": taxa_banca_real(nome),
                "gales_proximos": gales_configurados_banca_locked(nome),
                "gale_atual": dados.get("gale_atual", 0),
                "prejuizo_acumulado": dados["prejuizo_acumulado"],
                "pre_stop_loss_disparos": dados["pre_stop_loss_count"],
                "pre_stop_loss_ultima_perda": dados["pre_stop_loss_ultima_perda"],
                "recuperacao_pendente": dados["recuperacao_pendente"],
                "em_recuperacao": dados["em_recuperacao"],
            }

            for nome, dados
            in estado_frentes.items()
        }

        geral = {

            **stats,

            "assertividade":
                taxa_global_janela_real(),
            "wins_ciclo_assertividade": placar_global_janela_real()[0],
            "losses_ciclo_assertividade": placar_global_janela_real()[1],
            "sinais_encerrados_no_ciclo_assertividade": sinais_fechados_janela_global,
        }

        ativos_uso = sorted(
            ativos_em_uso
        )

        ativos_candles = sorted(
            ativos_validos
        )

    agora = agora_brasil()

    return jsonify({

        "versao":
            VERSAO,

        "status":
            "online",

        "iq_practice_conectada":
            bool(api is not None and conectado() and _confirmar_practice_sincrono(api)),

        "conta":
            "PRACTICE",

        "moeda": getattr(api, "currency", None),

        "saldo":
            saldo,

        "execucao":
            bool(EXECUTAR_ORDENS and IQ_DIGITAL_EXECUTAR_ORDENS),

        "score_min":
            SCORE_MIN,

        "diferenca_minima":
            DIFERENCA_MINIMA,

        "data_brasil":
            agora.strftime(
                "%d/%m/%Y %H:%M:%S"
            ),

        "dia_brasil":
            agora.day,

        "gestao": snapshot_gestao_global(),

        "mercado":
            "IQ OPTION DIGITAL",

        "timeframes": {"M30": "2 candles de 30s; entrada na 3ª; contrato Digital M1"},

        "distribuicao":
            (
                "Uma banca opera Digital M1 com duas velas de 30s na mesma direção; progressão LOSS +2 / WIN -1, até 10 gales x2: "
                + "; ".join(
                    f"{banca} = {' · '.join(f'M{tf}' for tf in TIMEFRAME_POR_BANCA[banca])}"
                    for banca in BANCAS
                )
            ),

        "estatisticas":
            geral,

        "bancas":
            frentes,

        "ativos_em_uso":
            ativos_uso,

        "ativos_com_candles":
            ativos_candles,

        "bloqueados":
            len(
                bloqueados
            ),
    })


# ============================================================
# PAINEL INSTALÁVEL - SOMENTE LEITURA / PRACTICE
# ============================================================

@app.route("/app")
def app_operacoes():
    resposta = app.send_static_file("operations.html")
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.route("/operations-sw.js")
def app_service_worker():
    resposta = app.send_static_file("operations-sw.js")
    resposta.headers["Service-Worker-Allowed"] = "/"
    resposta.headers["Cache-Control"] = "no-cache"
    return resposta


# ============================================================
# API DE MONITORAMENTO - SOMENTE LEITURA / PRACTICE
# Não habilita ordens e não expõe credenciais da IQ Option/Telegram.
# Token deve ser configurado em MONITOR_API_TOKEN no servidor.
# ============================================================

@app.route("/api/v1/monitor", methods=["GET"])
def monitor_practice():
    token = os.getenv("MONITOR_API_TOKEN", "").strip()
    supplied = request.headers.get("Authorization", "")
    if not token:
        return jsonify({"erro": "monitoramento_nao_configurado"}), 503
    if not hmac.compare_digest(supplied, "Bearer " + token):
        return jsonify({"erro": "nao_autorizado"}), 401

    with estado_lock:
        geral = {
            "wins": int(stats["wins"]),
            "losses": int(stats["losses"]),
            "assertividade": taxa_global_janela_real(),
            "wins_ciclo_assertividade": placar_global_janela_real()[0],
            "losses_ciclo_assertividade": placar_global_janela_real()[1],
            "sinais_encerrados_no_ciclo_assertividade": sinais_fechados_janela_global,
            "limite_reset_assertividade_global": 100,
            "reinicializacao_gales_por_contagem": False,
        }
        frentes = {
            nome: {
                "wins": int(dados.get("wins", 0)),
                "losses": int(dados.get("losses", 0)),
                "assertividade": taxa_banca_real(nome),
                "gales_proximos": gales_configurados_banca_locked(nome),
                "gale_atual": int(dados.get("gale_atual", 0)),
                "prejuizo_acumulado": float(dados.get("prejuizo_acumulado", 0.0)),
                "pre_stop_loss_disparos": int(dados.get("pre_stop_loss_count", 0)),
                "pre_stop_loss_ativo": bool(dados.get("pre_stop_loss_ativo", False)),
                "pre_stop_loss_ultima_perda": float(
                    dados.get("pre_stop_loss_ultima_perda", 0.0)
                ),
                "recuperacao_pendente": float(dados.get("recuperacao_pendente", 0.0)),
                "em_recuperacao": bool(dados.get("em_recuperacao", False)),
                "ocupada": bool(dados.get("ocupada", False)),
                "ativo": dados.get("ativo"),
                "direcao": dados.get("direcao"),
                "score": dados.get("score"),
                "timeframe": dados.get("timeframe"),
                "timeframe_operacao": list(TIMEFRAME_POR_BANCA.get(nome, ())),
                "expiracao": dados.get("expiracao"),
                "operacao": int(dados.get("ciclo_gestao", 0)),
                "entrada_atual": float(dados.get("entrada_atual", 0.0)),
                "gales": gales_configurados_banca_locked(nome),
                "entrada_proxima_brl": float(dados.get("entrada_proxima_brl", ENTRADA_BASE_BRL)),
                "lucro_ciclo_stop_win_brl": float(dados.get("lucro_ciclo_stop_win_brl", 0.0)),
                "stop_win_brl": None if STOP_WIN_BANCA_BRL <= 0 else STOP_WIN_BANCA_BRL,
                "resultado_liquido": float(dados.get("resultado_liquido", 0.0)),
                "ultimo_sinal": dados.get("ultimo_sinal"),
                # O robô não mantém saldo individual verificável por banca.
                "saldo": None,
            }
            for nome, dados in estado_frentes.items()
        }
        historico = [dict(item) for item in reversed(historico_operacoes)]
        resultado_liquido = resultado_global_centavos / 100
        saldo_demo = ultimo_saldo_demo
        moeda_demo = getattr(api, "currency", None) if api is not None else None
        saldo_inicial = saldo_inicial_demo

    return jsonify({
        "schema_version": 1,
        "conta": "PRACTICE",
        "modo": "somente_leitura",
        "ordens_habilitadas": bool(EXECUTAR_ORDENS),
        "origem": "robo_practice_memoria_volatil",
        "persistencia": "nao_persistido_reinicia_com_processo",
        "atualizado_em": agora_brasil().isoformat(),
        "saldo_demo": saldo_demo,
        "saldo_inicial_demo": saldo_inicial,
        "moeda": moeda_demo,
        "resultado_liquido_global": resultado_liquido,
        "historico_operacoes": historico,
        "estatisticas": geral,
        "gestao": snapshot_gestao_global(),
        "bancas": frentes,
    }), 200


# ============================================================
# HEALTH
# ============================================================

@app.route("/health")
def health():

    with estado_lock:
        estatisticas = dict(stats)
    with scanner_threads_lock:
        instante = time.monotonic()
        scanners = {str(tf): {"thread_viva": thread.is_alive(),
                             "segundos_sem_progresso": round(max(0, instante - scanner_atividade.get(tf, instante)), 1)}
                    for tf, thread in scanner_threads.items()}
    return jsonify({

        "status":
            "ok",

        "versao":
            VERSAO,

        "conta":
            "PRACTICE",

        "mercado":
            "BLITZ",

        **snapshot_gestao_global(),
        "estatisticas_ordens": estatisticas,
        "scanners": scanners,
        "persistencia": "memoria_volatil_reinicia_com_processo",

        "score_min":
            SCORE_MIN,

        "diferenca_minima":
            DIFERENCA_MINIMA,

        "execucao":
            bool(EXECUTAR_ORDENS and IQ_DIGITAL_EXECUTAR_ORDENS),

        "dia_brasil":
            agora_brasil().day,

        "timeframes": ["Digital M1 (sinal em candles de 30s, base de 5s)"],

        "bancas":
            QTD_BANCAS,
    }), 200


# ============================================================
# START
# ============================================================

entrada_inicial = (
    obter_entrada_base()
)

log.info(
    "==============================================="
)

log.info(
    VERSAO
)

log.info(
    "CONTA = PRACTICE"
)

log.info(
    "MERCADO = IQ OPTION DIGITAL"
)

log.info(
    "TIMEFRAME DE SINAL = candles de 30s (base de 5s) | CONTRATO = Digital M1"
)

log.info(
    "BANCAS = %s",
    QTD_BANCAS
)

log.info(
    "EXECUTAR_ORDENS = %s",
    EXECUTAR_ORDENS
)

log.info(
    "ESTRATEGIA DIGITAL | uma banca | candles 30s | duas velas na mesma direcao | contrato M1"
)

log.info(
    "GERENCIAMENTO | uma banca | entrada R$ 2 | loss=+2 gales | win=-1 gale | max=10 | recuperacao=100% | PRACTICE"
)

log.info(
    "FILTROS ADAPTATIVOS | nomes=%s | amostras_minimas=%s | acerto_minimo=%.0f%% | janela=%s",
    FILTROS_NOMES, FILTROS_MIN_AMOSTRAS, FILTROS_ACERTO_MINIMO * 100, FILTROS_JANELA
)

log.info(
    "DISTRIBUICAO = uma banca | um sinal por vez | contratos Digital M1"
)

log.info(
    "==============================================="
)


# ============================================================
# FLASK
# ============================================================

if __name__ == "__main__":

    iniciar_worker_em_processo_web()

    app.run(
        host="0.0.0.0",
        port=PORT
    )



