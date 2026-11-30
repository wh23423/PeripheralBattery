"""In-process WinRT connection check for paired Bluetooth devices.

This is the same query the PowerShell watcher ran
(``BluetoothDevice.FromBluetoothAddressAsync`` /
``BluetoothLEDevice.FromBluetoothAddressAsync``): a lookup by address, not a
radio scan. Doing it here removes the resident ``powershell.exe`` (measured at
~125 MB RSS in the v0.2 hidden-state budget) from the steady state.

The projection is a few COM vtable calls. Any failure returns ``None`` and the
collector keeps the PowerShell watcher (``PB_BT_BACKEND=auto``) or the PnP
connection flag (``PB_BT_BACKEND=native``). Interface IIDs and method order
follow ``windows.devices.bluetooth.idl`` (UniversalApiContract 1.0 / 2.0).
"""
from __future__ import annotations

import ctypes
import sys
import time
import uuid
from typing import List, Optional

# IInspectable occupies slots 0-5. IAsyncInfo then IAsyncOperation<T>.
_ASYNC_GET_STATUS = 7
_ASYNC_CLOSE = 10
_ASYNC_GET_RESULTS = 13
_ASYNC_STARTED = 0
_ASYNC_COMPLETED = 1

_RO_INIT_MULTITHREADED = 1
_RPC_E_CHANGED_MODE = 0x80010106

# IClosable {30d5a829-7fa4-4026-83bb-d75bae4ea99e}
_IID_CLOSABLE = "30d5a829-7fa4-4026-83bb-d75bae4ea99e"

_CLASSIC = {
    "class": "Windows.Devices.Bluetooth.BluetoothDevice",
    "statics": "0991df51-57db-4725-bbd7-84f64327ec2c",  # IBluetoothDeviceStatics
    "factory_slot": 8,                                 # FromBluetoothAddressAsync
    "device": "2335b156-90d2-4a04-aef5-0e20b9e6b707",  # IBluetoothDevice
    "status_slot": 12,
    "name_slot": 8,
    "class_slot": 9,                                   # ClassOfDevice
}
_LE = {
    "class": "Windows.Devices.Bluetooth.BluetoothLEDevice",
    "statics": "c8cf1a19-f0b6-4bf0-8689-41303de2d9f4",  # IBluetoothLEDeviceStatics
    "factory_slot": 7,
    "device": "b5ee2f7b-4ad8-4642-ac48-80a0b500e887",  # IBluetoothLEDevice
    "status_slot": 9,
    "name_slot": 7,
    "appearance": "26f062b3-7aee-4d31-baba-b1b9775f5916",  # IBluetoothLEDevice2
    "appearance_slot": 19,
}
_CLASS_OF_DEVICE = "d640227e-d7d7-4661-9454-65039ca17a2b"  # IBluetoothClassOfDevice
_APPEARANCE = "5d2079f2-66a8-4258-985e-02b4d9509f18"       # IBluetoothLEAppearance

_factory_ok: Optional[bool] = None
_combase = None
_initialized = False


class _GUID(ctypes.Structure):
    # Win32 GUID is 16 bytes. c_ulong is 8 bytes on LP64; keep the layout fixed.
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def _vt(ptr, slot, restype, *argtypes):
    table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(table[0][slot])


def _release(ptr) -> None:
    if ptr:
        try:
            _vt(ptr, 2, ctypes.c_ulong)(ptr)
        except Exception:
            pass


def _close_and_release(ptr) -> None:
    """WinRT devices hold radio state until IClosable.Close; then Release."""
    if not ptr:
        return
    try:
        iid = _guid(_IID_CLOSABLE)
        closable = ctypes.c_void_p()
        hr = _vt(ptr, 0, ctypes.HRESULT, ctypes.POINTER(_GUID),
                 ctypes.POINTER(ctypes.c_void_p))(ptr, ctypes.byref(iid), ctypes.byref(closable))
        if hr == 0 and closable.value:
            _vt(closable, 6, ctypes.HRESULT)(closable)
            _release(closable)
    except Exception:
        pass
    _release(ptr)


