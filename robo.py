import os
import time
import math
import logging
import threading
import hmac
from collections import deque
import requests
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Flask, jsonify, request
from iq_option_client import IQOptionClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logging.getLogger("baskaraido-iq").setLevel(logging.INFO)

PAYOUT_MINIMO = 0.80
gestao_status = {"nivel": None, "pendente": None, "proxima_entrada": None}
ultimo_saldo_demo = None
ATIVOS = []
historico_operacoes = deque(maxlen=100)


VERSAO = "BASKARAIDO-PRACTICE-GALE-RECUPERACAO"


app = Flask(__name__)


log = logging.getLogger("baskaraido-iq")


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


IQ_EMAIL = os.getenv("IQ_EMAIL", "").strip()


IQ_PASSWORD = os.getenv("IQ_PASSWORD", "").strip()


TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()


CHAT_ID = os.getenv("CHAT_ID", "").strip()


EXECUTAR_ORDENS = env_bool(
    "EXECUTAR_ORDENS",
    False
)


TEMPO_BLOQUEIO = env_int(
    "TEMPO_BLOQUEIO",
    300,
    1
)


ENTRADA_MINIMA = 2.00


PORTFOLIO_EXPIRY_GRACE_SECONDS = 300


ENTRADA_BASE_BRL = 2.00


FUSO_BRASIL = ZoneInfo("America/Sao_Paulo")


def agora_brasil():
    return datetime.now(FUSO_BRASIL)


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


TIMEFRAMES = {1: {"segundos": 60, "expiracao": 1}}


api = None


connect_lock = threading.Lock()


estado_lock = threading.RLock()


bloqueados = {}


ativos_validos = set()


saldo_inicial_demo = None


ordens_pendentes = {}


ordens_liquidadas = set()


historico_operacoes = []  # últimos 100 sinais encerrados; volátil junto ao processo PRACTICE


stats = {"ordens_aceitas": 0, "ordens_recusadas": 0, "wins": 0, "losses": 0}


estado_frentes = {"GALE": {"ordens_aceitas": 0, "ordens_recusadas": 0}}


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


_chamadas_api_lock = threading.Lock()


_chamadas_api = {}


_cliente_conectando = None


_sessao_lock = threading.RLock()


PRAZO_CONSULTA_API = 5.0


PRAZO_CATALOGO_API = 45.0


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


def conectar():
    global api, ultimo_saldo_demo, saldo_inicial_demo, _cliente_conectando, ATIVOS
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
                log.error("CONEXAO IQ OPTION INDISPONIVEL | estado=%s", estado)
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

        moeda = nova.currency
        log.info("IQ OPTION CONECTADA | conta=PRACTICE confirmada | moeda=%s | ativos=%s | usd_brl=%.4f",
                 moeda, len(ativos), float(nova.usd_to_brl))
        return True
    except Exception as erro:
        log.error("ERRO CONEXAO IQ OPTION | tipo=%s", type(erro).__name__)
        return False
    finally:
        connect_lock.release()


def garantir_conexao():
    return conectado() or conectar()


def garantir_practice():
    return garantir_conexao() and _confirmar_practice(api)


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
                if inicio + segundos > agora:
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


