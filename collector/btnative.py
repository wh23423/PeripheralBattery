"""Bluetooth snapshot built from cfgmgr32, without a PowerShell process.

The JSON shape matches what ``providers.bluetooth.group_devices`` already
parses (``devs`` / ``props`` / ``aep`` / ``roots``), so device smoothing and
keying stay in the upstream provider. cfgmgr32 reads the present device tree
and the battery property; it does not open the HID collections themselves.
"""
from __future__ import annotations

import ctypes
import sys
import uuid
from typing import List, Optional, Protocol

from .providers.bluetooth import K_BAT, K_CONN

_CR_SUCCESS = 0
_CR_BUFFER_SMALL = 0x1A
_FILTER_ENUMERATOR = 0x00000001
_FILTER_PRESENT = 0x00000100
_ENUMERATORS = ("BTHENUM", "BTHLE", "BTHLEDevice")

_DEVPROP_BYTE = 0x00000003
_DEVPROP_UINT32 = 0x00000007
_DEVPROP_BOOLEAN = 0x00000011
_DEVPROP_STRING = 0x00000012
_TYPE_MASK = 0x0FFF


class _GUID(ctypes.Structure):
    # Fixed-width: Win32 GUID is 16 bytes. c_ulong is 8 bytes on LP64, and these
    # keys are built at import so the module must load on non-Windows test hosts.
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_uint32)]


def _key(text: str, pid: int) -> _DEVPROPKEY:
    return _DEVPROPKEY(_GUID.from_buffer_copy(uuid.UUID(text).bytes_le), pid)


# DEVPKEY_Device_FriendlyName / DeviceDesc share this fmtid.
_FMT_DEVICE = "a45c254e-df1c-4efd-8020-67d146a850e0"
_KEY_FRIENDLY = _key(_FMT_DEVICE, 14)
_KEY_DESC = _key(_FMT_DEVICE, 2)
# DEVPKEY_NAME
_KEY_NAME = _key("b725f130-47ef-101a-a5f1-02608c9eebac", 10)
_KEY_BATTERY = _key("104ea319-6ee2-4701-bd47-8ddbf425bbe5", 2)
_KEY_CONNECTED = _key("83da6326-97a6-4088-9453-a1923f573b29", 15)

_cfgmgr = None
_cfgmgr_tried = False


class DeviceRecord:
    """One present PnP node the snapshot builder understands. Tests build these."""

    def __init__(self, instance_id: str, name: str = "", status_ok: bool = True,
                 battery: Optional[int] = None, pnp_connected: Optional[bool] = None):
        self.instance_id = instance_id
        self.name = name
        self.status_ok = status_ok
        self.battery = battery
        self.pnp_connected = pnp_connected


class DeviceApi(Protocol):
    def instance_ids(self) -> List[str]: ...
    def describe(self, instance_id: str) -> Optional[DeviceRecord]: ...


def _load_cfgmgr():
    global _cfgmgr, _cfgmgr_tried
    if _cfgmgr_tried:
        return _cfgmgr
    _cfgmgr_tried = True
    if sys.platform != "win32":
        return None
    try:
        dll = ctypes.WinDLL("cfgmgr32")
        dll.CM_Get_Device_ID_List_SizeW.argtypes = [
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_wchar_p, ctypes.c_ulong]
        dll.CM_Get_Device_ID_List_SizeW.restype = ctypes.c_ulong
        dll.CM_Get_Device_ID_ListW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong]
        dll.CM_Get_Device_ID_ListW.restype = ctypes.c_ulong
        dll.CM_Locate_DevNodeW.argtypes = [
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_wchar_p, ctypes.c_ulong]
        dll.CM_Locate_DevNodeW.restype = ctypes.c_ulong
        dll.CM_Get_DevNode_Status.argtypes = [
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_ulong, ctypes.c_ulong]
        dll.CM_Get_DevNode_Status.restype = ctypes.c_ulong
        dll.CM_Get_DevNode_PropertyW.argtypes = [
            ctypes.c_ulong, ctypes.POINTER(_DEVPROPKEY), ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong]
        dll.CM_Get_DevNode_PropertyW.restype = ctypes.c_ulong
        _cfgmgr = dll
    except (OSError, AttributeError):
        _cfgmgr = None
    return _cfgmgr


