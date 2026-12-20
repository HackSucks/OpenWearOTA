"""GATT-fingerprint detection for supported watch families."""
from __future__ import annotations

from typing import Optional

FAMILY_NAMES = {
    "shb_slb": "SHB/SLB (3rd-gen generic Chinese OTA — YiChip/Ali-BLE)",
    "telink":  "Telink (TLSR8232/TLSR8253/TLSR82xx)",
    "phyplus": "PhyPlus (PHY6222/PHY6252/PHY62xx — SDK 3.x OTA)",
    "jieli":   "JieLi (AC695N/AC696x — RCSP protocol)",
    "beken":   "Beken (BK3431/BK3432/BK3266)",
    "onmicro": "OnMicro (OM6620 family)",
    "realsil": "RealSil (RTL876x BLE wearable SoC)",
}

FAMILY_SHORT = {
    "shb_slb": "SHB/SLB",
    "telink": "Telink",
    "phyplus": "PhyPlus",
    "jieli": "JieLi",
    "beken": "Beken",
    "onmicro": "OnMicro",
    "realsil": "RealSil",
}

SDK_NOTES = {
    "shb_slb": (
        "Most common protocol in $4-$10 watches. Compile firmware with the "
        "YiChip/Ali-BLE 3rd-gen SDK matching your product ID. SLB expects a "
        "flat .bin; hexe16 images additionally need the per-product AES key."
    ),
    "telink": (
        "Well-documented chip family. Use the Telink TLSR8xxx IoT SDK. "
        "Monotonic versioning may be enforced — check status code 19."
    ),
    "phyplus": (
        "PHY6222/PHY6252 (SDK 3.x single-partition OTA). Flash address defaults "
        "to 0x11000000; override it if your firmware links elsewhere."
    ),
    "jieli": (
        "AC695N/AC696x — common in talking/calling smartwatches. Use JieLi's "
        "JL_OTA_SDK for the 695X watch variant. Transfers are resumable."
    ),
    "beken": (
        "BK3431/BK3432/BK3266 — common in older/cheaper bands. Use Beken's "
        "SDK; firmware starts with a 32-byte self-describing header."
    ),
    "onmicro": (
        "OM6620 — OTA is best-effort (detect + package parsing + unverified "
        "streaming). Capture a real FitPro HCI session before relying on writes."
    ),
    "realsil": (
        "RTL876x — DFU uses a 12-byte .bin header. App-mode handover is supported "
        "and the SDK default AES key is applied unless --realsil-plaintext is set."
    ),
}

# Service UUIDs.
SERVICE_JIELI = "0000ae00-0000-1000-8000-00805f9b34fb"
SERVICE_BEKEN = "f000ffc0-0451-4000-b000-000000000000"
SERVICE_ONMICRO_OTA = "00001234-0000-1000-8000-00805f9b34fb"
SERVICE_ONMICRO_ISP = "6e40ff01-b5a3-f393-e0a9-e50e24dcca9e"
SERVICE_TELINK_OTA = "00010203-0405-0607-0809-0a0b0c0d1912"
SERVICE_REALSIL_DFU = "00006287-3c17-d293-8e48-14fe2e4da212"
SERVICE_REALSIL_OTA_NEW = "0000d0ff-3c17-d293-8e48-14fe2e4da212"
SERVICE_REALSIL_OTA_OLD = "0000ffd0-0000-1000-8000-00805f9b34fb"
SERVICE_SHB = "5833ff01-9b8b-5191-6142-22a4536ef123"
SERVICE_SLB = "0000feb3-0000-1000-8000-00805f9b34fb"
SERVICE_NUS = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"

