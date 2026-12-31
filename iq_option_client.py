"""IQ Option PRACTICE adapter used by the existing Baskaraido management engine.

This wrapper exposes the small interface robo.py needs and refuses to switch to
REAL. IQ Option's community API is unofficial; keep this adapter isolated.
"""
import logging
import math
import threading
import time
from datetime import datetime, timedelta

import requests
from iqoptionapi.stable_api import IQ_Option
import iqoptionapi.constants as OP_code

log = logging.getLogger("baskaraido-iq")

PAYOUT_SUBSCRIPTION_REFRESH_SECONDS = 30.0
PAYOUT_QUOTE_WAIT_SECONDS = 4.0


class IQOptionError(RuntimeError):
    """Broker/adapter failure with a sanitized, stable diagnostic code."""

    def __init__(self, code):
        self.code = str(code)
        super().__init__(self.code)


# Fiat currency codes used to recognize FX pairs without accepting crypto symbols
# such as BTCUSD as currency pairs.
_FIAT_CODES = frozenset({
    "AED", "ARS", "AUD", "BRL", "CAD", "CHF", "CLP", "CNY", "CNH",
    "COP", "CZK", "DKK", "EGP", "EUR", "GBP", "HKD", "HUF", "IDR",
    "ILS", "INR", "JPY", "KRW", "MXN", "MYR", "NOK", "NZD", "PHP",
    "PLN", "QAR", "RON", "RUB", "SAR", "SEK", "SGD", "THB", "TRY",
    "TWD", "UAH", "USD", "VND", "ZAR",
})