def cfgmgr_available() -> bool:
    return _load_cfgmgr() is not None


def _id_list(enumerator: str) -> List[str]:
    dll = _load_cfgmgr()
    if dll is None:
        return []
    flags = _FILTER_ENUMERATOR | _FILTER_PRESENT
    for _ in range(4):
        size = ctypes.c_ulong(0)
        if dll.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), enumerator, flags) != _CR_SUCCESS:
            return []
        buf = ctypes.create_unicode_buffer(max(size.value, 1) + 1)
        rc = dll.CM_Get_Device_ID_ListW(enumerator, buf, size.value + 1, flags)
        if rc == _CR_BUFFER_SMALL:
            continue
        if rc != _CR_SUCCESS:
            return []
        raw = ctypes.wstring_at(ctypes.addressof(buf), size.value)
        return [item for item in raw.split("\0") if item]
    return []


def _locate(instance_id: str) -> Optional[int]:
    dll = _load_cfgmgr()
    if dll is None:
        return None
    dev = ctypes.c_ulong(0)
    if dll.CM_Locate_DevNodeW(ctypes.byref(dev), instance_id, 0) != _CR_SUCCESS:
        return None
    return int(dev.value)


def _status_ok(devinst: int) -> bool:
    dll = _load_cfgmgr()
    if dll is None:
        return False
    status = ctypes.c_ulong(0)
    problem = ctypes.c_ulong(0)
    if dll.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), devinst, 0) != _CR_SUCCESS:
        return False
    return problem.value == 0


