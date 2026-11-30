"""In-process Bluetooth watcher.

The upstream ``BluetoothWatcher`` keeps a PowerShell process alive so WinRT
connection checks do not pay process-startup cost. That process was the
dominant hidden-state cost (v0.2 measurement: PowerShell ~125 MB RSS, and
most of the P2 CPU). This module runs the same schedule — cold-start retries
at +3/+8/+15/+30 s, connection-change snapshots at +0/+3/+8/+15 s, a full
snapshot once a minute, connection checks on their own beat — inside the
collector process.

``PB_BT_BACKEND``:

* ``auto`` (default): native cfgmgr32 + WinRT when both load, otherwise the
  existing PowerShell watcher. A machine where WinRT does not activate keeps
  today's behavior.
* ``native``: in-process even if WinRT is missing (PnP connection flag only).
  cfgmgr32 missing → the watcher fails and the 60 s fallback poll takes over.
* ``powershell``: always the upstream watcher.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from typing import Callable, List, Optional

from . import btconfig
from .btnative import NativeBluetoothSource, cfgmgr_available, format_connection_key
from .providers.base import DeviceStatus

log = logging.getLogger("halo_battery")


def resolve_mode() -> str:
    raw = (os.environ.get("PB_BT_BACKEND") or "auto").strip().lower()
    if raw not in ("auto", "native", "powershell"):
        log.warning("PB_BT_BACKEND=%r is not auto|native|powershell; using auto", raw)
        return "auto"
    return raw


def native_ready(require_winrt: bool) -> tuple:
    """(ok, reason). Reason is 'ok' or a short token for the log."""
    if not cfgmgr_available():
        return False, "not-windows" if sys.platform != "win32" else "cfgmgr32"
    if not require_winrt:
        return True, "ok"
    try:
        from . import btwinrt
    except Exception:
        return False, "winrt"
    if not btwinrt.available():
        return False, "winrt"
    return True, "ok"


class FailedWatcher:
    """A backend that was requested and could not start. Triggers the fallback poll."""

    backend = "failed"
    failed = True

    def start(self) -> "FailedWatcher":
        return self

    def stop(self) -> None:
        return None

    def running(self) -> bool:
        return False


class BluetoothEngine:
    """The PowerShell watch loop, driven by a snapshot source instead of a child."""

    def __init__(self, provider, on_update: Callable[[List[DeviceStatus]], None],
                 source: NativeBluetoothSource, watch_ms: int = 30000,
                 clock_ms: Optional[Callable[[], float]] = None,
                 sleeper: Optional[Callable[[float], bool]] = None,
                 until_ms: Optional[float] = None):
        self.provider = provider
        self.on_update = on_update
        self.source = source
        self.watch_ms = int(watch_ms)
        self.backend = "native"
        self.failed = False
        self.snapshots = 0
        self._clock_ms = clock_ms or (lambda: time.monotonic() * 1000.0)
        self._sleeper = sleeper
        self._until_ms = until_ms
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="bluetooth-engine", daemon=True)

    def start(self) -> "BluetoothEngine":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)

    def running(self) -> bool:
        return self._thread.is_alive() and not self.failed

    def run_inline(self) -> None:
        """Drive the loop on the caller thread (tests, with a virtual sleeper)."""
        self._loop()

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            log.exception("bluetooth engine")
            self.failed = True

    def _sleep(self, seconds: float) -> bool:
        if self._sleeper is not None:
            return bool(self._sleeper(seconds))
        return self._stop.wait(max(0.0, seconds))

    def _emit(self, snap: Optional[dict]) -> bool:
        if not snap:
            return False
        try:
            devices = self.provider.handle(json.dumps(snap, separators=(",", ":")))
        except Exception:
            log.exception("bluetooth engine snapshot")
            return False
        self.snapshots += 1
        try:
            self.on_update(list(devices or []))
        except Exception:
            log.exception("bluetooth engine update")
        return True

    def _loop(self) -> None:
        now = self._clock_ms()
        snap = self.source.snapshot()
        if snap is None:
            log.warning("bluetooth engine: first snapshot failed")
            self.failed = True
            return
        self._emit(snap)
        roots = list(snap.get("roots") or [])
        prev = format_connection_key(snap.get("aep") or [])
        next_full = now + btconfig.FULL_SNAPSHOT_S * 1000
        next_conn = now + self.watch_ms
        queue: List[float] = []
        if roots:
            queue = [now + s * 1000 for s in btconfig.COLD_RETRY_S]
        while not self._stop.is_set():
            now = self._clock_ms()
            if self._until_ms is not None and now >= self._until_ms:
                return
            delay = btconfig.next_wake_ms(now, next_conn, queue, next_full)
            if self._sleep(delay / 1000.0):
                return
            now = self._clock_ms()
            if self._until_ms is not None and now > self._until_ms:
                return
            if now >= next_conn:
                next_conn = now + self.watch_ms
                if roots:
                    key = self.source.connection_key(roots)
                    if key is not None and key != prev:
                        prev = key
                        queue = [now + s * 1000 for s in btconfig.CONNECT_RETRY_S]
            due = False
            while queue and queue[0] <= now:
                queue.pop(0)
                due = True
            if due or now >= next_full:
                snap = self.source.snapshot()
                if snap is None:
                    # Don't tight-loop: a failed read still consumed this beat.
                    next_full = now + btconfig.FULL_SNAPSHOT_S * 1000
                    continue
                self._emit(snap)
                roots = list(snap.get("roots") or [])
                prev = format_connection_key(snap.get("aep") or [])
                next_full = now + btconfig.FULL_SNAPSHOT_S * 1000


def _start_powershell(provider, on_update):
    from .providers.bluetooth import BluetoothWatcher
    watcher = BluetoothWatcher(provider, on_update).start()
    watcher.backend = "powershell"
    return watcher


def _start_native(provider, on_update, watch_ms: int, winrt: bool):
    source = NativeBluetoothSource(winrt=winrt)
    engine = BluetoothEngine(provider, on_update, source, watch_ms=watch_ms)
    log.info("bluetooth watcher started backend=native watch_ms=%d "
             "(in-process cfgmgr32%s, no PowerShell)",
             watch_ms, " + WinRT" if winrt else ", PnP connection flag")
    return engine.start()


def start_bluetooth_watcher(provider, on_update, watch_ms: Optional[int] = None):
    """Start the selected backend. The returned object matches BluetoothWatcher."""
    ms = int(watch_ms if watch_ms is not None else (btconfig.applied_ms() or btconfig.DEFAULT_BT_WATCH_MS))
    mode = resolve_mode()
    if mode == "powershell":
        log.info("bluetooth watcher started backend=powershell watch_ms=%d "
                 "(PB_BT_BACKEND=powershell)", ms)
        return _start_powershell(provider, on_update)
    if mode == "native":
        ok, reason = native_ready(require_winrt=False)
        if not ok:
            log.warning("bluetooth backend=native unavailable (%s); fallback poll", reason)
            return FailedWatcher()
        winrt_ok, _winrt_reason = native_ready(require_winrt=True)
        return _start_native(provider, on_update, ms, winrt=winrt_ok)
    ok, reason = native_ready(require_winrt=True)
    if ok:
        return _start_native(provider, on_update, ms, winrt=True)
    log.info("bluetooth watcher started backend=powershell watch_ms=%d "
             "(native unavailable: %s)", ms, reason)
    return _start_powershell(provider, on_update)