class IQOptionClient:
    @staticmethod
    def _is_currency_pair(symbol):
        normalized = str(symbol or "").upper()
        if normalized.endswith("-OTC"):
            normalized = normalized[:-4]
        elif normalized.endswith("-OP"):
            normalized = normalized[:-3]
        return (
            len(normalized) == 6
            and normalized[:3] in _FIAT_CODES
            and normalized[3:] in _FIAT_CODES
            and normalized[:3] != normalized[3:]
        )

    def __init__(self, email, password, *, base_stake_amount=2.0):
        self.email = str(email or "").strip()
        self.password = str(password or "").strip()
        self.base_stake = float(base_stake_amount)
        self.base_stake_currency = "BRL"
        self.currency = "BRL"
        self.api = None
        self._connected = False
        self._lock = threading.RLock()
        self._trade_lock = threading.Lock()
        self._statement_lock = threading.Lock()
        self._symbols_cache = {}
        self._digital_m1_cache = {}
        self._symbols_cache_at = 0.0
        self._payout_subscriptions = {}
        self.usd_to_brl = None
        if not self.email or not self.password:
            raise ValueError("Configure IQ_EMAIL e IQ_PASSWORD")
        if not math.isfinite(self.base_stake) or self.base_stake < 2.0:
            raise ValueError("A entrada-base PRACTICE da IQ deve ser de pelo menos R$ 2,00")

    def connect(self):
        with self._lock:
            try:
                client = IQ_Option(self.email, self.password)
                result = client.connect()
                ok = bool(result[0]) if isinstance(result, (tuple, list)) else bool(result)
                if not ok:
                    reason = result[1] if isinstance(result, (tuple, list)) and len(result) > 1 else None
                    reason_text = str(reason or "").strip().lower()
                    if "2fa" in reason_text or "two factor" in reason_text:
                        code = "TwoFactorRequired"
                    elif "captcha" in reason_text:
                        code = "CaptchaRequired"
                    elif "password" in reason_text or "credential" in reason_text:
                        code = "CredentialsRejected"
                    else:
                        code = "LoginFailed"
                    raise IQOptionError(code)
                client.change_balance("PRACTICE")
                if not client.check_connect():
                    raise IQOptionError("PracticeConnectionFailed")
                self.api = client
                self._connected = True
                self._payout_subscriptions.clear()
                self._symbols_cache = {}
                self._symbols_cache_at = 0.0
                self.usd_to_brl = self._read_usd_to_brl()
                return True, "PRACTICE"
            except IQOptionError:
                self.api = None
                self._connected = False
                raise
            except Exception as exc:
                self.api = None
                self._connected = False
                # Keep upstream messages out of logs; only expose a stable error class.
                raise IQOptionError(type(exc).__name__) from None

    def close(self):
        with self._lock:
            self._connected = False
            client, self.api = self.api, None
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def check_connect(self):
        # This SDK check reads local websocket state. Keep it lock-free so a
        # slow quote/candle request cannot make other scanners start reconnects.
        try:
            return bool(self._connected and self.api is not None and self.api.check_connect())
        except Exception:
            return False

    def get_balance_mode(self):
        # Confirm the broker's selected balance, not just our local intent.
        with self._lock:
            if not self.check_connect():
                return "DISCONNECTED"
            try:
                mode = self.api.get_balance_mode()
            except Exception:
                return "UNKNOWN"
        return mode if mode in ("PRACTICE", "REAL", "TOURNAMENT") else "UNKNOWN"

    def change_balance(self, mode):
        if str(mode).upper() != "PRACTICE":
            raise IQOptionError("PracticeOnly")
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            self.api.change_balance("PRACTICE")
            return True

    def get_balance(self):
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            amount = float(self.api.get_balance())
        if not math.isfinite(amount) or amount < 0:
            raise IQOptionError("InvalidBalance")
        return amount

    def get_portfolio(self):
        """Read open digital positions for the startup safety gate."""
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            result = self.api.get_positions("digital-option")

        if isinstance(result, (tuple, list)):
            if len(result) < 2 or result[0] is not True:
                raise IQOptionError("PortfolioUnavailable")
            positions = result[1]
        else:
            positions = result

        if isinstance(positions, dict):
            positions = positions.get("positions")
        if not isinstance(positions, list):
            raise IQOptionError("PortfolioUnavailable")

        portfolio = []
        for position in positions:
            if not isinstance(position, dict):
                portfolio.append({})
                continue
            expiry = None
            for key in ("expiry_time", "expiration_time", "expiration", "exp"):
                value = position.get(key)
                try:
                    candidate = int(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                if candidate > 0:
                    expiry = candidate // 1000 if candidate > 10_000_000_000 else candidate
                    break
            portfolio.append({"expiry_time": expiry} if expiry is not None else {})
        return portfolio

    def get_statement(self, since):
        """Return digital purchases in the normalized shape used for safe reconciliation."""
        try:
            inicio = max(0, int(float(since)))
        except (TypeError, ValueError, OverflowError):
            raise IQOptionError("InvalidStatementStart") from None

        with self._statement_lock:
            with self._lock:
                if not self.check_connect() or self.api is None:
                    raise IQOptionError("Disconnected")
                broker = self.api
                history_api = getattr(broker, "api", None)
                request = getattr(history_api, "get_position_history_v2", None)
                if not callable(request):
                    raise IQOptionError("StatementUnavailable")
                try:
                    history_api.position_history_v2 = None
                    request("digital-option", 100, 0, inicio, 0)
                except Exception as exc:
                    raise IQOptionError(type(exc).__name__) from None

            # The SDK's convenience method waits without a deadline. Read its
            # asynchronous response directly so a stalled history request cannot
            # hold the broker session lock indefinitely.
            deadline = time.monotonic() + 4.0
            response = None
            while time.monotonic() < deadline:
                if self.api is not broker:
                    raise IQOptionError("ConnectionChanged")
                response = getattr(history_api, "position_history_v2", None)
                if response is not None:
                    break
                time.sleep(0.05)
            if not isinstance(response, dict) or response.get("status") != 2000:
                raise IQOptionError("StatementUnavailable")

        message = response.get("msg")
        positions = message.get("positions") if isinstance(message, dict) else None
        if not isinstance(positions, list):
            raise IQOptionError("StatementUnavailable")

        purchases = []
        for position in positions:
            if not isinstance(position, dict):
                continue
            event = position.get("raw_event")
            if not isinstance(event, dict):
                continue
            symbol = str(
                event.get("instrument_underlying")
                or position.get("instrument_underlying")
                or ""
            ).strip().upper()
            direction = str(
                event.get("instrument_dir")
                or event.get("direction")
                or position.get("direction")
                or ""
            ).strip().upper()
            if not symbol or direction not in ("CALL", "PUT"):
                continue
            try:
                instante = float(
                    position.get("open_time")
                    or event.get("open_time_millisecond")
                    or event.get("open_time")
                )
                if instante > 10_000_000_000:
                    instante /= 1000
                amount_raw = event.get("buy_amount")
                if amount_raw is None:
                    amount_raw = position.get("invest")
                amount = abs(float(amount_raw))
            except (TypeError, ValueError, OverflowError):
                continue
            if (not math.isfinite(instante) or not math.isfinite(amount)
                    or amount <= 0 or instante < inicio - 5):
                continue

            order_ids = event.get("order_ids") or position.get("order_ids")
            if isinstance(order_ids, (str, int)) and not isinstance(order_ids, bool):
                order_ids = [order_ids]
            if not isinstance(order_ids, list):
                continue
            for order_id in order_ids:
                if isinstance(order_id, bool):
                    continue
                try:
                    normalized_id = int(order_id)
                except (TypeError, ValueError, OverflowError):
                    continue
                if normalized_id <= 0:
                    continue
                purchases.append({
                    "action_type": "buy",
                    "app_id": "",
                    "transaction_time": instante,
                    "amount": amount,
                    "shortcode": f"{direction}_{symbol}_{normalized_id}",
                    "contract_id": normalized_id,
                    "position_status": str(position.get("status") or event.get("status") or "").lower(),
                    "pnl_realized": position.get("pnl_realized", event.get("pnl_realized")),
                    "close_profit": position.get("close_profit", event.get("close_profit")),
                    "invest": position.get("invest", event.get("buy_amount")),
                })
        return purchases

    @staticmethod
    def _read_usd_to_brl():
        """Read the latest BCB PTAX sell quote with one bounded request."""
        hoje = datetime.now().date()
        data_inicial = (hoje - timedelta(days=14)).strftime("%m-%d-%Y")
        data_final = hoje.strftime("%m-%d-%Y")
        url = (
            "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
            "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
        )
        try:
            response = requests.get(
                url,
                params={
                    "@dataInicial": "'" + data_inicial + "'",
                    "@dataFinalCotacao": "'" + data_final + "'",
                    "$top": "20",
                    "$orderby": "dataHoraCotacao desc",
                    "$format": "json",
                },
                timeout=(2, 4),
            )
            response.raise_for_status()
            rows = response.json().get("value", [])
            for row in rows if isinstance(rows, list) else []:
                try:
                    rate = float(row["cotacaoVenda"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(rate) and rate > 0:
                    return rate
        except Exception:
            pass

        # Fallback reference-rate provider when the BCB PTAX endpoint is
        # unreachable from the hosting region. The USD 100 pre-stop remains
        # fail-closed if neither source returns a valid quote.
        try:
            response = requests.get(
                "https://api.frankfurter.dev/v2/rate/usd/brl",
                timeout=(2, 4),
            )
            response.raise_for_status()
            rate = float(response.json().get("rate"))
            if math.isfinite(rate) and rate > 0:
                return rate
        except Exception:
            pass
        raise IQOptionError("UsdBrlRateUnavailable")

    def _consultar_catalogo_digital(self):
        """Obtém o catálogo Digital e suas sessões pelo canal da corretora."""
        with self._lock:
            api = self.api.api
            api.underlying_list_data = None
            request_id = "baskaraido_" + str(time.monotonic_ns())
            with self._diagnostico_strike("CATALOGO", request_id) as respostas:
                api.send_websocket_request("sendMessage", {
                    "name": "get-underlying-list", "version": "2.0",
                    "body": {"type": "digital-option"}
                }, request_id=request_id)
                limite = time.monotonic() + 7
                while time.monotonic() < limite:
                    dados = api.underlying_list_data
                    if isinstance(dados, dict) and isinstance(dados.get("underlying"), list):
                        return dados["underlying"]
                    for evento in respostas:
                        msg = evento.get("msg")
                        if isinstance(msg, dict):
                            if isinstance(msg.get("underlying"), list):
                                return msg["underlying"]
                            resultado = msg.get("result")
                            if isinstance(resultado, dict) and isinstance(resultado.get("underlying"), list):
                                return resultado["underlying"]
                            if msg.get("success") is False:
                                return None
                    time.sleep(0.1)
            return None

    def get_active_symbols(self, refresh=False):
        """Return currency-pair candidates from the current IQ Option catalog.

        Binary/turbo names are used only as currency-pair candidates. Digital M1
        availability is independently confirmed by the live payout probe before trading.
        Keep the library’s canonical symbol and ID for Digital orders.
        """
        now = time.monotonic()
        # Tradeability checks run on the scanner path. The upstream get_all_init()
        # can block indefinitely, so never refresh the full catalog synchronously
        # just because this five-minute cache expired. Refresh explicitly during
        # startup/reconnect (refresh=True), then use that session snapshot.
        if not refresh and self._symbols_cache:
            return dict(self._symbols_cache)
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            try:
                init_info = self.api.get_all_init()
            except Exception:
                raise IQOptionError("DigitalCatalogUnavailable") from None
            result = init_info.get("result") if isinstance(init_info, dict) else None
            if not isinstance(result, dict):
                raise IQOptionError("DigitalCatalogUnavailable")

            log.info("CATALOGO IQ CAMPOS | mercados=%s", sorted(str(k) for k in result))
            symbols = {}
            try:
                catalogo = self._consultar_catalogo_digital()
            except Exception as exc:
                log.warning("CATALOGO DIGITAL CONSULTA FALHOU | tipo=%s", type(exc).__name__)
                catalogo = None
            if catalogo:
                for item in catalogo:
                    if not isinstance(item, dict):
                        continue
                    symbol = str(item.get("underlying") or "").strip().upper()
                    if not self._is_currency_pair(symbol) or symbol not in OP_code.ACTIVES:
                        continue
                    for horario in item.get("schedule") or []:
                        try:
                            aberto = float(horario["open"]) < time.time() < float(horario["close"])
                        except (KeyError, TypeError, ValueError, OverflowError):
                            continue
                        if aberto:
                            symbols[symbol] = {"market": "digital", "candidate": True}
                            break
                log.info("CATALOGO DIGITAL CONSULTADO | candidatos_abertos=%s", len(symbols))
            for market in ("binary", "turbo"):
                market_data = result.get(market)
                actives = market_data.get("actives") if isinstance(market_data, dict) else None
                if not isinstance(actives, dict):
                    continue
                for raw_id, active in actives.items():
                    if not isinstance(active, dict):
                        continue
                    if active.get("enabled") is False or active.get("is_suspended") is True:
                        continue
                    raw_name = active.get("name")
                    if not isinstance(raw_name, str):
                        continue
                    symbol = raw_name.split(".", 1)[-1].strip().upper()
                    if symbol.endswith("-OP"):
                        symbol = symbol[:-3]
                    if not self._is_currency_pair(symbol) or symbol not in OP_code.ACTIVES:
                        continue
                    try:
                        active_id = int(raw_id)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if active_id <= 0:
                        continue
                    symbols[symbol] = {"market": "digital", "candidate": True}
        if not symbols:
            raise IQOptionError("DigitalCatalogUnavailable")
        self._symbols_cache = symbols
        self._symbols_cache_at = now
        return dict(symbols)

    def is_symbol_tradeable(self, symbol):
        return str(symbol or "").upper() in self.get_active_symbols()

    def get_candles(self, symbol, granularity, count, end):
        if granularity not in (60, 300, 900) or not 1 <= int(count) <= 500:
            raise IQOptionError("InvalidCandleRequest")
        if not self.is_symbol_tradeable(symbol):
            raise IQOptionError("InstrumentUnavailable")
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            rows = self.api.get_candles(symbol, int(granularity), int(count), int(end))
        return rows if isinstance(rows, list) else []

    @staticmethod
    def _diagnostico_strike(symbol, request_id):
        from contextlib import contextmanager
        import json

        @contextmanager
        def observar():
            respostas = []
            logger = logging.getLogger("iqoptionapi.ws.client")

            class RespostaCorrelacionada(logging.Filter):
                def filter(self, record):
                    try:
                        evento = json.loads(record.getMessage())
                        if isinstance(evento, dict) and str(evento.get("request_id")) == str(request_id):
                            respostas.append(evento)
                    except (TypeError, ValueError):
                        pass
                    return False

            filtro = RespostaCorrelacionada()
            nivel = logger.level
            logger.addFilter(filtro)
            logger.setLevel(logging.DEBUG)
            try:
                yield respostas
            finally:
                logger.setLevel(nivel)
                logger.removeFilter(filtro)
                if respostas:
                    evento = respostas[-1]
                    msg = evento.get("msg")
                    campos = sorted(k for k in msg if isinstance(k, str)) if isinstance(msg, dict) else []
                    status = msg.get("status") if isinstance(msg, dict) else None
                    codigo = msg.get("code") if isinstance(msg, dict) else None
                    codigo = codigo if isinstance(codigo, int) else "-"
                    razao = msg.get("reason") if isinstance(msg, dict) else None
                    palavras = str(razao or "").split()
                    razao_segura = " ".join(p for p in palavras[:12]
                        if len(p) <= 24 and p.replace("_", "").replace("-", "").isalnum())
                    sucesso = msg.get("success") if isinstance(msg, dict) else None
                    log.info("DIGITAL M1 RESPOSTA | ativo=%s | sucesso=%s | motivo=%s | campos=%s | status=%s | codigo=%s",
                             symbol, sucesso if isinstance(sucesso, bool) else "-", razao_segura or "-",
                             campos[:20], status if isinstance(status, int) else "-", codigo)
                else:
                    log.info("DIGITAL M1 SEM RESPOSTA CORRELACIONADA | ativo=%s", symbol)

        return observar()

    def confirmar_digital_m1(self, symbol):
        """Consulta strikes Digital M1 sem enviar ordens."""
        symbol = str(symbol or "").strip().upper()
        if not self.is_symbol_tradeable(symbol):
            return False
        with self._lock:
            if not self.check_connect():
                return False
            cache = self._digital_m1_cache.get(symbol)
            if cache and time.monotonic() < cache[0]:
                return cache[1]
            api = self.api.api
            try:
                request_id = (time.time_ns() // 1_000_000) % 1_000_000_000
                with self._diagnostico_strike(symbol, request_id) as respostas:
                    api.strike_list = None
                    canal = api.get_strike_list
                    expiracao = int(canal.get_digital_expiration_time(1)) * 1000
                    if symbol in ("EURUSD", "USDHKD-OTC"):
                        log.info("DIGITAL M1 EXPIRACAO | ativo=%s | segundos_ate_expiracao=%.1f",
                                 symbol, expiracao / 1000 - time.time())
                    api.send_websocket_request("sendMessage", {
                        "name": "get-strike-list",
                        "body": {"type": "digital-option", "underlying": symbol,
                                 "expiration": expiracao, "period": 60},
                        "version": "4.0"
                    }, request_id=request_id)
                    limite = time.monotonic() + 6.0
                    resposta = None
                    while time.monotonic() < limite:
                        resposta = api.strike_list
                        if isinstance(resposta, dict):
                            break
                        if respostas:
                            evento = respostas[-1]
                            msg = evento.get("msg")
                            if isinstance(msg, dict) and msg.get("success") is False:
                                resposta = evento
                                break
                            if isinstance(msg, dict) and isinstance(msg.get("strike"), list):
                                resposta = evento
                                break
                        time.sleep(0.1)
                msg = resposta.get("msg") if isinstance(resposta, dict) else None
                linhas = msg.get("strike") if isinstance(msg, dict) else None
                identificador = OP_code.ACTIVES.get(symbol)
                prefixos = ("do" + symbol, "do" + str(identificador) + "A")
                confirmado = False
                if isinstance(linhas, list):
                    for linha in linhas:
                        if not isinstance(linha, dict):
                            continue
                        ids = [str((linha.get(lado) or {}).get("id") or "")
                               for lado in ("call", "put") if isinstance(linha.get(lado), dict)]
                        if len(ids) == 2 and all(i.startswith(prefixos) and "T1M" in i for i in ids):
                            confirmado = True
                            break
                if not confirmado:
                    log.warning("DIGITAL M1 SEM STRIKE CONFIRMADO | ativo=%s | resposta=%s | campos=%s",
                                symbol, type(resposta).__name__,
                                ",".join(sorted(msg)) if isinstance(msg, dict) else "-")
                self._digital_m1_cache[symbol] = (time.monotonic() + (20 if confirmado else 60), confirmado)
                return confirmado
            except Exception as exc:
                log.warning("DIGITAL M1 CONSULTA FALHOU | ativo=%s | tipo=%s", symbol, type(exc).__name__)
                return False

    def get_digital_payout(self, symbol, duration, direction=None, amount=None):
        # Mantém compatibilidade com a interface do motor herdado; o payout
        # digital da IQ Option é independente de direção e valor da entrada.
        del direction, amount
        duration = int(duration)
        symbol = str(symbol or "").upper()
        if duration not in (1, 5, 15) or not self.is_symbol_tradeable(symbol):
            return None
        key = (symbol, duration)
        now = time.monotonic()
        with self._lock:
            if not self.check_connect():
                log.warning("PAYOUT DIGITAL SEM COTACAO | ativo=%s | M%s | motivo=desconectado",
                            symbol, duration)
                return None
            last_subscribed = self._payout_subscriptions.get(key)
            if (last_subscribed is None or
                    now - last_subscribed >= PAYOUT_SUBSCRIPTION_REFRESH_SECONDS):
                try:
                    self.api.subscribe_strike_list(symbol, duration)
                    self._payout_subscriptions[key] = now
                except Exception as exc:
                    log.warning("PAYOUT DIGITAL SEM COTACAO | ativo=%s | M%s | motivo=assinatura_falhou | erro=%s",
                                symbol, duration, type(exc).__name__)
                    return None

        # Never hold the session lock while waiting for the asynchronous quote.
        # This lets health checks and other scanners share the same connection.
        deadline = time.monotonic() + PAYOUT_QUOTE_WAIT_SECONDS
        ultimo_erro = None
        while time.monotonic() < deadline:
            with self._lock:
                if not self.check_connect():
                    log.warning("PAYOUT DIGITAL SEM COTACAO | ativo=%s | M%s | motivo=desconectado",
                                symbol, duration)
                    return None
                try:
                    raw = self.api.get_digital_current_profit(symbol, duration)
                except Exception as exc:
                    raw = None
                    ultimo_erro = type(exc).__name__
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                value = 0.0
            if math.isfinite(value) and value > 0:
                return value / 100.0 if value > 1 else value
            time.sleep(0.1)
        log.warning("PAYOUT DIGITAL SEM COTACAO | ativo=%s | M%s | motivo=tempo_esgotado | erro=%s",
                    symbol, duration, ultimo_erro or "sem_atualizacao")
        return None

    def is_contract_available(self, symbol, contract_type, duration):
        return (str(contract_type).upper() in ("CALL", "PUT")
                and int(duration) in (1, 5, 15)
                and self.is_symbol_tradeable(symbol))

    def buy_digital_spot_v2(self, symbol, amount, direction, duration):
        if str(direction).lower() not in ("call", "put"):
            raise IQOptionError("InvalidDirection")
        if not self.is_contract_available(symbol, "CALL", duration):
            raise IQOptionError("InstrumentUnavailable")
        amount = float(amount)
        if not math.isfinite(amount) or amount < 2.0:
            raise IQOptionError("MinimumStakeR$2")
        with self._trade_lock, self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            result = self.api.buy_digital_spot_v2(
                symbol, round(amount, 2), str(direction).lower(), int(duration)
            )
        if isinstance(result, (tuple, list)):
            if len(result) >= 2:
                return bool(result[0]), result[1]
            return bool(result[0]), None
        if isinstance(result, int) and not isinstance(result, bool):
            return result > 0, result
        return False, None

    def check_win_digital_v2(self, order_id):
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            return self.api.check_win_digital_v2(order_id)
