"""IQ Option PRACTICE adapter used by the existing Baskaraido management engine.

This wrapper exposes the small interface robo.py needs and refuses to switch to
REAL. IQ Option's community API is unofficial; keep this adapter isolated.
"""
import logging
import os
import math
import socket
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


_REDE_IQ_DIAGNOSTICO_FEITO = False
_REDE_IQ_DIAGNOSTICO_LOCK = threading.Lock()


def _diagnosticar_rede_iq():
    """Testa os hosts realmente usados pelo SDK oficial comunitário, uma vez por processo."""
    global _REDE_IQ_DIAGNOSTICO_FEITO
    with _REDE_IQ_DIAGNOSTICO_LOCK:
        if _REDE_IQ_DIAGNOSTICO_FEITO:
            return {}
        resultados = {}
        # IQ_Option conecta o WebSocket em iqoption.com e autentica por
        # HTTPS em auth.iqoption.com/api/v2/login. Não usa ws.iqoption.com
        # nem api.iqoption.com neste fluxo.
        for host in ("iqoption.com", "auth.iqoption.com"):
            inicio = time.monotonic()
            try:
                enderecos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                conectado = False
                ultimo_erro = "sem_endereco"
                tentativas = 0
                for familia, tipo, protocolo, _, endereco in enderecos[:4]:
                    tentativas += 1
                    try:
                        with socket.socket(familia, tipo, protocolo) as sock:
                            sock.settimeout(1.5)
                            sock.connect(endereco)
                        conectado = True
                        break
                    except Exception as erro:
                        ultimo_erro = type(erro).__name__
                resultados[host] = (conectado, None if conectado else ultimo_erro,
                                     tentativas, round(time.monotonic() - inicio, 2))
            except Exception as erro:
                resultados[host] = (False, type(erro).__name__, 0,
                                     round(time.monotonic() - inicio, 2))
            conectado, erro, tentativas, duracao = resultados[host]
            log.warning(
                "IQ DIGITAL REDE | host=%s | dns_tcp=%s | tentativas=%s | erro=%s | duracao_seg=%s",
                host, conectado, tentativas, erro or "nenhum", duracao
            )

        # Verifica primeiro a saída HTTPS geral e depois o endpoint da IQ.
        # Usa a configuração padrão do requests (proxy do ambiente, se houver)
        # e valida certificados TLS; nunca desativa a verificação SSL.
        for nome, url in (
            ("EGRESS", "https://www.google.com/generate_204"),
            ("AUTH", "https://auth.iqoption.com/api/v2/login"),
        ):
            try:
                resposta = requests.get(
                    url,
                    timeout=(4.0, 5.0),
                    allow_redirects=False,
                )
                log.info("IQ DIGITAL HTTPS | destino=%s | status=%s",
                         nome, resposta.status_code)
            except requests.exceptions.ConnectTimeout:
                log.warning("IQ DIGITAL HTTPS | destino=%s | falha=ConnectTimeout", nome)
            except requests.exceptions.SSLError:
                log.warning("IQ DIGITAL HTTPS | destino=%s | falha=SSLError", nome)
            except requests.exceptions.RequestException as erro:
                log.warning("IQ DIGITAL HTTPS | destino=%s | falha=%s",
                            nome, type(erro).__name__)
        _REDE_IQ_DIAGNOSTICO_FEITO = True
        return resultados



