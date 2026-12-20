from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable, Optional

from ..ble import effective_mtu, write_char
from ..firmware import FirmwareError, OnMicroPackage, parse_onmicro_package
from ..reporter import Reporter

CHAR_OTA_TX_CMD = "0000ff01-0000-1000-8000-00805f9b34fb"
CHAR_OTA_TX_DATA = "0000ff02-0000-1000-8000-00805f9b34fb"
CHAR_OTA_RX_CMD = "0000ff03-0000-1000-8000-00805f9b34fb"
CHAR_OTA_RX_DATA = "0000ff04-0000-1000-8000-00805f9b34fb"
CHAR_ISP_TX = "6e40ff02-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_ISP_RX = "6e40ff03-b5a3-f393-e0a9-e50e24dcca9e"


def build_onmicro_enter_ota() -> bytes:
    return bytes([0x64, 0x00, 0x00, 0x00])


def build_onmicro_get_isp_mac() -> bytes:
    return bytes([0x63, 0x00, 0x00, 0x00])


def build_onmicro_chip_info() -> bytes:
    return bytes([
        0x10, 0x02, 0x10, 0x10, 0x07, 0x01,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x10, 0x03, 0x16,
    ])


async def identify_omnicro_chip(client) -> Optional[str]:
    """Query chip info over the NUS-derived ISP channel (best-effort)."""
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def _handler(_sender, data):
        queue.put_nowait(bytes(data))

    started = False
    try:
        await client.start_notify(CHAR_ISP_RX, _handler)
        started = True
        await client.write_gatt_char(CHAR_ISP_TX, build_onmicro_chip_info(), response=False)
        raw = await asyncio.wait_for(queue.get(), timeout=2.0)
        return raw.hex().upper()
    except Exception:
        return None
    finally:
        if started:
            try:
                await client.stop_notify(CHAR_ISP_RX)
            except Exception:
                pass


async def run_onmicro_upgrade(
    client,
    firmware_path: Path,
    verbose: bool = False,
    *,
    slot: str = "app",
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    pace_ms: int = 0,
    packets: Optional[OnMicroPackage] = None,
) -> bool:
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    rep.warn("OnMicro OTA support is PARTIAL — detect + package parsing + unverified streaming.")
    rep.info("Full block ACK/retry semantics still need a FitPro HCI capture to verify.")

    try:
        pkg = packets or parse_onmicro_package(Path(firmware_path))
    except FirmwareError as exc:
        rep.error(str(exc))
        return False

    selected = slot
    if selected not in pkg.slots:
        if selected == "app" and len(pkg.slots) == 1:
            selected = pkg.slot_names[0]
            rep.warn(f"No app slot found; using the only available slot '{selected}'.")
        else:
            rep.error(
                f"Slot '{selected}' not present in package; available: "
                f"{', '.join(pkg.slot_names)}"
            )
            return False
    data = pkg.slots[selected]
    if not data:
        rep.error(f"OnMicro slot '{selected}' is empty.")
        return False
    rep.info(f"Selected slot: {selected} ({len(data)} bytes)")

    # Best-effort ISP chip info query first.
    started_isp = False
    try:
        got_reply = asyncio.Event()
        replies: list[bytes] = []

        def _isp_handler(_sender, data):
            replies.append(bytes(data))
            got_reply.set()

        await client.start_notify(CHAR_ISP_RX, _isp_handler)
        started_isp = True
        await client.write_gatt_char(CHAR_ISP_TX, build_onmicro_chip_info(), response=False)
        try:
            await asyncio.wait_for(got_reply.wait(), timeout=2.0)
            if replies:
                rep.detail(f"Chip info reply: {replies[0].hex()}")
        except asyncio.TimeoutError:
            rep.detail("No reply from ISP channel.")
    except Exception as exc:
        rep.detail(f"ISP handshake skipped: {exc}")
    finally:
        if started_isp:
            try:
                await client.stop_notify(CHAR_ISP_RX)
            except Exception:
                pass

    # Enter OTA mode and stream chunks on the TX data channel (unverified).
    notify_uuids: list[str] = []
    try:
        for uuid in (CHAR_OTA_RX_CMD, CHAR_OTA_RX_DATA):
            try:
                await client.start_notify(uuid, lambda _s, d: rep.detail(f"RX {uuid[-4:]}: {bytes(d).hex()}"))
                notify_uuids.append(uuid)
            except Exception:
                pass
        await client.write_gatt_char(CHAR_OTA_TX_CMD, build_onmicro_enter_ota(), response=True)
        rep.info("OTA mode entered (0x64).")

        mtu = effective_mtu(client)
        chunk_size = max(1, mtu - 3)
        pace = max(0, int(pace_ms)) / 1000.0
        total = len(data)
        offset = 0
        rep.info(f"Streaming {total} bytes on OTA data channel ({chunk_size}B chunks, unverified)...")
        while offset < total:
            chunk = data[offset:offset + chunk_size]
            await write_char(client, CHAR_OTA_TX_DATA, chunk, response=False)
            offset += len(chunk)
            rep.progress(offset, total)
            if pace > 0:
                await asyncio.sleep(pace)
            else:
                await asyncio.sleep(0)
        rep.warn(
            "Unverified transfer finished, but ACK/verification is not implemented for OnMicro; "
            "treating this flash as NOT confirmed."
        )
        return False
    except Exception as exc:
        rep.error(f"OnMicro OTA error: {exc}")
        return False
    finally:
        for uuid in notify_uuids:
            try:
                await client.stop_notify(uuid)
            except Exception:
                pass
