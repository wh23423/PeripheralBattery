"""AC-line status, used to gate the realtime poll profile.

The collector must not keep the fast cadence after the laptop is unplugged.
``PB_ON_AC=0`` / ``1`` overrides the probe so tests and a power user can force
either side without a Windows power API. On non-Windows hosts the default is
"on AC": those runs are development and CI, not the laptop the profile is for.
"""
from __future__ import annotations

import ctypes
import os
import sys
import time

_CACHE_S = 5.0
_cached_at = 0.0
_cached_value = True


def _env_override() -> bool | None:
    raw = os.environ.get("PB_ON_AC")
    if raw is None or raw.strip() == "":
        return None
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _windows_ac() -> bool:
    """GetSystemPowerStatus.ACLineStatus: 0 offline, 1 online, 255 unknown.

    Unknown is treated as online so a flaky reading does not silently drop a
    user who explicitly chose the realtime profile back to standard.
    """
    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_byte),
            ("BatteryFlag", ctypes.c_byte),
            ("BatteryLifePercent", ctypes.c_byte),
            ("SystemStatusFlag", ctypes.c_byte),
            ("BatteryLifeTime", ctypes.c_ulong),
            ("BatteryFullLifeTime", ctypes.c_ulong),
        ]

    status = SYSTEM_POWER_STATUS()
    try:
        ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    except (AttributeError, OSError):
        return True
    if not ok:
        return True
    return status.ACLineStatus != 0


def ac_online() -> bool:
    """True when the machine is on external power (or the probe is overridden)."""
    override = _env_override()
    if override is not None:
        return override
    if sys.platform != "win32":
        return True
    global _cached_at, _cached_value
    now = time.monotonic()
    if now - _cached_at < _CACHE_S:
        return _cached_value
    _cached_value = _windows_ac()
    _cached_at = now
    return _cached_value
