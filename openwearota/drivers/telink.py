from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Callable, Optional

from ..ble import effective_mtu, write_char
from ..crc import telink_crc16
from ..firmware import FirmwareError, read_firmware_bytes
from ..reporter import Reporter

CHAR_OTA = "00010203-0405-0607-0809-0a0b0c0d2b12"
CHAR_VERSION = "0000ffd4-0000-1000-8000-00805f9b34fb"

STATUS_NAMES = {
    0: "Success", 1: "Started", 2: "Stopped", 4: "Busy", 5: "Rebooting",
    16: "FAIL: bad parameters", 17: "FAIL: connection interrupted",
    18: "FAIL: battery too low — charge the watch first",
    19: "FAIL: version compare error (monotonic versioning enforced)",
    20: "FAIL: packet sent error", 21: "FAIL: packet sent timeout",
    22: "FAIL: flow timeout", 23: "FAIL: reconnect error",
    24: "FAIL: device not connected", 25: "FAIL: service not found",
    26: "FAIL: characteristic not found",
}


def build_telink_packet(index: int, chunk: bytes) -> bytes:
    pkt = bytearray([0xFF] * 20)
    pkt[0] = index & 0xFF
    pkt[1] = (index >> 8) & 0xFF
    payload = chunk[:16]
    pkt[2:2 + len(payload)] = payload
    crc = telink_crc16(bytes(pkt[0:18]))
    pkt[18] = crc & 0xFF
    pkt[19] = (crc >> 8) & 0xFF
    return bytes(pkt)


async def identify_telink_chip(client) -> Optional[str]:
    """Read the Telink version characteristic (bytes 2..5 hold the model/version)."""
    try:
        data = await client.read_gatt_char(CHAR_VERSION)
        if len(data) >= 6:
            return bytes(data[2:6]).hex().upper()
    except Exception:
        pass
    return None


def build_telink_end_packet(next_index: int) -> bytes:
    payload = bytearray([0xFF] * 16)
    idx = bytes([next_index & 0xFF, (next_index >> 8) & 0xFF])
    body = idx + bytes(payload)
    crc = telink_crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def _status_name(status: int) -> str:
    return STATUS_NAMES.get(status, f"Unknown 0x{status:02X}")


async def run_telink_upgrade(
    client,
    firmware_path: Path,
    pace_ms: int = 8,
    verbose: bool = False,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 300.0,
) -> bool:
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    try:
        firmware = read_firmware_bytes(Path(firmware_path))
    except FirmwareError as exc:
        rep.error(str(exc))
        return False
    if not firmware:
        rep.error("Firmware image is empty.")
        return False
    if len(firmware) >= 6:
        rep.info(f"Firmware version bytes: {firmware[2:6].hex().upper()}")
    else:
        rep.warn("Firmware is shorter than 6 bytes; version check is unavailable.")

    queue: asyncio.Queue[int] = asyncio.Queue()

    def _handler(_sender, data):
        raw = bytes(data)
        if raw:
            queue.put_nowait(raw[0])

    started = False
    try:
        await client.start_notify(CHAR_OTA, _handler)
        started = True
        total_chunks = math.ceil(len(firmware) / 16)
        pace = max(0, int(pace_ms)) / 1000.0
        rep.info(f"Sending {total_chunks} packets...")
        for idx in range(total_chunks):
            chunk = firmware[idx * 16:(idx + 1) * 16]
            await write_char(
                client, CHAR_OTA, build_telink_packet(idx, chunk), response=False
            )
            # Surface any status notifications that arrived mid-transfer.
            while not queue.empty():
                status = queue.get_nowait()
                if status >= 16 or status == 2:
                    rep.error(f"OTA FAILED mid-transfer — {_status_name(status)}")
                    return False
                rep.detail(f"Status during transfer: {_status_name(status)}")
            if pace > 0:
                await asyncio.sleep(pace)
            else:
                await asyncio.sleep(0)
            rep.progress(idx + 1, total_chunks)

        rep.info("Sending end sentinel...")
        await write_char(
            client, CHAR_OTA, build_telink_end_packet(total_chunks), response=False
        )

        rep.info(f"Waiting for status (up to {timeout:.0f}s)...")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                rep.error("Timed out waiting for status.")
                return False
            try:
                status = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                rep.error("Timed out waiting for status.")
                return False
            name = _status_name(status)
            if status in (0, 5):
                rep.success(f"Status: {name}")
                return True
            if status in (1, 4):
                rep.detail(f"Status: {name} — still waiting...")
                continue
            if status == 2:
                rep.error(f"OTA FAILED — {name}")
                return False
            if status >= 16:
                rep.error(f"OTA FAILED — {name}")
                return False
            rep.error(f"OTA FAILED — {name}")
            return False
    except Exception as exc:
        rep.error(f"Telink OTA error: {exc}")
        return False
    finally:
        if started:
            try:
                await client.stop_notify(CHAR_OTA)
            except Exception:
                pass