SLB_UUIDS = {
    "fed7": "0000fed7-0000-1000-8000-00805f9b34fb",
    "fed8": "0000fed8-0000-1000-8000-00805f9b34fb",
    "fed5": "0000fed5-0000-1000-8000-00805f9b34fb",
}
SHB_UUIDS = {
    "ff03": "5833ff03-9b8b-5191-6142-22a4536ef123",
    "ff02": "5833ff02-9b8b-5191-6142-22a4536ef123",
    "ff04": "5833ff04-9b8b-5191-6142-22a4536ef123",
}


def detect_chip_family(discovered_service_uuids: set[str]) -> Optional[str]:
    """Fingerprint a device from its GATT service UUIDs.

    For SHB-service devices this returns ``"shb_slb"``; call
    :func:`resolve_device` with the characteristic UUIDs to distinguish
    PhyPlus OTA mode from SHB app mode and SLB upgrade mode.
    """
    u = {x.lower() for x in discovered_service_uuids}
    if SERVICE_REALSIL_DFU in u:
        return "realsil"
    if SERVICE_TELINK_OTA in u:
        return "telink"
    if SERVICE_JIELI in u:
        return "jieli"
    if SERVICE_BEKEN in u:
        return "beken"
    if SERVICE_ONMICRO_OTA in u or SERVICE_ONMICRO_ISP in u:
        return "onmicro"
    if SERVICE_SHB in u or SERVICE_SLB in u:
        return "shb_slb"
    # Realsil normal-firmware handover services only (no DFU service yet).
    if SERVICE_REALSIL_OTA_NEW in u or SERVICE_REALSIL_OTA_OLD in u:
        return "realsil"
    return None


def detect_shb_slb_mode(characteristic_uuids: set[str]) -> str:
    """Disambiguate SHB app / SHB OTA / SLB upgrade mode from characteristic UUIDs."""
    u = {x.lower() for x in characteristic_uuids}
    flags_write = 0
    flags_shb = 0
    if SLB_UUIDS["fed7"] in u:
        flags_write |= 1
    if SLB_UUIDS["fed8"] in u:
        flags_write |= 2
    if SLB_UUIDS["fed5"] in u:
        flags_write |= 4
    if SHB_UUIDS["ff03"] in u:
        flags_shb |= 1
    if SHB_UUIDS["ff02"] in u:
        flags_shb |= 2
    if SHB_UUIDS["ff04"] in u:
        flags_shb |= 4

    if flags_write and not flags_shb:
        # Some watches expose all three SLB characteristics, others only the
        # write-no-response + notify pair.  Any SLB characteristic set without
        # SHB characteristics means SLB upgrade mode.
        return "SLB_UPGRADE"
    if not flags_write and flags_shb == 7:
        return "SHB_OTA"
    if not flags_write and flags_shb in (1, 3):
        # FF03 only or FF02+FF03: normal app-mode command channel.
        return "SHB_APP"
    return "UNKNOWN"


def resolve_device(
    discovered_service_uuids: set[str],
    characteristic_uuids: Optional[set[str]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(family, mode)`` using services and characteristics."""
    family = detect_chip_family(discovered_service_uuids)
    chars = {x.lower() for x in (characteristic_uuids or set())}
    services = {x.lower() for x in discovered_service_uuids}
    mode: Optional[str] = None

    if family == "shb_slb":
        mode = detect_shb_slb_mode(chars) if chars else "UNKNOWN"
        if mode == "SHB_OTA":
            family = "phyplus"
            mode = "OTA"
        elif mode == "SLB_UPGRADE":
            mode = "SLB_UPGRADE"
        elif mode == "SHB_APP":
            mode = "SHB_APP"
    elif family == "realsil":
        mode = "DFU" if SERVICE_REALSIL_DFU in services else "APP"
    elif family == "onmicro":
        mode = "OTA" if SERVICE_ONMICRO_OTA in services else "ISP"
    elif family in ("telink", "jieli", "beken", "phyplus"):
        mode = "OTA"

    return family, mode


def display_family(family: Optional[str]) -> str:
    if family is None:
        return "Unknown"
    return FAMILY_NAMES.get(family, family)
