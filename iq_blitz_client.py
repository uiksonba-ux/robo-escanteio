"""Fail-closed adapter for IQ Option Blitz through cripsy-binary-api.

This adapter is deliberately separate from the legacy Digital/Turbo client.
It never switches accounts and never places an order unless explicitly enabled.
"""
import math
import os


class BlitzAdapterError(RuntimeError):
    pass


class IQBlitzAdapter:
    def __init__(self, client, *, allow_orders=False):
        self.client = client
        self.allow_orders = bool(allow_orders)
        self._assets_cache = []
        self._assets_cache_at = 0.0
        self._assets_cache_valid = False

    @classmethod
    def connect_practice(cls, email=None, password=None, *, allow_orders=False):
        email = (email if email is not None else os.getenv("IQ_EMAIL", "")).strip()
        password = password if password is not None else os.getenv("IQ_PASSWORD", "")
        if not email or not password:
            raise BlitzAdapterError("credenciais_iq_ausentes")
        try:
            from cripsy_binary_api import Client
        except ImportError as exc:
            raise BlitzAdapterError("dependencia_cripsy_ausente") from exc
        client = Client.connect_iqoption(email, password, practice=True)
        adapter = cls(client, allow_orders=allow_orders)
        try:
            adapter.assert_practice()
        except Exception:
            client.close()
            raise
        return adapter

    def assert_practice(self):
        if not self.client.is_connected():
            raise BlitzAdapterError("iq_desconectada")
        session = self.client.session()
        account_type = str(session.get("account_type", "")).lower()
        balance = self.client.balance()
        balance_type = str(balance.get("account_type", "")).lower()
        if account_type != "practice" or balance_type != "practice":
            raise BlitzAdapterError("conta_nao_confirmada_practice")
        amount = float(balance.get("amount", float("nan")))
        if not math.isfinite(amount) or amount < 0:
            raise BlitzAdapterError("saldo_practice_invalido")
        return balance

    def candles(self, symbol, interval=5, count=120):
        if int(interval) != 5 or not 3 <= int(count) <= 500:
            raise BlitzAdapterError("solicitacao_velas_5s_invalida")
        rows = self.client.candles(
            symbol=str(symbol).upper(), interval=5, count=int(count)
        )
        normalized = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            try:
                normalized.append({
                    "from": int(row["from"]),
                    "open": float(row["open"]),
                    "close": float(row["close"]),
                    "max": float(row.get("high", row.get("max"))),
                    "min": float(row.get("low", row.get("min"))),
                })
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return sorted(normalized, key=lambda item: item["from"])

    def blitz_assets(self, seconds=30, refresh=False):
        if int(seconds) != 30:
            raise BlitzAdapterError("duracao_nao_autorizada")
        now = __import__("time").monotonic()
        if (not refresh and self._assets_cache_valid
                and now - self._assets_cache_at < 5.0):
            return list(self._assets_cache)
        assets = self.client.assets()
        found = []
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            if str(asset.get("class", "")).lower() != "blitz":
                continue
            if str(asset.get("status", "")).lower() != "open":
                continue
            extras = asset.get("extras") or {}
            durations = extras.get("expiration_times_secs") or []
            if 30 not in [int(value) for value in durations if str(value).isdigit()]:
                continue
            payout = asset.get("payout_percent")
            try:
                payout = float(payout)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(payout) or payout <= 0:
                continue
            found.append(asset)
        self._assets_cache = found
        self._assets_cache_at = now
        self._assets_cache_valid = True
        return list(found)

    def get_blitz_asset(self, symbol, seconds=30):
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            raise BlitzAdapterError("ativo_blitz_invalido")
        asset = next(
            (item for item in self.blitz_assets(seconds)
             if str(item.get("symbol", "")).strip().upper() == symbol),
            None,
        )
        if asset is None:
            raise BlitzAdapterError("ativo_blitz_30s_indisponivel")
        try:
            opcode = int(asset["opcode"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise BlitzAdapterError("opcode_blitz_invalido") from None
        if opcode <= 0:
            raise BlitzAdapterError("opcode_blitz_invalido")
        return asset

    def preflight(self, symbol, amount, direction, seconds=30):
        balance = self.assert_practice()
        if int(seconds) != 30:
            raise BlitzAdapterError("duracao_nao_autorizada")
        if direction not in ("call", "put"):
            raise BlitzAdapterError("direcao_invalida")
        try:
            amount = float(amount)
        except (TypeError, ValueError, OverflowError):
            raise BlitzAdapterError("valor_invalido") from None
        if not math.isfinite(amount) or amount <= 0 or amount > float(balance["amount"]):
            raise BlitzAdapterError("saldo_ou_valor_invalido")
        asset = next((a for a in self.blitz_assets(seconds, refresh=True) if a.get("symbol") == symbol), None)
        if asset is None:
            raise BlitzAdapterError("ativo_blitz_30s_indisponivel")
        extras = asset.get("extras") or {}
        minimum = extras.get("min_amount")
        maximum = extras.get("max_amount")
        if minimum is not None and amount < float(minimum):
            raise BlitzAdapterError("entrada_abaixo_do_minimo_blitz")
        if maximum is not None and amount > float(maximum):
            raise BlitzAdapterError("entrada_acima_do_maximo_blitz")
        return asset

    def buy_blitz(self, symbol, amount, direction, seconds=30):
        if not self.allow_orders:
            raise BlitzAdapterError("envio_de_ordens_desabilitado")
        asset = self.preflight(symbol, amount, direction, seconds)
        order_id = self.client.buy_blitz(
            symbol=symbol,
            amount=float(amount),
            direction=direction,
            seconds=30,
            profit_percent=float(asset["payout_percent"]),
        )
        if not order_id:
            raise BlitzAdapterError("ordem_sem_identificador")
        return str(order_id)

    def wait_result(self, order_id, timeout_secs=90):
        result = self.client.wait_result(str(order_id), float(timeout_secs))
        if isinstance(result, dict):
            if "result" in result or "status" in result:
                status = str(result.get("status", result.get("result", ""))).strip().lower()
                raw_net = result.get("net")
                if status in ("equal", "draw"):
                    return {"status": "draw", "net": 0.0}
                try:
                    net = float(raw_net)
                except (TypeError, ValueError, OverflowError):
                    raise BlitzAdapterError("resultado_blitz_sem_valor_liquido") from None
                if not math.isfinite(net):
                    raise BlitzAdapterError("resultado_blitz_invalido")
                if status == "win" and net > 0:
                    return {"status": "win", "net": net}
                if status == "loss" and net < 0:
                    return {"status": "loss", "net": net}
                raise BlitzAdapterError("resultado_blitz_invalido")
            if len(result) != 1:
                raise BlitzAdapterError("resultado_blitz_invalido")
            kind, raw_value = next(iter(result.items()))
            normalized = str(kind).strip().lower()
            if normalized == "pending":
                raise BlitzAdapterError("resultado_blitz_pendente")
            if normalized == "equal":
                return {"status": "draw", "net": 0.0}
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError):
                raise BlitzAdapterError("resultado_blitz_invalido") from None
            if not math.isfinite(value) or value < 0:
                raise BlitzAdapterError("resultado_blitz_invalido")
            if normalized == "win" and value > 0:
                return {"status": "win", "net": value}
            if normalized == "loss" and value > 0:
                return {"status": "loss", "net": -value}
            raise BlitzAdapterError("resultado_blitz_invalido")
        normalized = str(result).strip().lower()
        if normalized in ("equal", "draw"):
            return {"status": "draw", "net": 0.0}
        if normalized == "pending":
            raise BlitzAdapterError("resultado_blitz_pendente")
        # A bare Win/Loss has no amount; never fabricate accounting data.
        raise BlitzAdapterError("resultado_blitz_sem_valor_liquido")

    def close(self):
        self.client.close()