# Diagnóstico opcional de rede no boot, usado apenas em serviços de teste.
# Não exige credenciais e nunca envia ordens.
if os.getenv("IQ_NETWORK_DIAGNOSTIC_ON_START", "").strip().lower() in ("1", "true", "yes", "on"):
    _diagnosticar_rede_iq()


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
        self._symbols_cache_at = 0.0
        self._payout_subscriptions = {}
        # Keep one websocket subscription per symbol for the lifetime of this session.
        self._candle_streams = set()
        self.usd_to_brl = None
        if not self.email or not self.password:
            raise ValueError("Configure IQ_EMAIL e IQ_PASSWORD")
        if not math.isfinite(self.base_stake) or self.base_stake < 2.0:
            raise ValueError("A entrada-base PRACTICE da IQ deve ser de pelo menos R$ 2,00")

    def connect(self):
        with self._lock:
            try:
                _diagnosticar_rede_iq()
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
                self._candle_streams.clear()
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
            self._candle_streams.clear()
            self._payout_subscriptions.clear()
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

    def get_active_symbols(self, refresh=False):
        """Return currency-pair candidates from the current IQ Option catalog.

        The bundled ACTIVES dictionary is static and may contain stale names or
        IDs. Read the live binary/turbo catalog, which carries current names
        (including the current -op suffix) and IDs used to build digital orders.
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

            symbols = {}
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
                    if not self._is_currency_pair(symbol):
                        continue
                    try:
                        active_id = int(raw_id)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if active_id <= 0:
                        continue
                    OP_code.ACTIVES[symbol] = active_id
                    symbols[symbol] = {"market": "digital", "candidate": True}
        if not symbols:
            raise IQOptionError("DigitalCatalogUnavailable")
        self._symbols_cache = symbols
        self._symbols_cache_at = now
        return dict(symbols)

    def is_symbol_tradeable(self, symbol):
        return str(symbol or "").upper() in self.get_active_symbols()

    def get_candles(self, symbol, granularity, count, end):
        if int(granularity) == 5:
            if not 1 <= int(count) <= 500:
                raise IQOptionError("InvalidCandleRequest")
            self.start_realtime_candles(symbol, 5, max(120, int(count)))
            return self.get_realtime_candles(symbol, 5)
        if granularity not in (60, 300, 900) or not 1 <= int(count) <= 500:
            raise IQOptionError("InvalidCandleRequest")
        if not self.is_symbol_tradeable(symbol):
            raise IQOptionError("InstrumentUnavailable")
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            rows = self.api.get_candles(symbol, int(granularity), int(count), int(end))
        return rows if isinstance(rows, list) else []

    def start_realtime_candles(self, symbol, interval=5, maxdict=120):
        """Start the IQ websocket candle stream; no historical candle fallback."""
        if int(interval) != 5 or not 1 <= int(maxdict) <= 500:
            raise IQOptionError("InvalidRealtimeCandleRequest")
        symbol = str(symbol or "").upper()
        if not self.is_symbol_tradeable(symbol):
            raise IQOptionError("InstrumentUnavailable")
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            if symbol in self._candle_streams:
                return True
            starter = getattr(self.api, "start_candles_stream", None)
            if not callable(starter):
                raise IQOptionError("RealtimeCandleStreamUnavailable")
            try:
                starter(symbol, 5, int(maxdict))
            except Exception:
                raise IQOptionError("RealtimeCandleStreamStartFailed") from None
            self._candle_streams.add(symbol)
        return True

    def start_blitz_realtime_candles(self, symbol, active_id, interval=5, maxdict=120):
        """Start the 5s IQ websocket stream for a broker-confirmed Blitz asset.

        Unlike Digital/Turbo candles, Blitz symbols are validated against the
        Blitz catalog's opcode, not the Digital tradeability list.
        """
        if int(interval) != 5 or not 1 <= int(maxdict) <= 500:
            raise IQOptionError("InvalidRealtimeCandleRequest")
        symbol = str(symbol or "").upper()
        try:
            active_id = int(active_id)
        except (TypeError, ValueError, OverflowError):
            raise IQOptionError("InvalidBlitzActiveId") from None
        if not symbol or active_id <= 0:
            raise IQOptionError("InvalidBlitzActiveId")
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            if symbol in self._candle_streams:
                return True
            mapper = getattr(self.api, "get_all_ACTIVES_OPCODE", None)
            if not callable(mapper):
                raise IQOptionError("BlitzActiveMapUnavailable")
            try:
                mapping = mapper()
                mapped_id = mapping.get(symbol) if isinstance(mapping, dict) else None
                if mapped_id is None:
                    updater = getattr(self.api, "update_ACTIVES_OPCODE", None)
                    if callable(updater):
                        updater()
                        mapping = mapper()
                        mapped_id = mapping.get(symbol) if isinstance(mapping, dict) else None
                if mapped_id is None or int(mapped_id) != active_id:
                    # The Blitz catalog is the broker response of record.
                    # Refresh iqoptionapi's lookup for this confirmed asset,
                    # including replacing a stale static opcode when necessary.
                    actives = getattr(OP_code, "ACTIVES", None)
                    if isinstance(actives, dict):
                        actives[symbol] = active_id
                        mapping = mapper()
                        mapped_id = mapping.get(symbol) if isinstance(mapping, dict) else None
                if mapped_id is None or int(mapped_id) != active_id:
                    raise IQOptionError("BlitzActiveIdMismatch")
                starter = getattr(self.api, "start_candles_stream", None)
                if not callable(starter):
                    raise IQOptionError("RealtimeCandleStreamUnavailable")
                starter(symbol, 5, int(maxdict))
            except IQOptionError:
                raise
            except Exception:
                raise IQOptionError("RealtimeCandleStreamStartFailed") from None
            self._candle_streams.add(symbol)
        return True

    def get_realtime_candles(self, symbol, interval=5):
        """Return only the live 5-second stream maintained by iqoptionapi."""
        if int(interval) != 5:
            raise IQOptionError("InvalidRealtimeCandleRequest")
        symbol = str(symbol or "").upper()
        with self._lock:
            if not self.check_connect():
                raise IQOptionError("Disconnected")
            getter = getattr(self.api, "get_realtime_candles", None)
            if not callable(getter):
                raise IQOptionError("RealtimeCandleStreamUnavailable")
            raw = getter(symbol, 5)
        if not isinstance(raw, dict):
            return []
        candles = []
        for key, candle in raw.items():
            if not isinstance(candle, dict):
                continue
            try:
                opened = int(candle.get("from", key))
                candles.append({"from": opened, "open": float(candle["open"]),
                    "close": float(candle["close"]),
                    "max": float(candle.get("max", candle.get("high"))),
                    "min": float(candle.get("min", candle.get("low")))})
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
        return sorted(candles, key=lambda item: item["from"])

    def stop_realtime_candles(self, symbol, interval=5):
        if int(interval) != 5:
            raise IQOptionError("InvalidRealtimeCandleRequest")
        with self._lock:
            if not self.check_connect():
                return False
            symbol = str(symbol or "").upper()
            stopper = getattr(self.api, "stop_candles_stream", None)
            if not callable(stopper):
                return False
            try:
                stopper(symbol, 5)
            finally:
                self._candle_streams.discard(symbol)
        return True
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
