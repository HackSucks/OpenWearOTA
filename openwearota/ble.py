"""BLE transport helpers built on bleak (imported lazily).

Keeping bleak imports out of module import time means ``openwearota info``,
``doctor``, ``config`` and ``gui`` still work before the optional BLE stack is
installed, and tests can exercise the protocol code with fake clients.
"""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Callable, Optional


@dataclass
class ScanResult:
    name: str
    address: str
    rssi: int
    details: Any = None

    @property
    def label(self) -> str:
        return self.name or "(unnamed)"


def bleak_available() -> bool:
    try:
        import bleak  # noqa: F401
        return True
    except ImportError:
        return False


def require_bleak() -> None:
    if not bleak_available():
        raise RuntimeError(
            "'bleak' is not installed. Install it with: pip install 'openwearota[ble]' "
            "or pip install bleak"
        )


async def scan_devices(
    timeout: float = 10.0,
    name_filter: Optional[str] = None,
    min_rssi: Optional[int] = None,
) -> list[ScanResult]:
    from bleak import BleakScanner

    require_bleak()
    discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)
    found: list[ScanResult] = []
    for addr, pair in discovered.items():
        device, adv = pair
        name = (device.name or getattr(adv, "local_name", "") or "").strip() or "(unnamed)"
        if name_filter and name_filter.lower() not in name.lower() and name_filter.lower() not in str(addr).lower():
            continue
        rssi = getattr(adv, "rssi", None)
        if rssi is None:
            rssi = getattr(device, "rssi", -999)
        if min_rssi is not None and rssi < min_rssi:
            continue
        found.append(ScanResult(name=name, address=str(addr), rssi=int(rssi), details=adv))
    found.sort(key=lambda item: item.rssi, reverse=True)
    return found


async def find_device_by_name(name: str, timeout: float = 10.0) -> Optional[ScanResult]:
    results = await scan_devices(timeout=timeout)
    lowered = name.lower()
    for result in results:
        if result.name.lower() == lowered or lowered in result.name.lower():
            return result
    return None


async def connect_device(
    address: str,
    timeout: float = 15.0,
    mtu: int = 517,
    log: Optional[Callable[[str], None]] = None,
):
    from bleak import BleakClient

    require_bleak()
    client = BleakClient(address, timeout=timeout)
    await client.connect()
    if not getattr(client, "is_connected", False):
        raise RuntimeError(f"Could not connect to {address}")
    if log:
        log(f"Connected to {address}")
    if mtu and mtu > 23:
        requester = getattr(client, "request_mtu", None)
        if requester is not None:
            try:
                result = requester(mtu)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # MTU negotiation is best-effort
                if log:
                    log(f"MTU request failed ({exc}); continuing with negotiated MTU")
    return client


async def safe_disconnect(client) -> None:
    if client is None:
        return
    try:
        disconnect = getattr(client, "disconnect", None)
        if disconnect is not None:
            result = disconnect()
            if inspect.isawaitable(result):
                await result
    except Exception:
        pass


def service_uuids(client) -> set[str]:
    services = getattr(client, "services", None) or []
    return {str(getattr(svc, "uuid", svc)).lower() for svc in services}


def characteristic_uuids(client) -> set[str]:
    result: set[str] = set()
    for svc in getattr(client, "services", None) or []:
        for char in getattr(svc, "characteristics", []) or []:
            result.add(str(getattr(char, "uuid", char)).lower())
    return result


def gatt_tree(client) -> list[dict]:
    """Serialise the discovered GATT database for the CLI/GUI inspector."""
    out: list[dict] = []
    for svc in getattr(client, "services", None) or []:
        entry = {
            "uuid": str(getattr(svc, "uuid", svc)),
            "description": getattr(svc, "description", "") or "",
            "characteristics": [],
        }
        for char in getattr(svc, "characteristics", []) or []:
            entry["characteristics"].append({
                "uuid": str(getattr(char, "uuid", char)),
                "properties": list(getattr(char, "properties", []) or []),
                "description": getattr(char, "description", "") or "",
            })
        out.append(entry)
    return out


def effective_mtu(client) -> int:
    mtu = getattr(client, "mtu_size", None)
    if not isinstance(mtu, int) or mtu < 23:
        return 23
    return mtu


async def write_char(client, uuid: str, data: bytes, *, response: bool = False) -> None:
    """Write to a characteristic, falling back to write-with-response if needed."""
    try:
        await client.write_gatt_char(uuid, data, response=response)
    except TypeError:
        # Some minimal test doubles / older bleak versions don't accept response=.
        await client.write_gatt_char(uuid, data)
    except Exception:
        if response:
            raise
        await client.write_gatt_char(uuid, data, response=True)
