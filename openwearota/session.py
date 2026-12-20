"""High-level device session orchestration shared by CLI and GUI."""
from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import ble
from .detect import (
    FAMILY_NAMES,
    FAMILY_SHORT,
    SDK_NOTES,
    display_family,
    resolve_device,
)
from .reporter import Reporter


@dataclass
class DeviceReport:
    address: str = ""
    name: str = ""
    family: Optional[str] = None
    mode: Optional[str] = None
    chip_id: Optional[str] = None
    service_uuids: set[str] = field(default_factory=set)
    char_uuids: set[str] = field(default_factory=set)
    gatt: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    @property
    def family_name(self) -> str:
        return display_family(self.family)

    @property
    def short_family(self) -> str:
        return FAMILY_SHORT.get(self.family or "", self.family or "Unknown")


async def detect_device(
    client,
    *,
    address: str = "",
    name: str = "",
    log: Optional[Callable[[str], None]] = None,
) -> DeviceReport:
    """Detect the chip family/mode and run the family's identify routine."""
    rep = Reporter(log=log)
    services = ble.service_uuids(client)
    chars = ble.characteristic_uuids(client)
    family, mode = resolve_device(services, chars)
    report = DeviceReport(
        address=address,
        name=name,
        family=family,
        mode=mode,
        service_uuids=services,
        char_uuids=chars,
        gatt=ble.gatt_tree(client),
    )
    if family is None:
        report.notes.append(
            "Could not identify a known chip family. The watch may not be FitPro-compatible "
            "or may need to enter OTA mode first."
        )
        return report

    if family == "shb_slb":
        if mode == "SHB_APP":
            report.notes.append(
                "Watch is in SHB app mode (normal firmware). Use the handover flow to reboot it "
                "into OTA mode, then reconnect."
            )
        elif mode == "SLB_UPGRADE":
            report.notes.append("SLB upgrade mode: flat .bin images are accepted.")
        else:
            report.notes.append("Unrecognised SHB/SLB characteristic combination.")
    elif family == "realsil":
        if mode == "APP":
            report.notes.append(
                "Watch is in normal firmware mode. Handover sends 0x01, then you must reconnect "
                "to the DFU-mode device (often advertised as 'BeeTgt' or a new address)."
            )
        else:
            report.notes.append("DFU mode detected; ready for .bin transfer.")
    elif family == "onmicro":
        report.notes.append(
            "OnMicro support is partial: detection, package parsing and unverified streaming."
        )

    # Family-specific identification.
    chip_id = None
    try:
        if family == "telink":
            from .drivers.telink import identify_telink_chip
            chip_id = await identify_telink_chip(client)
        elif family == "beken":
            from .drivers.beken import identify_beken_chip
            chip_id = await identify_beken_chip(client)
        elif family == "jieli":
            from .drivers.jieli import identify_jieli_chip
            chip_id = await identify_jieli_chip(client)
        elif family == "shb_slb" and mode == "SLB_UPGRADE":
            from .drivers.shb_slb import identify_shb_slb_chip
            chip_id = await identify_shb_slb_chip(client, mode=mode)
        elif family == "onmicro":
            from .drivers.omnicro import identify_omnicro_chip
            chip_id = await identify_omnicro_chip(client)
    except Exception as exc:
        rep.detail(f"Identification query failed: {exc}")
    report.chip_id = chip_id
    return report