def media(lista):

    if not lista:
        return 0

    return (
        sum(lista)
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


FILTROS_NOMES = ("TENDENCIA_EMA", "MOMENTUM_RSI", "MACD_MOMENTO")


FILTROS_MIN_AMOSTRAS = 20


FILTROS_JANELA = 100


FILTROS_ACERTO_MINIMO = 0.50


filtros_resultados = {nome: deque(maxlen=FILTROS_JANELA) for nome in FILTROS_NOMES}


filtros_pendentes = {}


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
        if envio["request_id"] in envio.get("request_ids_anteriores", ()):
            envio["falha_envio"] = True
            return None, "request_id_reutilizado_sem_confirmacao"
        respostas = envio["cliente"].api.digital_option_placed_id
        resposta = respostas.get(envio["request_id"])
        if resposta is None:
            return None, "aguardando_confirmacao_iq_option"
        ok, resultado = _normalizar_confirmacao(resposta)
    else:
        estado, resposta = chamada_api_limitada(envio["chave"], envio["funcao"],
                                               timeout=0, cliente=envio["cliente"])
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
                if banca in estado_frentes:
                    estado_frentes[banca]["ordens_aceitas"] += 1
            log.info("ORDEM ACEITA | banca=%s | ativo=%s | order_id=%s | conta=PRACTICE",
                     banca, envio["ativo"], resultado)
        else:
            with estado_lock:
                stats["ordens_recusadas"] += 1
                if banca in estado_frentes:
                    estado_frentes[banca]["ordens_recusadas"] += 1
            log.warning("ORDEM RECUSADA | banca=%s | ativo=%s | motivo=%s",
                        banca, envio["ativo"], resultado)
            bloquear(envio["ativo"], envio["expiracao"], resultado)
    return ok, resultado


def _preparar_envio_v2(cliente, ativo, valor, direcao, expiracao, profit_target=None):
    metodo = getattr(cliente, "buy_digital_spot_v2", None)
    if not callable(metodo):
        return None, "biblioteca_sem_buy_digital_spot_v2"
    # Use o adaptador, que revalida PRACTICE e serializa a única chamada de compra.
    return {
        "modo": "wrapper_v2",
        "funcao": lambda: metodo(ativo, valor, direcao, expiracao),
    }, None


def executar_ordem(banca, ativo, valor, direcao, expiracao, profit_target=None, referencia_gale=False):
    def recusar(motivo):
        log.warning("ORDEM NAO ENVIADA | banca=%s | ativo=%s | motivo=%s", banca, ativo, motivo)
        return False, motivo
    with _envios_digitais_lock:
        pendente = banca in _envios_digitais
    if pendente:
        return consultar_confirmacao_envio(banca)
    if not EXECUTAR_ORDENS:
        return recusar("EXECUTAR_ORDENS=false")
    try:
        ativo = str(ativo).strip().upper()
        direcao = str(direcao).strip().lower()
        valor = round(float(valor), 2)
        expiracao = int(expiracao)
    except (TypeError, ValueError, OverflowError):
        return recusar("parametros_invalidos")
    if not math.isfinite(valor):
        return recusar("valor_ou_saldo_invalido")
    if direcao not in ("call", "put"):
        return recusar("direcao_invalida")
    if expiracao not in {cfg["expiracao"] for cfg in TIMEFRAMES.values()}:
        return recusar("expiracao_digital_invalida")
    if esta_bloqueado(ativo, expiracao) and not referencia_gale:
        return recusar("ativo_bloqueado")
    if not garantir_practice():
        return recusar("sem_conexao")
    cliente = api
    estado, saldo = chamada_api_limitada("balance", lambda: _saldo_practice_sincrono(cliente),
                                         PRAZO_CONSULTA_API, cliente)
    try:
        saldo = float(saldo) if estado == "ok" and not isinstance(saldo, bool) else float("nan")
    except (TypeError, ValueError, OverflowError):
        saldo = float("nan")
    if not math.isfinite(saldo) or saldo < 0:
        return recusar("saldo_indisponivel")
    if valor > saldo or valor < converter_brl_para_conta(ENTRADA_MINIMA, cliente):
        return recusar("saldo_insuficiente")
    try:
        disponibilidade = ativo_digital_disponivel(ativo)
    except Exception as erro:
        log.warning("DISPONIBILIDADE DIGITAL INDISPONIVEL | tipo=%s", type(erro).__name__)
        return recusar("disponibilidade_digital_nao_confirmada")
    if disponibilidade is False:
        bloquear(ativo, expiracao, "instrumento digital fechado na IQ Option")
        return recusar("instrumento_digital_fechado")
    if disponibilidade is not True:
        return recusar("disponibilidade_digital_nao_confirmada")
    if referencia_gale:
        payout = None
        payout_log = "REFERENCIA_ANTERIOR"
    else:
        try:
            payout = obter_payout_digital(ativo, expiracao, direcao, valor)
        except Exception as erro:
            log.warning("PAYOUT DIGITAL INDISPONIVEL | tipo=%s", type(erro).__name__)
            payout = None
        payout_confirmado = (
            payout is not None and math.isfinite(float(payout)) and float(payout) > 0
        )
        if payout_confirmado:
            payout = float(payout)
            payout_log = "%.2f" % payout
        else:
            payout = None
            payout_log = "NAO_CONFIRMADO"
            log.warning(
                "PAYOUT AUSENTE IGNORADO | somente PRACTICE | banca=%s | ativo=%s | stake=%.2f",
                banca, ativo, valor
            )
    try:
        envio, motivo = _preparar_envio_v2(cliente, ativo, valor, direcao, expiracao, profit_target)
    except Exception as erro:
        log.warning("PREFLIGHT DIGITAL FALHOU | tipo=%s", type(erro).__name__)
        return recusar("instrumento_ou_sessao_invalido")
    if envio is None:
        return recusar(motivo)
    funcao_envio = envio["funcao"]
    def invocar_envio():
        log.info("ORDEM ENVIADA | banca=%s | ativo=%s | direcao=%s | expiracao=%s | valor=%.2f | payout=%s | conta=PRACTICE",
                 banca, ativo, direcao, expiracao, valor, payout_log)
        return funcao_envio()
    envio.update(cliente=cliente, ativo=ativo, expiracao=expiracao, chave="envio_v2:" + banca,
                 funcao=lambda: _enviar_na_sessao_practice(cliente, invocar_envio),
                 submitted_at=time.time(), valor=valor, direcao=direcao,
                 statement_attempt=0, statement_no_match_count=0)
    # Reconfirmar o modo após consultas e imediatamente antes da única chamada.
    if not garantir_practice():
        return recusar("practice_nao_confirmada_antes_do_envio")
    with _envios_digitais_lock:
        _envios_digitais[banca] = envio
    estado, resposta = chamada_api_limitada(envio["chave"], envio["funcao"],
                                           PRAZO_ENVIO_DIGITAL, envio["cliente"])
    if estado == "erro" and resposta == "_EnvioNaoRealizado":
        with _envios_digitais_lock:
            _envios_digitais.pop(banca, None)
        return recusar("practice_ou_sessao_alterada_antes_do_envio")
    if estado == "ok":
        if envio["modo"] == "raw_v2":
            if not isinstance(resposta, (str, int)) or isinstance(resposta, bool):
                envio["falha_envio"] = True
                return None, "request_id_nao_confirmado"
            envio["request_id"] = resposta
        else:
            # A consulta terminal compartilha o normalizador e o bookkeeping.
            envio["resposta_terminal"] = resposta
            ok, resultado = consultar_confirmacao_envio(banca)
            if ok is None:
                log.error("ORDEM INDETERMINADA | banca=%s | motivo=%s | nao_reenviar=sim", banca, resultado)
            return ok, resultado
        inicio = time.monotonic()
        while time.monotonic() - inicio < PRAZO_ENVIO_DIGITAL:
            ok, resultado = consultar_confirmacao_envio(banca)
            if ok is not None:
                return ok, resultado
            time.sleep(0.1)
    if estado in ("erro", "timeout"):
        # Timeout do wrapper também é ambíguo: a thread pode concluir o buy depois.
        envio["falha_envio"] = True
        envio["erro_envio"] = resposta if estado == "erro" else "Timeout"
    log.error("ORDEM INDETERMINADA | banca=%s | ativo=%s | estado=%s | nao_reenviar=sim",
              banca, ativo, estado)
    return None, "envio_v2_sem_confirmacao"


def _ler_resultado_digital(cliente, order_id):
    baixo = getattr(cliente, "api", None)
    if isinstance(getattr(baixo, "order_async", None), dict):
        dados = baixo.order_async.get(order_id, {}).get("position-changed", {}).get("msg")
        if not isinstance(dados, dict) or dados.get("status") != "closed":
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
    estado, resposta = chamada_api_limitada("resultado:" + str(order_id),
        lambda: cliente.check_win_digital_v2(order_id), PRAZO_CONSULTA_API, cliente)
    return resposta if estado == "ok" else (False, None)


def _resultado_pelo_historico(cliente, order_id):
    estado, linhas = chamada_api_limitada(
        "historico_resultado:" + str(order_id), lambda: cliente.get_statement(int(time.time()) - 1800),
        PRAZO_CONSULTA_API, cliente)
    if estado != "ok" or not isinstance(linhas, list):
        return None
    for linha in linhas:
        if str(linha.get("contract_id")) != str(order_id):
            continue
        if linha.get("position_status") not in ("closed", "expired"):
            continue
        try:
            bruto = linha.get("pnl_realized")
            if bruto is None:
                bruto = float(linha["close_profit"]) - float(linha["invest"])
            if isinstance(bruto, bool) or not math.isfinite(float(bruto)):
                continue
            return float(bruto)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return None


def aguardar_resultado(order_id):
    inicio = time.monotonic()
    ultima_consulta_historico = float("-inf")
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
            if not fechado and time.monotonic() - ultima_consulta_historico >= 15:
                ultima_consulta_historico = time.monotonic()
                historico = _resultado_pelo_historico(api, order_id)
                if historico is not None:
                    resposta = (True, historico)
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


def worker_gale_practice():
    from gestao_gale_practice import BASE, STOP_LOSS, entrada, atualizar, disponivel
    from decimal import Decimal
    global ultimo_saldo_demo

    try:
        partida = float(os.environ["GALE_SALDO_PARTIDA"])
        saldo_reinicio = float(os.environ["GALE_SALDO_REINICIO"])
        stop_loss = STOP_LOSS
        if (not math.isfinite(partida) or not math.isfinite(saldo_reinicio)
                or Decimal(str(partida)) <= stop_loss or saldo_reinicio <= 0):
            raise ValueError("partida_invalida")
        piso = Decimal(str(partida)) - stop_loss
    except (KeyError, TypeError, ValueError):
        log.error("GALE PARADO | referencia_invalida")
        return

    try:
        nivel = int(os.getenv("GALE_REINICIO_NIVEL", "2"))
        pendente = Decimal(os.getenv("GALE_REINICIO_PENDENTE", "0.00"))
        ativo_anterior = os.getenv("GALE_REINICIO_ATIVO", "").strip().upper()
        direcao_anterior = os.getenv("GALE_REINICIO_DIRECAO", "").strip().lower()
        reentrada = (ativo_anterior, direcao_anterior, 0.83, "referencia_anterior") if ativo_anterior else None
        if (nivel < 0 or not pendente.is_finite() or pendente < 0
                or (reentrada and direcao_anterior not in ("call", "put"))):
            raise ValueError("estado_invalido")
    except (ValueError, TypeError, ArithmeticError):
        log.error("GALE PARADO | estado_reinicio_invalido")
        return
    with estado_lock:
        gestao_status.update(nivel=nivel, pendente=float(pendente), proxima_entrada=float(entrada(pendente)))
    conferir_partida = True
    ultimo_minuto = None
    indice = 0
    while True:
        try:
            if not garantir_practice():
                time.sleep(10)
                continue
            cliente = api
            estado, bruto = chamada_api_limitada(
                "gale_saldo", lambda: _saldo_practice_sincrono(cliente),
                PRAZO_CONSULTA_API, cliente)
            if estado != "ok" or isinstance(bruto, bool):
                time.sleep(10)
                continue
            saldo = converter_conta_para_brl(float(bruto), cliente)
            with estado_lock:
                ultimo_saldo_demo = float(bruto)
            if not math.isfinite(saldo) or saldo < 0:
                time.sleep(10)
                continue
            if conferir_partida:
                if abs(saldo - saldo_reinicio) > 0.01:
                    log.error("GALE PARADO | reconciliacao_necessaria | saldo=%.2f | partida=%.2f", saldo, saldo_reinicio)
                    return
                conferir_partida = False
                log.info("GALE PARTIDA | saldo=%.2f | nivel=%s | base=2 | stop_loss=%s | piso=%s | conta=PRACTICE", saldo, nivel, stop_loss, piso)
            if not EXECUTAR_ORDENS:
                log.info("GALE PAUSADO | saldo=%.2f", saldo)
                time.sleep(60)
                continue
            if Decimal(str(saldo)) <= piso:
                log.info("GALE STOP LOSS | saldo=%.2f | piso=%s | limite=%s", saldo, piso, stop_loss)
                return
            minuto = int(time.time()) // 60
            if reentrada is None and minuto == ultimo_minuto:
                time.sleep(2)
                continue
            escolhido = reentrada
            if escolhido is not None and not ativo_digital_disponivel(escolhido[0]):
                log.info("GALE AGUARDANDO MESMO ATIVO | ativo=%s", escolhido[0])
                time.sleep(2)
                continue
            ativos = listar_ativos_otc() if escolhido is None else []
            for _ in range(len(ativos)):
                ativo = ativos[indice % len(ativos)]
                indice = (indice + 1) % len(ativos)
                if not ativo_digital_disponivel(ativo):
                    continue
                candles = obter_candles(ativo, 60, 100)
                sinal = analisar(candles, ativo=ativo, timeframe=1) if len(candles) >= 61 else None
                if not sinal or sinal.get("direcao") not in ("call", "put"):
                    continue
                direcao = sinal["direcao"]
                payout = obter_payout_digital(ativo, 1, direcao)
                origem = "iq_option"
                if payout is None:
                    payout = 0.83
                    origem = "estimado"
                if not PAYOUT_MINIMO <= payout <= 1:
                    continue
                escolhido = ativo, direcao, payout, origem
                break
            if escolhido is None:
                time.sleep(15)
                continue

            ativo, direcao, payout, origem = escolhido
            minuto = int(time.time()) // 60
            if reentrada is None and minuto == ultimo_minuto:
                continue
            valor_brl = entrada(pendente)
            estado, bruto = chamada_api_limitada(
                "gale_saldo_pre", lambda: _saldo_practice_sincrono(cliente),
                PRAZO_CONSULTA_API, cliente)
            if estado != "ok" or isinstance(bruto, bool):
                time.sleep(5)
                continue
            saldo = converter_conta_para_brl(float(bruto), cliente)
            if not math.isfinite(saldo):
                time.sleep(5)
                continue
            limite_disponivel = disponivel(saldo, partida)
            if valor_brl > limite_disponivel:
                log.info("GALE STOP LOSS | entrada=%s | disponivel_ate_stop=%s | saldo=%.2f | limite=%s",
                         valor_brl, limite_disponivel, saldo, stop_loss)
                return
            valor = converter_brl_para_conta(float(valor_brl), cliente)
            if Decimal(str(converter_conta_para_brl(valor, cliente))) > limite_disponivel:
                log.info("GALE STOP LOSS | entrada_convertida_acima_do_limite=true")
                return
            ultimo_minuto = minuto
            log.info("GALE RECUPERACAO ENTRADA | nivel=%s | valor=%s | pendente=%s | ativo=%s",
                     nivel, valor_brl, pendente, ativo)
            ok, identificador = executar_ordem("GALE", ativo, valor, direcao, 1, referencia_gale=reentrada is not None)
            if ok is None:
                log.error("GALE PARADO | envio_indeterminado | conciliacao_manual=true")
                return
            if not ok:
                time.sleep(2)
                continue
            telegram(f"🧪 PRACTICE | gale {nivel} | {ativo} {direcao} | R$ {valor_brl}")
            resultado, lucro = aguardar_resultado(identificador)
            if resultado not in ("win", "loss", "draw"):
                log.error("GALE PARADO | liquidacao_indeterminada | order_id=%s", identificador)
                return
            lucro_brl = converter_conta_para_brl(lucro, cliente)
            nivel, pendente = atualizar(nivel, pendente, resultado, lucro_brl)
            with estado_lock:
                gestao_status.update(nivel=nivel, pendente=float(pendente), proxima_entrada=float(entrada(pendente)))
            with estado_lock:
                stats["wins"] += int(resultado == "win")
                stats["losses"] += int(resultado == "loss")
                historico_operacoes.append({"ativo": ativo, "direcao": direcao, "resultado": resultado,
                    "resultado_liquido": float(lucro), "entrada": valor, "banca": "GALE",
                    "timeframe": 1, "expiracao": 1, "gales": 0, "multiplicador": 1,
                    "ultimo_nivel": 0, "operacao": nivel, "data": agora_brasil().isoformat(),
                    "order_id": str(identificador)})
            reentrada = (ativo, direcao, payout, origem) if resultado == "loss" else None
            log.info("GALE RECUPERACAO RESULTADO | resultado=%s | lucro=%.2f | proximo_nivel=%s | pendente=%s",
                     resultado, lucro_brl, nivel, pendente)
            telegram(f"🧪 PRACTICE | {resultado.upper()} | R$ {lucro_brl:.2f} | próximo gale {nivel}")
        except Exception as erro:
            log.error("GALE PARADO | tipo=%s | verificar_carteira=true", type(erro).__name__)
            return


def worker():
    log.info("WORKER GALE PRACTICE INICIADO")
    while not conectar():
        time.sleep(10)
    aguardar_portfolio_demo_sem_posicoes()
    while True:
        confirmado = False
        for ativo in listar_ativos_otc():
            payout = obter_payout_digital(ativo, 1)
            if payout is not None and math.isfinite(float(payout)) and 0 < float(payout) <= 1:
                log.info("DIGITAL M1 CONFIRMADO | ativo=%s | payout=%.2f | somente_consulta=true", ativo, payout)
                confirmado = True
                break
        if confirmado:
            break
        log.warning("DIGITAL M1 NAO CONFIRMADO | ordens_bloqueadas=true | nova_consulta=30s")
        time.sleep(30)
    worker_gale_practice()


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



@app.route("/")
def home():
    with estado_lock:
        estado = dict(gestao_status)
        saldo = ultimo_saldo_demo
        contagem = dict(stats)
    return jsonify({"versao": VERSAO, "status": "online", "conta": "PRACTICE",
                    "mercado": "DIGITAL", "saldo": saldo, "execucao": EXECUTAR_ORDENS,
                    "gestao": {"bancas": 1, "stop_loss_brl": 400, "stop_win_brl": None, **estado},
                    "estatisticas": contagem})

@app.route("/api/v1/monitor", methods=["GET"])
def monitor_practice():
    token = os.getenv("MONITOR_API_TOKEN", "").strip()
    supplied = request.headers.get("Authorization", "")
    if not token:
        return jsonify({"erro": "monitoramento_nao_configurado"}), 503
    if not hmac.compare_digest(supplied, "Bearer " + token):
        return jsonify({"erro": "nao_autorizado"}), 401
    with estado_lock:
        estado = dict(gestao_status)
        contagem = dict(stats)
        saldo = ultimo_saldo_demo
        inicial = saldo_inicial_demo
        historico = list(reversed(historico_operacoes))
        moeda = getattr(api, "currency", None) if api is not None else None
    total = contagem["wins"] + contagem["losses"]
    contagem["assertividade"] = 100 * contagem["wins"] / total if total else None
    return jsonify({"schema_version": 1, "conta": "PRACTICE", "modo": "somente_leitura",
                    "ordens_habilitadas": bool(EXECUTAR_ORDENS),
                    "saldo_demo": saldo, "saldo_inicial_demo": inicial, "moeda": moeda,
                    "atualizado_em": agora_brasil().isoformat(),
                    "resultado_liquido_global": sum(x["resultado_liquido"] for x in historico),
                    "estatisticas": contagem, "historico_operacoes": historico,
                    "gestao": {"bancas": 1, "stop_loss_brl": 400, "stop_win_brl": None, **estado},
                    "bancas": {"GALE": {"wins": contagem["wins"], "losses": contagem["losses"],
                                      "assertividade": contagem["assertividade"],
                                      "resultado_liquido": sum(x["resultado_liquido"] for x in historico),
                                      "gales_proximos": estado["nivel"],
                                      "gale_atual": estado["nivel"],
                                      "entrada_proxima_brl": estado["proxima_entrada"],
                                      "recuperacao_pendente": estado["pendente"]}}})

@app.route("/health")
def health():
    return jsonify({"status": "ok", "versao": VERSAO, "conta": "PRACTICE",
                    "mercado": "DIGITAL", "ordens_habilitadas": bool(EXECUTAR_ORDENS)})