def _hstring(text: str):
    handle = ctypes.c_void_p()
    hr = _combase.WindowsCreateString(text, len(text), ctypes.byref(handle))
    if hr != 0:
        raise OSError(f"WindowsCreateString {hr:#x}")
    return handle


def _free_hstring(handle) -> None:
    if handle and handle.value:
        _combase.WindowsDeleteString(handle)


def _read_hstring(handle) -> str:
    if not handle or not handle.value:
        return ""
    length = ctypes.c_uint32()
    raw = _combase.WindowsGetStringRawBuffer(handle, ctypes.byref(length))
    if not raw:
        return ""
    return ctypes.wstring_at(raw, length.value)


def _ensure() -> bool:
    """Load combase and confirm the classic Bluetooth activation factory exists."""
    global _factory_ok, _combase, _initialized
    if _factory_ok is not None:
        return _factory_ok
    if sys.platform != "win32":
        _factory_ok = False
        return False
    try:
        _combase = ctypes.WinDLL("combase")
        _combase.RoInitialize.argtypes = [ctypes.c_uint32]
        _combase.RoInitialize.restype = ctypes.HRESULT
        _combase.RoGetActivationFactory.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        _combase.RoGetActivationFactory.restype = ctypes.HRESULT
        _combase.WindowsCreateString.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        _combase.WindowsCreateString.restype = ctypes.HRESULT
        _combase.WindowsDeleteString.argtypes = [ctypes.c_void_p]
        _combase.WindowsDeleteString.restype = ctypes.HRESULT
        _combase.WindowsGetStringRawBuffer.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        _combase.WindowsGetStringRawBuffer.restype = ctypes.c_wchar_p
        hr = _combase.RoInitialize(_RO_INIT_MULTITHREADED)
        if hr not in (0, 1, _RPC_E_CHANGED_MODE):
            _factory_ok = False
            return False
        _initialized = True
        factory = _activation_factory(_CLASSIC)
        _release(factory)
        _factory_ok = factory is not None
    except (OSError, AttributeError):
        _factory_ok = False
    return bool(_factory_ok)


def available() -> bool:
    return _ensure()


def _activation_factory(spec: dict):
    name = _hstring(spec["class"])
    try:
        iid = _guid(spec["statics"])
        out = ctypes.c_void_p()
        hr = _combase.RoGetActivationFactory(name, ctypes.byref(iid), ctypes.byref(out))
        if hr != 0 or not out.value:
            return None
        return out
    finally:
        _free_hstring(name)


def _wait_results(operation, timeout: float):
    deadline = time.monotonic() + timeout
    status = ctypes.c_int()
    while True:
        hr = _vt(operation, _ASYNC_GET_STATUS, ctypes.HRESULT,
                 ctypes.POINTER(ctypes.c_int))(operation, ctypes.byref(status))
        if hr != 0:
            return None
        if status.value != _ASYNC_STARTED:
            break
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.02)
    if status.value != _ASYNC_COMPLETED:
        _vt(operation, _ASYNC_CLOSE, ctypes.HRESULT)(operation)
        return None
    result = ctypes.c_void_p()
    hr = _vt(operation, _ASYNC_GET_RESULTS, ctypes.HRESULT,
             ctypes.POINTER(ctypes.c_void_p))(operation, ctypes.byref(result))
    _vt(operation, _ASYNC_CLOSE, ctypes.HRESULT)(operation)
    if hr != 0:
        _release(result)
        return None
    return result


def _prop_u32(ptr, slot) -> Optional[int]:
    value = ctypes.c_uint32()
    hr = _vt(ptr, slot, ctypes.HRESULT, ctypes.POINTER(ctypes.c_uint32))(ptr, ctypes.byref(value))
    if hr != 0:
        return None
    return int(value.value)


def _prop_u16(ptr, slot) -> Optional[int]:
    value = ctypes.c_uint16()
    hr = _vt(ptr, slot, ctypes.HRESULT, ctypes.POINTER(ctypes.c_uint16))(ptr, ctypes.byref(value))
    if hr != 0:
        return None
    return int(value.value)