async def flash_device(
    client,
    report: DeviceReport,
    firmware_path: Path,
    *,
    verbose: bool = False,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    flash_addr: int = 0x11000000,
    run_addr: Optional[int] = None,
    limit_function: Optional[bool] = None,
    onmicro_slot: str = "app",
    realsil_encrypt: bool = True,
    realsil_aes_key: Optional[bytes] = None,
    realsil_big_image_skip: bool = True,
    pace_ms: Optional[int] = None,
    telink_pace_ms: int = 8,
) -> bool:
    """Dispatch a flash operation to the right driver for a detected device."""
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    family = report.family
    path = Path(firmware_path)

    if family == "shb_slb":
        mode = report.mode
        if mode is None:
            from .detect import detect_shb_slb_mode
            mode = detect_shb_slb_mode(ble.characteristic_uuids(client))
        if mode == "SHB_APP":
            rep.error(
                "Watch is in SHB app mode. Perform handover (enter OTA mode), reconnect, "
                "then flash."
            )
            return False
        if mode != "SLB_UPGRADE":
            rep.error(f"Unsupported SHB/SLB mode: {mode}")
            return False
        from .drivers.shb_slb import run_slb_upgrade
        return await run_slb_upgrade(
            client, path, verbose=verbose, progress=progress, log=log,
            pace_ms=0 if pace_ms is None else pace_ms,
        )

    if family == "telink":
        from .drivers.telink import run_telink_upgrade
        return await run_telink_upgrade(
            client, path, pace_ms=telink_pace_ms if pace_ms is None else pace_ms,
            verbose=verbose, progress=progress, log=log,
        )

    if family == "phyplus":
        from .drivers.phyplus import run_phyplus_upgrade
        return await run_phyplus_upgrade(
            client, path, verbose=verbose, flash_addr=flash_addr,
            run_addr=run_addr, progress=progress, log=log,
        )

    if family == "jieli":
        from .drivers.jieli import run_jieli_upgrade
        return await run_jieli_upgrade(
            client, path, verbose=verbose, progress=progress, log=log,
        )

    if family == "beken":
        from .drivers.beken import run_beken_upgrade
        return await run_beken_upgrade(
            client, path, verbose=verbose, progress=progress, log=log,
            pace_ms=0 if pace_ms is None else pace_ms,
        )

    if family == "onmicro":
        from .drivers.omnicro import run_onmicro_upgrade
        return await run_onmicro_upgrade(
            client, path, verbose=verbose, slot=onmicro_slot,
            progress=progress, log=log,
            pace_ms=0 if pace_ms is None else pace_ms,
        )

    if family == "realsil":
        from .drivers.realsil import DEFAULT_AES_KEY, run_realsil_upgrade
        key = realsil_aes_key if realsil_aes_key is not None else DEFAULT_AES_KEY
        return await run_realsil_upgrade(
            client, path, verbose=verbose, limit_function=limit_function,
            progress=progress, log=log, encrypt=realsil_encrypt, aes_key=key,
            big_image_skip=realsil_big_image_skip,
            pace_ms=0 if pace_ms is None else pace_ms,
        )

    rep.error(f"No driver for chip family: {family}")
    return False


# ── Handover / reconnect (SHB app mode and Realsil phase 1) ─────────────────

async def _scan_for_handover_target(
    original_address: str,
    original_name: str,
    *,
    prefer_names: tuple[str, ...] = (),
    scan_timeout: float = 10.0,
) -> list[ble.ScanResult]:
    results = await ble.scan_devices(timeout=scan_timeout)
    preferred = [n.lower() for n in prefer_names if n]
    original = original_name.lower() if original_name and original_name != "(unnamed)" else ""

    def score(res: ble.ScanResult) -> int:
        rname = res.name.lower()
        value = 0
        if original and rname == original:
            value += 100
        elif original and original in rname:
            value += 60
        for idx, pref in enumerate(preferred):
            if pref in rname:
                value += 80 - idx
        # Bluetooth handover often increments the last MAC octet by one.
        if original_address and res.address != original_address:
            try:
                a = bytes.fromhex(original_address.replace(":", "").replace("-", ""))
                b = bytes.fromhex(res.address.replace(":", "").replace("-", ""))
                if len(a) == 6 and len(b) == 6 and b[:5] == a[:5] and ((a[5] + 1) & 0xFF) == b[5]:
                    value += 90
            except ValueError:
                pass
        return value

    scored = [(score(res), res) for res in results if res.address != original_address]
    scored = [(s, r) for s, r in scored if s > 0]
    scored.sort(key=lambda item: (-item[0], -item[1].rssi))
    return [res for _score, res in scored]


