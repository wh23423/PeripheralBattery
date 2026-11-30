"""In-process Bluetooth schedule and the cfgmgr snapshot shape.

The loop must match the PowerShell watcher the collector used to keep resident:
cold-start retries at +3/+8/+15/+30 s, connection-change snapshots at
+0/+3/+8/+15 s in the same iteration (not a 100 ms later), and connection
checks only on their own beat. No child process is started.
"""
from __future__ import annotations

import ctypes

from collector.btengine import BluetoothEngine
from collector.btnative import DeviceRecord, NativeBluetoothSource, build_snapshot, format_connection_key
from collector.providers.bluetooth import BluetoothProvider


class _Provider:
    def handle(self, raw):
        return []


class _Clock:
    def __init__(self):
        self.ms = 0.0

    def __call__(self):
        return self.ms

    def sleep(self, seconds):
        self.ms += seconds * 1000.0
        return False


def test_cold_start_retries_match_the_powershell_model():
    snaps = []
    conns = []
    clock = _Clock()
    body = {
        "devs": [], "props": [],
        "aep": [{"addr": "AABBCCDDEEFF", "conn": True, "le": False}],
        "roots": [{"le": False, "mac": "AABBCCDDEEFF"}],
    }

    class Live:
        def snapshot(self):
            snaps.append(clock.ms)
            return body

        def connection_key(self, roots):
            conns.append(clock.ms)
            return "AABBCCDDEEFF=True"

    engine = BluetoothEngine(
        _Provider(), lambda devices: None, Live(),
        watch_ms=30000, clock_ms=clock, sleeper=clock.sleep, until_ms=200000)
    engine.run_inline()
    assert snaps[0] == 0
    assert snaps[1:] == [3000, 8000, 15000, 30000, 90000, 150000]
    # retry wakes do not query WinRT; the beat stays on 30 s
    assert conns == [30000, 60000, 90000, 120000, 150000, 180000]
    assert engine.snapshots == len(snaps)


def test_connection_change_snapshots_at_0_3_8_15_in_the_same_iteration():
    clock = _Clock()
    snaps = []
    conns = []

    class Live:
        def _connected(self):
            return clock.ms < 30000

        def snapshot(self):
            snaps.append(clock.ms)
            return {
                "devs": [], "props": [],
                "aep": [{"addr": "AABBCCDDEEFF", "conn": self._connected(), "le": False}],
                "roots": [{"le": False, "mac": "AABBCCDDEEFF"}],
            }

        def connection_key(self, roots):
            conns.append(clock.ms)
            return "AABBCCDDEEFF=" + ("True" if self._connected() else "False")

    engine = BluetoothEngine(
        _Provider(), lambda devices: None, Live(),
        watch_ms=30000, clock_ms=clock, sleeper=clock.sleep, until_ms=70000)
    engine.run_inline()
    assert 30000 in snaps and 33000 in snaps and 38000 in snaps and 45000 in snaps
    # +0 is the same iteration as the connection check, not a later 100 ms wake
    assert 30100 not in snaps
    # the check at 60 s sees no further change, so it must not take a snapshot
    assert 60000 in conns
    assert 60000 not in snaps


def test_no_roots_skips_the_cold_start_retries():
    clock = _Clock()
    snaps = []

    class Live:
        def snapshot(self):
            snaps.append(clock.ms)
            return {"devs": [], "props": [], "aep": [], "roots": []}

        def connection_key(self, roots):
            raise AssertionError("no roots, so the connection beat must not query")

    BluetoothEngine(
        _Provider(), lambda devices: None, Live(),
        watch_ms=30000, clock_ms=clock, sleeper=clock.sleep, until_ms=70000,
    ).run_inline()
    assert snaps == [0, 60000]


def test_native_snapshot_shape_is_what_group_devices_parses():
    nodes = [
        DeviceRecord(
            r"BTHENUM\DEV_AABBCCDDEEFF\7&node",
            name="WH-1000XM5", status_ok=True, battery=42, pnp_connected=True),
        DeviceRecord(
            r"BTHENUM\{0000110b-0000-1000-8000-00805f9b34fb}_DEV_AABBCCDDEEFF\svc",
            name="Audio", status_ok=True),
    ]

    class Api:
        def instance_ids(self):
            return [node.instance_id for node in nodes]

        def describe(self, instance_id):
            for node in nodes:
                if node.instance_id == instance_id:
                    return node
            return None

    snap = build_snapshot(Api(), aep=[{
        "addr": "AABBCCDDEEFF", "conn": True, "le": False, "cls": 0x240404, "name": None,
    }])
    assert snap["roots"] == [{"le": False, "mac": "AABBCCDDEEFF"}]
    assert snap["devs"][0]["status"] == "OK"
    assert any(prop["data"] == 42 for prop in snap["props"])
    provider = BluetoothProvider()
    devices = provider.parse(__import__("json").dumps(snap))
    assert len(devices) == 1
    assert devices[0].level == 42
    assert devices[0].name == "WH-1000XM5"
    assert devices[0].key == "bt:AABBCCDDEEFF"
    assert format_connection_key(snap["aep"]) == "AABBCCDDEEFF=True"


def test_win32_guid_is_sixteen_bytes_on_every_host():
    """c_ulong is 8 bytes on LP64. These structs are built at import, so a
    24-byte GUID would crash collection on Linux and mis-size the property key.
    """
    from collector.btwinrt import _GUID as winrt_guid
    from collector.btnative import _GUID as native_guid
    from collector.providers.hidlist import _GUID as hid_guid
    assert ctypes.sizeof(winrt_guid) == 16
    assert ctypes.sizeof(native_guid) == 16
    assert ctypes.sizeof(hid_guid) == 16


def test_native_source_uses_the_injected_api_and_skips_winrt():
    class Api:
        def instance_ids(self):
            return [r"BTHLE\DEV_001122334455\1"]

        def describe(self, instance_id):
            return DeviceRecord(instance_id, name="Mouse", battery=80, pnp_connected=True,
                                status_ok=True)

    source = NativeBluetoothSource(api=Api(), winrt=False)
    snap = source.snapshot()
    assert snap["roots"] == [{"le": True, "mac": "001122334455"}]
    # WinRT is off, so the 30 s beat compares the PnP flag instead of skipping.
    assert source.connection_key(snap["roots"]) == "001122334455=True"
    assert snap["aep_error"] is None
