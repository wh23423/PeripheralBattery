"""HID interface-list coalescing.

A poll round calls ``hidlist.enumerate`` once per vendor. Each of those used
to walk cfgmgr32. Inside one scheduler burst they must share a single walk.
"""
from __future__ import annotations

import collector.providers.hidlist as hidlist


def test_a_poll_round_walks_cfgmgr_once(monkeypatch):
    walks = {"n": 0}

    def fake_read():
        walks["n"] += 1
        return frozenset([r"\\?\hid#vid_046d#pid_c547"])

    monkeypatch.setattr(hidlist, "_cfgmgr", object())
    monkeypatch.setattr(hidlist, "_read_interface_paths", fake_read)
    hidlist.reset_path_cache()
    hidlist._stats["paths_fetch"] = 0
    hidlist._stats["paths_cached"] = 0
    clock = {"t": 1000.0}
    monkeypatch.setattr(hidlist.time, "monotonic", lambda: clock["t"])

    first = hidlist.interface_paths()
    for _ in range(14):                          # 15 vendors in one round
        assert hidlist.interface_paths() == first
    assert walks["n"] == 1
    assert hidlist._stats["paths_fetch"] == 1
    assert hidlist._stats["paths_cached"] == 14

    clock["t"] += hidlist._PATH_TTL
    hidlist.interface_paths()
    assert walks["n"] == 2                       # the next burst pays again
