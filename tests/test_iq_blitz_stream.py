import sys
import threading
import types

import pytest

# Stub broker-only imports: these unit tests exercise the adapter with a fake
# websocket client and must never connect to IQ Option.
requests_stub = types.ModuleType("requests")
sys.modules.setdefault("requests", requests_stub)
iqoptionapi_stub = types.ModuleType("iqoptionapi")
iqoptionapi_stub.__path__ = []
stable_stub = types.ModuleType("iqoptionapi.stable_api")
stable_stub.IQ_Option = object
constants_stub = types.ModuleType("iqoptionapi.constants")
constants_stub.ACTIVES = {}
sys.modules.setdefault("iqoptionapi", iqoptionapi_stub)
sys.modules.setdefault("iqoptionapi.stable_api", stable_stub)
sys.modules.setdefault("iqoptionapi.constants", constants_stub)

from iq_option_client import IQOptionClient, IQOptionError, OP_code


class FakeStreamAPI:
    def __init__(self, active_id=76):
        self.active_id = active_id
        self.started = []
        OP_code.ACTIVES = {"EURUSD-OTC": active_id}

    def get_all_ACTIVES_OPCODE(self):
        return OP_code.ACTIVES

    def start_candles_stream(self, symbol, interval, maxdict):
        self.started.append((symbol, interval, maxdict))


def make_client(api):
    client = IQOptionClient.__new__(IQOptionClient)
    client.api = api
    client._lock = threading.RLock()
    client._candle_streams = set()
    client.check_connect = lambda: True
    return client


def test_blitz_stream_requires_catalog_opcode_match():
    api = FakeStreamAPI(active_id=76)
    client = make_client(api)
    assert client.start_blitz_realtime_candles("EURUSD-OTC", 76, 5, 120)
    assert api.started == [("EURUSD-OTC", 5, 120)]


def test_blitz_catalog_opcode_replaces_stale_legacy_mapping():
    api = FakeStreamAPI(active_id=76)
    client = make_client(api)
    assert client.start_blitz_realtime_candles("EURUSD-OTC", 77, 5, 120)
    assert OP_code.ACTIVES["EURUSD-OTC"] == 77
    assert api.started == [("EURUSD-OTC", 5, 120)]


def test_blitz_stream_does_not_start_duplicate_subscription():
    api = FakeStreamAPI(active_id=76)
    client = make_client(api)
    client.start_blitz_realtime_candles("EURUSD-OTC", 76, 5, 120)
    client.start_blitz_realtime_candles("EURUSD-OTC", 76, 5, 120)
    assert api.started == [("EURUSD-OTC", 5, 120)]


def test_blitz_stream_registers_catalog_id_when_legacy_map_lacks_asset():
    api = FakeStreamAPI(active_id=991)
    OP_code.ACTIVES = {}
    api.get_all_ACTIVES_OPCODE = lambda: OP_code.ACTIVES
    client = make_client(api)
    assert client.start_blitz_realtime_candles("EURUSD-OTC", 991, 5, 120)
    assert OP_code.ACTIVES["EURUSD-OTC"] == 991
    assert api.started == [("EURUSD-OTC", 5, 120)]