def _property(devinst: int, key: _DEVPROPKEY):
    dll = _load_cfgmgr()
    if dll is None:
        return None
    prop_type = ctypes.c_ulong(0)
    size = ctypes.c_ulong(544)
    buf = ctypes.create_string_buffer(544)
    rc = dll.CM_Get_DevNode_PropertyW(
        devinst, ctypes.byref(key), ctypes.byref(prop_type), buf, ctypes.byref(size), 0)
    if rc != _CR_SUCCESS or size.value == 0:
        return None
    kind = prop_type.value & _TYPE_MASK
    raw = buf.raw[:size.value]
    if kind == _DEVPROP_STRING:
        return ctypes.wstring_at(buf, size.value // 2).split("\0", 1)[0]
    if kind == _DEVPROP_BOOLEAN:
        return bool(raw[0])
    if kind == _DEVPROP_BYTE:
        return raw[0]
    if kind == _DEVPROP_UINT32 and len(raw) >= 4:
        return int.from_bytes(raw[:4], "little")
    return None


def _friendly(devinst: int) -> str:
    for key in (_KEY_FRIENDLY, _KEY_DESC, _KEY_NAME):
        value = _property(devinst, key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _battery(devinst: int) -> Optional[int]:
    value = _property(devinst, _KEY_BATTERY)
    if isinstance(value, bool) or value is None:
        return None
    try:
        level = int(value)
    except (TypeError, ValueError):
        return None
    if 0 <= level <= 100:
        return level
    return None


def _connected(devinst: int) -> Optional[bool]:
    value = _property(devinst, _KEY_CONNECTED)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    return None


class CfgMgrApi:
    """Live cfgmgr32 reader. ``instance_ids`` is one present-device walk."""

    def instance_ids(self) -> List[str]:
        found: List[str] = []
        seen = set()
        for enumerator in _ENUMERATORS:
            for instance_id in _id_list(enumerator):
                if instance_id not in seen:
                    seen.add(instance_id)
                    found.append(instance_id)
        return found

    def describe(self, instance_id: str) -> Optional[DeviceRecord]:
        devinst = _locate(instance_id)
        if devinst is None:
            return None
        return DeviceRecord(
            instance_id=instance_id,
            name=_friendly(devinst),
            status_ok=_status_ok(devinst),
            battery=_battery(devinst),
            pnp_connected=_connected(devinst),
        )


def build_snapshot(api: DeviceApi, aep: Optional[List[dict]] = None,
                   aep_error: Optional[str] = None) -> dict:
    """Turn PnP records into the PowerShell snapshot shape ``group_devices`` parses."""
    devs = []
    props = []
    roots = []
    for instance_id in api.instance_ids():
        record = api.describe(instance_id)
        if record is None:
            continue
        devs.append({
            "id": record.instance_id,
            "name": record.name,
            "status": "OK" if record.status_ok else "Error",
        })
        if record.battery is not None:
            props.append({"id": record.instance_id, "key": K_BAT, "data": record.battery})
        if record.pnp_connected is not None:
            props.append({"id": record.instance_id, "key": K_CONN, "data": record.pnp_connected})
        upper = record.instance_id.upper()
        # Roots are BTHENUM\DEV_<MAC> and BTHLE\DEV_<MAC>; service nodes are not.
        if upper.startswith("BTHENUM\\DEV_") or upper.startswith("BTHLE\\DEV_"):
            mac = upper.split("DEV_", 1)[1][:12]
            if len(mac) == 12 and all(c in "0123456789ABCDEF" for c in mac):
                roots.append({"le": upper.startswith("BTHLE\\"), "mac": mac})
    return {
        "devs": devs,
        "props": props,
        "aep": list(aep or []),
        "aep_error": aep_error,
        "roots": roots,
    }


class NativeBluetoothSource:
    """Snapshot source for the in-process watcher. No child process."""

    backend = "native"

    def __init__(self, api: Optional[DeviceApi] = None, winrt=True):
        self.api = api if api is not None else CfgMgrApi()
        self.winrt = winrt
        self._winrt_broken = False

    def snapshot(self) -> Optional[dict]:
        try:
            bare = build_snapshot(self.api)
        except Exception:
            return None
        rows, error = self._connections(bare.get("roots") or [])
        if rows:
            bare["aep"] = rows
        if error:
            bare["aep_error"] = error
        return bare

    def connection_key(self, roots: List[dict]) -> Optional[str]:
        """Text the watcher compares between beats.

        WinRT is the connection source when it is available: the PnP flag
        flickers, which is why the PowerShell script asked WinRT at all.
        With WinRT off (or after it has failed for good) the PnP flag is the
        only signal, and the 30 s beat still has to notice a connect or
        disconnect instead of waiting for the 60 s full snapshot.
        """
        if self.winrt and not self._winrt_broken:
            rows, _error = self._connections(roots)
            if rows is not None:
                return format_connection_key(rows)
            if not self._winrt_broken:
                return None
        try:
            return self._pnp_connection_key(roots)
        except Exception:
            return None

    def _pnp_connection_key(self, roots: List[dict]) -> str:
        flags = {}
        for instance_id in self.api.instance_ids():
            upper = instance_id.upper()
            if not (upper.startswith("BTHENUM\\DEV_") or upper.startswith("BTHLE\\DEV_")):
                continue
            mac = upper.split("DEV_", 1)[1][:12]
            if len(mac) != 12:
                continue
            record = self.api.describe(instance_id)
            if record is None or record.pnp_connected is None:
                continue
            flags[mac] = "True" if record.pnp_connected else "False"
        parts = []
        for root in roots or []:
            mac = str(root.get("mac") or "").upper()
            parts.append(f"{mac}={flags.get(mac, '')}")
        return ",".join(parts)

    def _connections(self, roots: List[dict]):
        if not self.winrt or self._winrt_broken:
            if self.winrt and self._winrt_broken:
                return None, "winrt unavailable"
            return None, None
        try:
            from . import btwinrt
        except Exception:
            self._winrt_broken = True
            return None, "winrt import failed"
        if not btwinrt.available():
            self._winrt_broken = True
            return None, "winrt unavailable"
        try:
            rows = btwinrt.connection_rows(roots)
        except Exception as exc:
            return None, str(exc)[:150]
        if rows is None:
            self._winrt_broken = True
            return None, "winrt unavailable"
        return rows, None


def format_connection_key(aep: List[dict]) -> str:
    """Same text the PowerShell ``Get-ConnKey`` built: ``MAC=True,MAC=False``."""
    parts = []
    for item in aep or []:
        conn = item.get("conn")
        if conn is True:
            flag = "True"
        elif conn is False:
            flag = "False"
        else:
            flag = ""
        parts.append(f"{item.get('addr')}={flag}")
    return ",".join(parts)
