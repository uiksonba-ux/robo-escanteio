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
        self._digital_profit_cache = None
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
                self._digital_m1_cache = {}
                self._digital_profit_cache = None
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

    def _rpc_digital(self, nome, versao, corpo):
        """Consulta somente dados de mercado, preservando o callback do SDK."""
        import json

        permitidos = {
            "digital-option-instruments.get-underlying-list",
            "digital-option-instruments.get-instruments",
            "trading-settings.get-trading-group-params",
        }
        if nome not in permitidos:
            raise ValueError("consulta_invalida")
        with self._lock:
            if not self.check_connect():
                return None
            api = self.api.api
            ws = api.websocket
            anterior = ws.on_message
            pedido = "baskaraido_" + str(time.monotonic_ns())
            recebido = threading.Event()
            resposta = {}

            esperado = {
                "digital-option-instruments.get-underlying-list": "underlying",
                "digital-option-instruments.get-instruments": "instruments",
                "trading-settings.get-trading-group-params": "spot_profits",
            }[nome]
            eventos = set()

            def receber(*args):
                try:
                    evento = json.loads(args[-1])
                    if isinstance(evento, dict):
                        nome_evento = evento.get("name")
                        relacionado = (str(evento.get("request_id")) == pedido
                                       or nome_evento == nome)
                        if relacionado:
                            if isinstance(nome_evento, str) and len(nome_evento) < 100 and all(
                                c.isalnum() or c in ".-_" for c in nome_evento
                            ):
                                eventos.add(nome_evento)
                            msg = evento.get("msg")
                            if isinstance(msg, dict):
                                payload = msg.get("result")
                                dados = payload if isinstance(payload, dict) else msg
                                if esperado in dados or msg.get("success") is False:
                                    resposta["msg"] = dados
                                    recebido.set()
                except (TypeError, ValueError, IndexError):
                    pass
                return anterior(args[-1])

            ws.on_message = receber
            try:
                api.send_websocket_request("sendMessage", {
                    "name": nome, "version": versao, "body": corpo
                }, request_id=pedido)
                if not recebido.wait(6.0):
                    log.warning("CONSULTA DIGITAL SEM DADOS | consulta=%s | eventos=%s", nome, sorted(eventos))
                    return None
                msg = resposta.get("msg")
                if not isinstance(msg, dict) or msg.get("success") is False:
                    log.warning("CONSULTA DIGITAL RECUSADA | consulta=%s", nome)
                    return None
                resultado = msg.get("result")
                return resultado if isinstance(resultado, dict) else msg
            finally:
                ws.on_message = anterior

    def get_active_symbols(self, refresh=False):
        """Catálogo Digital real e sessões abertas, com os IDs da corretora."""
        with self._lock:
            if not refresh and self._symbols_cache and time.monotonic() - self._symbols_cache_at < 30:
                return dict(self._symbols_cache)
            dados = self._rpc_digital(
                "digital-option-instruments.get-underlying-list", "3.0",
                {"filter_suspended": True})
            linhas = dados.get("underlying") if isinstance(dados, dict) else None
            if not isinstance(linhas, list):
                log.warning("CATALOGO FORMATO | tipo=%s | campos=%s",
                            type(dados).__name__,
                            sorted(str(k) for k in dados) if isinstance(dados, dict) else [])
                raise IQOptionError("DigitalCatalogFormat")
            log.info("CATALOGO ESTRUTURA | linhas=%s | exemplo_campos=%s | agenda_tipo=%s",
                     len(linhas),
                     sorted(str(k) for k in linhas[0]) if linhas and isinstance(linhas[0], dict) else [],
                     type(linhas[0].get("schedule")).__name__ if linhas and isinstance(linhas[0], dict) else "ausente")
            symbols = {}
            agora = time.time()
            for item in linhas:
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("underlying") or "").strip().upper()
                if not self._is_currency_pair(symbol) or symbol.endswith("-OP"):
                    continue
                try:
                    ativo_id = int(item["active_id"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if ativo_id <= 0:
                    continue
                aberto = False
                for janela in item.get("schedule") or []:
                    try:
                        inicio, fim = ((janela["open"], janela["close"]) if isinstance(janela, dict)
                                       else (janela[0], janela[1]))
                        if float(inicio) <= agora < float(fim):
                            aberto = True
                            break
                    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
                        continue
                if aberto:
                    OP_code.ACTIVES[symbol] = ativo_id
                    symbols[symbol] = {"market": "digital", "active_id": ativo_id}
            if not symbols:
                amostra = next((x for x in linhas if isinstance(x, dict) and x.get("schedule")), {})
                agenda = amostra.get("schedule") or []
                primeira = agenda[0] if isinstance(agenda, list) and agenda else None
                log.warning("CATALOGO SEM ABERTOS | linhas=%s | agenda_tipo=%s | janela_tipo=%s | janela_campos=%s",
                            len(linhas), type(agenda).__name__, type(primeira).__name__,
                            sorted(str(k) for k in primeira) if isinstance(primeira, dict) else [])
                raise IQOptionError("DigitalCatalogNoOpenSymbols")
            self._symbols_cache = symbols
            self._symbols_cache_at = time.monotonic()
            log.info("CATALOGO DIGITAL ABERTO | ativos=%s", len(symbols))
            return dict(symbols)

    def is_symbol_tradeable(self, symbol):
        return str(symbol or "").strip().upper() in self.get_active_symbols()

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

    def confirmar_digital_m1(self, symbol):
        """Confirma o instrumento Spot da duração M1 na resposta da corretora."""
        from iqoptionapi.expiration import get_expiration_time

        symbol = str(symbol or "").strip().upper()
        info = self.get_active_symbols().get(symbol)
        if not info:
            return False
        with self._lock:
            cache = getattr(self, "_digital_m1_cache", {})
            registro = cache.get(symbol)
            if registro and time.monotonic() < registro[0]:
                return registro[1]
            dados = self._rpc_digital("digital-option-instruments.get-instruments", "3.0", {
                "instrument_type": "digital-option", "asset_id": info["active_id"]
            })
            instrumentos = dados.get("instruments") if isinstance(dados, dict) else None
            agora = int(self.api.api.timesync.server_timestamp)
            expiracao, _ = get_expiration_time(agora, 1)
            confirmado = False
            for instrumento in instrumentos if isinstance(instrumentos, list) else []:
                if not isinstance(instrumento, dict):
                    continue
                try:
                    periodo = int(instrumento.get("period", 0))
                    fim = int(instrumento.get("expiration", 0))
                    if fim > 100_000_000_000:
                        fim //= 1000
                except (TypeError, ValueError, OverflowError):
                    continue
                # O SDK envia a expiração calculada por get_expiration_time.
                if periodo != 60 or fim != expiracao:
                    continue
                direcoes = set()
                for linha in instrumento.get("data") or []:
                    if not isinstance(linha, dict) or linha.get("strike") != "SPT":
                        continue
                    direcao = str(linha.get("direction") or "").lower()
                    identificador = linha.get("symbol")
                    if direcao in ("call", "put") and isinstance(identificador, str) and (
                        "SPT" in identificador and "T1M" in identificador
                    ):
                        direcoes.add(direcao)
                    for lado in ("call", "put"):
                        item = linha.get(lado)
                        if isinstance(item, dict) and isinstance(item.get("symbol"), str) and (
                            "SPT" in item["symbol"] and "T1M" in item["symbol"]
                        ):
                            direcoes.add(lado)
                if direcoes == {"call", "put"}:
                    confirmado = True
                    break
            cache[symbol] = (time.monotonic() + (5 if confirmado else 15), confirmado)
            self._digital_m1_cache = cache
            if not confirmado and symbol == "AUDCAD-OTC":
                resumo = []
                for inst in (instrumentos or [])[:12]:
                    if not isinstance(inst, dict):
                        continue
                    linhas = inst.get("data") or []
                    exemplo = next((x for x in linhas if isinstance(x, dict) and x.get("strike") == "SPT"), {})
                    resumo.append({
                        "periodo": inst.get("period"), "delta": (
                            int(inst["expiration"]) - agora if str(inst.get("expiration", "")).isdigit() else None),
                        "campos": sorted(str(k) for k in exemplo),
                        "lados": {d: {"tipo": type(exemplo.get(d)).__name__,
                                      "spt": "SPT" in str((exemplo.get(d) or {}).get("symbol", "")),
                                      "m1": "T1M" in str((exemplo.get(d) or {}).get("symbol", ""))}
                                  for d in ("call", "put") if isinstance(exemplo.get(d, {}), dict)}
                    })
                log.warning("DIGITAL M1 ESTRUTURA | ativo=%s | exp_sdk_delta=%s | resumo=%s",
                            symbol, expiracao - agora, resumo)
            return confirmado

    def get_digital_payout(self, symbol, duration, direction=None, amount=None):
        del direction, amount
        if int(duration) != 1:
            return None
        symbol = str(symbol or "").strip().upper()
        info = self.get_active_symbols().get(symbol)
        if not info:
            return None
        with self._lock:
            cache = getattr(self, "_digital_profit_cache", None)
            if not cache or time.monotonic() >= cache[0]:
                dados = self._rpc_digital("trading-settings.get-trading-group-params", "2.0",
                                          {"instrument_type": "digital-option"})
                linhas = dados.get("spot_profits") if isinstance(dados, dict) else None
                valores = {}
                for linha in linhas if isinstance(linhas, list) else []:
                    if not isinstance(linha, dict):
                        continue
                    try:
                        ativo_id, lucro = int(linha["active_id"]), float(linha["profit"])
                    except (KeyError, TypeError, ValueError, OverflowError):
                        continue
                    if math.isfinite(lucro) and 0 < lucro <= 100:
                        valores[ativo_id] = lucro / 100 if lucro > 1 else lucro
                cache = (time.monotonic() + 30, valores)
                self._digital_profit_cache = cache
            return cache[1].get(info["active_id"])

    def is_contract_available(self, symbol, contract_type, duration):
        return (str(contract_type).upper() in ("CALL", "PUT")
                and int(duration) == 1 and self.confirmar_digital_m1(symbol))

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
