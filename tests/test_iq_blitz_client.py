import pytest

from iq_blitz_client import BlitzAdapterError, IQBlitzAdapter


class FakeClient:
    def __init__(self, *, account="Practice", balance=100.0, assets=None):
        self.account = account
        self.amount = balance
        self._assets = assets or []
        self.assets_calls = 0
        self.orders = []

    def is_connected(self):
        return True

    def session(self):
        return {"account_type": self.account}

    def balance(self):
        return {"account_type": self.account, "amount": self.amount}

    def assets(self):
        self.assets_calls += 1
        return self._assets

    def buy_blitz(self, **kwargs):
        self.orders.append(kwargs)
        return "order-123"

    def wait_result(self, order_id, timeout_secs):
        return {"Win": 1.7}

    def close(self):
        pass


def blitz_asset(**overrides):
    asset = {
        "symbol": "EURUSD-OTC",
        "opcode": 76,
        "class": "Blitz",
        "status": "Open",
        "payout_percent": 85.0,
        "extras": {
            "expiration_times_secs": [5, 10, 15, 30],
            "min_amount": 1.0,
            "max_amount": 100.0,
        },
    }
    asset.update(overrides)
    return asset


def test_only_practice_account_is_accepted():
    adapter = IQBlitzAdapter(FakeClient(account="Real"))
    with pytest.raises(BlitzAdapterError, match="practice"):
        adapter.assert_practice()


def test_catalog_filters_open_blitz_with_30_seconds():
    client = FakeClient(assets=[
        blitz_asset(),
        blitz_asset(symbol="CLOSED", status="Closed"),
        blitz_asset(symbol="NO30", extras={"expiration_times_secs": [5, 10]}),
        blitz_asset(symbol="DIGITAL", **{"class": "Digital"}),
    ])
    adapter = IQBlitzAdapter(client)
    assert [a["symbol"] for a in adapter.blitz_assets()] == ["EURUSD-OTC"]


def test_order_is_disabled_by_default():
    adapter = IQBlitzAdapter(FakeClient(assets=[blitz_asset()]))
    with pytest.raises(BlitzAdapterError, match="desabilitado"):
        adapter.buy_blitz("EURUSD-OTC", 2, "call")


def test_enabled_order_runs_practice_preflight_and_uses_30_seconds():
    client = FakeClient(assets=[blitz_asset()])
    adapter = IQBlitzAdapter(client, allow_orders=True)
    order_id = adapter.buy_blitz("EURUSD-OTC", 2, "call", 30)
    assert order_id == "order-123"
    assert client.orders == [{
        "symbol": "EURUSD-OTC",
        "amount": 2.0,
        "direction": "call",
        "seconds": 30,
        "profit_percent": 85.0,
    }]


def test_non_30_second_order_is_rejected():
    adapter = IQBlitzAdapter(FakeClient(assets=[blitz_asset()]), allow_orders=True)
    with pytest.raises(BlitzAdapterError, match="duracao"):
        adapter.buy_blitz("EURUSD-OTC", 2, "call", 60)


def test_result_must_be_final():
    adapter = IQBlitzAdapter(FakeClient())
    assert adapter.wait_result("order-123") == {"status": "win", "net": 1.7}


def test_typed_rust_result_enum_is_normalized():
    class TypedResultClient(FakeClient):
        def wait_result(self, order_id, timeout_secs):
            return {"Win": 1.7}

    adapter = IQBlitzAdapter(TypedResultClient())
    assert adapter.wait_result("order-123") == {"status": "win", "net": 1.7}


def test_get_blitz_asset_exposes_catalog_opcode():
    adapter = IQBlitzAdapter(FakeClient(assets=[blitz_asset()]))
    assert adapter.get_blitz_asset("eurusd-otc")["opcode"] == 76


def test_get_blitz_asset_rejects_non_catalog_symbol():
    adapter = IQBlitzAdapter(FakeClient(assets=[blitz_asset()]))
    with pytest.raises(BlitzAdapterError, match="ativo_blitz"):
        adapter.get_blitz_asset("GBPUSD-OTC")


def test_loss_result_is_negative_net_for_existing_risk_ledger():
    class LossClient(FakeClient):
        def wait_result(self, order_id, timeout_secs):
            return {"Loss": 2.0}

    adapter = IQBlitzAdapter(LossClient())
    assert adapter.wait_result("order-123") == {"status": "loss", "net": -2.0}


def test_pending_result_is_not_treated_as_a_closed_trade():
    class PendingClient(FakeClient):
        def wait_result(self, order_id, timeout_secs):
            return {"Pending": None}

    adapter = IQBlitzAdapter(PendingClient())
    with pytest.raises(BlitzAdapterError, match="pendente"):
        adapter.wait_result("order-123")


def test_bare_win_without_net_amount_is_rejected():
    class IncompleteClient(FakeClient):
        def wait_result(self, order_id, timeout_secs):
            return "Win"

    adapter = IQBlitzAdapter(IncompleteClient())
    with pytest.raises(BlitzAdapterError, match="valor_liquido"):
        adapter.wait_result("order-123")


def test_blitz_catalog_is_cached_for_scanning():
    client = FakeClient(assets=[blitz_asset()])
    adapter = IQBlitzAdapter(client)
    adapter.blitz_assets()
    adapter.get_blitz_asset("EURUSD-OTC")
    assert client.assets_calls == 1


def test_order_preflight_refreshes_blitz_catalog():
    client = FakeClient(assets=[blitz_asset()])
    adapter = IQBlitzAdapter(client, allow_orders=True)
    adapter.preflight("EURUSD-OTC", 2, "call", 30)
    assert client.assets_calls == 1