async def handover_and_reconnect(
    client,
    report: DeviceReport,
    *,
    resource: bool = False,
    scan_timeout: float = 10.0,
    connect_timeout: float = 15.0,
    mtu: int = 517,
    log: Optional[Callable[[str], None]] = None,
):
    """Trigger app-mode handover, disconnect, and reconnect to the OTA target.

    Returns ``(new_client, new_report)`` or ``(None, None)`` on failure.
    """
    rep = Reporter(log=log)
    expected_family = report.family
    expected_mode = None
    prefer_names: tuple[str, ...] = ()

    if report.family == "shb_slb" and report.mode == "SHB_APP":
        from .drivers.shb_slb import enter_shb_ota_mode
        if not await enter_shb_ota_mode(client, resource=resource, log=log):
            return None, None
        expected_family = "phyplus"
        expected_mode = "OTA"
    elif report.family == "realsil" and report.mode == "APP":
        from .drivers.realsil import enter_realsil_ota_mode
        if not await enter_realsil_ota_mode(client, log=log):
            return None, None
        expected_family = "realsil"
        expected_mode = "DFU"
        prefer_names = ("BeeTgt",)
    else:
        rep.error("This device does not require app-mode handover.")
        return None, None

    await ble.safe_disconnect(client)
    rep.info("Scanning for the OTA-mode device…")
    try:
        candidates = await _scan_for_handover_target(
            report.address, report.name,
            prefer_names=prefer_names, scan_timeout=scan_timeout,
        )
    except Exception as exc:
        rep.error(f"Rescan failed: {exc}")
        return None, None
    if not candidates:
        rep.error(
            "No OTA-mode device found after handover. Make sure the watch is still powered "
            "and advertising, then scan again and connect manually."
        )
        return None, None

    for candidate in candidates:
        rep.info(f"Trying {candidate.label} ({candidate.address})…")
        try:
            new_client = await ble.connect_device(
                candidate.address, timeout=connect_timeout, mtu=mtu, log=log
            )
        except Exception as exc:
            rep.detail(f"Connect failed: {exc}")
            continue
        new_report = await detect_device(
            new_client, address=candidate.address, name=candidate.name, log=log
        )
        if new_report.family == expected_family and (
            expected_mode is None or new_report.mode == expected_mode
        ):
            return new_client, new_report
        await ble.safe_disconnect(new_client)
    rep.error(
        "Found candidate device(s) after handover, but none matched the expected OTA profile."
    )
    return None, None


# ── Prebuilt firmware lookup ────────────────────────────────────────────────

def prebuilt_dirs() -> list[Path]:
    dirs: list[Path] = []
    env = os.environ.get("OPENWEAROTA_PREBUILTS")
    if env:
        dirs.extend(Path(p).expanduser() for p in env.split(os.pathsep) if p)
    dirs.append(Path.cwd() / "prebuilts")
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        dirs.append(base / "OpenWearOTA" / "prebuilts")
    elif sys.platform == "darwin":
        dirs.append(Path.home() / "Library" / "Application Support" / "OpenWearOTA" / "prebuilts")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        dirs.append(base / "openwearota" / "prebuilts")
    dirs.append(Path(__file__).resolve().parent / "prebuilts")
    # Deduplicate while preserving order.
    seen: set[Path] = set()
    out: list[Path] = []
    for d in dirs:
        try:
            key = d.resolve()
        except OSError:
            key = d
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def list_prebuilts(family: Optional[str] = None) -> list[Path]:
    found: list[Path] = []
    suffix_ok = {".bin", ".hex", ".zip"}
    family_keys = []
    if family:
        family_keys = [family.lower(), FAMILY_SHORT.get(family, family).lower().replace("/", "_")]
        family_keys.append(FAMILY_SHORT.get(family, family).lower())
    for base in prebuilt_dirs():
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in suffix_ok:
                continue
            rel = str(path.relative_to(base)).lower()
            if family_keys and not any(k in rel for k in family_keys):
                # Also accept images directly in the root when no family subdirs exist.
                if path.parent != base:
                    continue
            found.append(path)
    # Deduplicate by resolved path.
    seen: set[Path] = set()
    out: list[Path] = []
    for p in sorted(found, key=lambda p: (p.name.lower(), str(p))):
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out