def _qi(ptr, iid_text):
    iid = _guid(iid_text)
    out = ctypes.c_void_p()
    hr = _vt(ptr, 0, ctypes.HRESULT, ctypes.POINTER(_GUID),
             ctypes.POINTER(ctypes.c_void_p))(ptr, ctypes.byref(iid), ctypes.byref(out))
    if hr != 0 or not out.value:
        return None
    return out


def _read_name(device, slot: int) -> Optional[str]:
    handle = ctypes.c_void_p()
    hr = _vt(device, slot, ctypes.HRESULT, ctypes.POINTER(ctypes.c_void_p))(
        device, ctypes.byref(handle))
    if hr != 0:
        return None
    try:
        text = _read_hstring(handle).strip()
    finally:
        _free_hstring(handle)
    return text or None


def _read_class(device, spec: dict) -> Optional[int]:
    if spec is _CLASSIC:
        cod = ctypes.c_void_p()
        hr = _vt(device, spec["class_slot"], ctypes.HRESULT,
                 ctypes.POINTER(ctypes.c_void_p))(device, ctypes.byref(cod))
        if hr != 0 or not cod.value:
            return None
        try:
            view = _qi(cod, _CLASS_OF_DEVICE) or cod
            owned = view is not cod
            try:
                return _prop_u32(view, 6)
            finally:
                if owned:
                    _release(view)
        finally:
            _release(cod)
    appearance_iface = _qi(device, spec["appearance"])
    if appearance_iface is None:
        return None
    try:
        appearance = ctypes.c_void_p()
        hr = _vt(appearance_iface, spec["appearance_slot"], ctypes.HRESULT,
                 ctypes.POINTER(ctypes.c_void_p))(appearance_iface, ctypes.byref(appearance))
        if hr != 0 or not appearance.value:
            return None
        try:
            view = _qi(appearance, _APPEARANCE) or appearance
            owned = view is not appearance
            try:
                return _prop_u16(view, 6)
            finally:
                if owned:
                    _release(view)
        finally:
            _release(appearance)
    finally:
        _release(appearance_iface)


def _query_one(spec: dict, mac: str, timeout: float) -> dict:
    """One address lookup. ``conn is None`` means WinRT had no object (not 'disconnected')."""
    row = {"addr": mac, "conn": None, "le": spec is _LE, "err": None, "cls": None, "name": None}
    factory = _activation_factory(spec)
    if factory is None:
        row["err"] = "activation factory"
        return row
    operation = ctypes.c_void_p()
    try:
        address = int(mac, 16)
        hr = _vt(factory, spec["factory_slot"], ctypes.HRESULT, ctypes.c_uint64,
                 ctypes.POINTER(ctypes.c_void_p))(factory, address, ctypes.byref(operation))
        if hr != 0 or not operation.value:
            row["err"] = f"FromBluetoothAddressAsync {hr:#x}"
            return row
        device = _wait_results(operation, timeout)
        operation = ctypes.c_void_p()  # closed inside _wait_results
        if device is None:
            row["err"] = "timeout"
            return row
        if not device.value:
            return row                      # address did not resolve; leave conn null
        try:
            status = _prop_u32(device, spec["status_slot"])
            if status is not None:
                row["conn"] = status == 1   # BluetoothConnectionStatus.Connected
            row["name"] = _read_name(device, spec["name_slot"])
            row["cls"] = _read_class(device, spec)
        finally:
            _close_and_release(device)
        return row
    except (OSError, ValueError) as exc:
        row["err"] = str(exc)[:120]
        return row
    finally:
        if operation.value:
            try:
                _vt(operation, _ASYNC_CLOSE, ctypes.HRESULT)(operation)
            except Exception:
                pass
            _release(operation)
        _release(factory)


def connection_rows(roots: List[dict], timeout: float = 3.0) -> Optional[List[dict]]:
    """WinRT connection rows shaped like the PowerShell ``aep`` array.

    ``None`` means WinRT itself is unavailable (caller should not treat that as
    'every device disconnected'). An empty ``roots`` list returns ``[]``.
    """
    if not _ensure():
        return None
    rows = []
    for root in roots or []:
        mac = str(root.get("mac") or "").upper()
        if len(mac) != 12:
            continue
        spec = _LE if root.get("le") else _CLASSIC
        rows.append(_query_one(spec, mac, timeout))
    return rows
