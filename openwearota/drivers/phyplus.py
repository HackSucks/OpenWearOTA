"""PhyPlus PHY62xx OTA driver (SDK 3.x single-partition flow).

GATT fingerprint:
    Service      5833FF01-9B8B-5191-6142-22A4536EF123
    Command      5833FF02-9B8B-5191-6142-22A4536EF123  (write, with response)
    Response     5833FF03-9B8B-5191-6142-22A4536EF123  (notify)
    Data         5833FF04-9B8B-5191-6142-22A4536EF123  (write, no response)

See DOCUMENTATION.md §3.
"""
from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Callable, Optional

from ..ble import effective_mtu, write_char
from ..crc import crc16_arc
from ..firmware import FirmwareError, read_firmware_bytes
from ..reporter import Reporter

CHAR_COMMAND = "5833ff02-9b8b-5191-6142-22a4536ef123"
CHAR_RESPONSE = "5833ff03-9b8b-5191-6142-22a4536ef123"
CHAR_DATA = "5833ff04-9b8b-5191-6142-22a4536ef123"

PHY_CMD_START_OTA = 0x01
PHY_CMD_PARTITION_INFO = 0x02
PHY_CMD_REBOOT = 0x04
PHY_CMD_ERASE = 0x05

PHY_RSP_START_OTA = 0x81
PHY_RSP_PARTITION_INFO = 0x84
PHY_RSP_BLOCK_BURST = 0x87
PHY_RSP_ERASE = 0x89
PHY_RSP_REBOOT = 0x8A
PHY_RSP_ERROR = 0xFF

PHY_ERR_NAMES = {
    100: "invalid OTA state",
    101: "bad data size",
    102: "CRC mismatch",
    103: "no application data",
    104: "bad application data",
    105: "unknown command",
    106: "crypto verify failed",
    107: "security key verify failed",
    108: "double-confirm security failure",
    109: "MIC checksum mismatch",
}


def build_partition_info(index: int, flash_addr: int, run_addr: int,
                         size: int, checksum: int) -> bytes:
    """PHY_CMD_PARTITION_INFO payload: idx + 3x LE uint32 + LE uint16 CRC."""
    return struct.pack("<BIIIH", index, flash_addr, run_addr, size, checksum)


async def identify_phyplus_chip(client) -> Optional[str]:
    """PhyPlus has no universal over-the-air model-ID characteristic."""
    return None


async def _wait_response(queue: asyncio.Queue, expect: int, timeout: float) -> bytes:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        raw = await asyncio.wait_for(queue.get(), timeout=remaining)
        if not raw:
            continue
        if raw[-1] == PHY_RSP_ERROR:
            return raw
        if raw[-1] == expect:
            return raw
        # Some SDK revisions reply with [status, opcode]; tolerate that.
        if len(raw) >= 2 and raw[0] != 0 and raw[-1] != expect:
            return raw
        # Ignore unrelated notifications and keep waiting.


async def run_phyplus_upgrade(
    client,
    firmware_path: Path,
    *,
    verbose: bool = False,
    flash_addr: int = 0x11000000,
    run_addr: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 30.0,
) -> bool:
    """OTA-flash a PhyPlus PHY62xx device (SDK 3.x single-partition flow)."""
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    try:
        firmware = read_firmware_bytes(Path(firmware_path))
    except FirmwareError as exc:
        rep.error(str(exc))
        return False
    if not firmware:
        rep.error("Firmware image is empty.")
        return False
    run_addr = flash_addr if run_addr is None else run_addr

    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def _handler(_sender, data: bytes) -> None:
        queue.put_nowait(bytes(data))

    started = False

    async def send_cmd(opcode: int, payload: bytes = b"") -> None:
        await client.write_gatt_char(
            CHAR_COMMAND, bytes([opcode]) + payload, response=True
        )

    def _check(raw: bytes, expect_rsp: int, what: str) -> bool:
        if (
            not raw
            or raw[-1] == PHY_RSP_ERROR
            or (len(raw) >= 2 and raw[0] != 0 and raw[-1] != expect_rsp)
        ):
            err = raw[0] if raw else None
            name = PHY_ERR_NAMES.get(err, f"error {err}")
            rep.error(
                f"{what} failed: {name} "
                f"(raw: {raw.hex() if raw else '(none)'})"
            )
            return False
        return True

    try:
        await client.start_notify(CHAR_RESPONSE, _handler)
        started = True

        mtu = effective_mtu(client)
        mtu_a = max(1, mtu - 3)
        burst_n = 16
        burst_bytes = mtu_a * burst_n

        rep.info("Starting PhyPlus OTA (single partition)…")
        await send_cmd(PHY_CMD_START_OTA, bytes([1, min(burst_n, 0xFE)]))
        raw = await _wait_response(queue, PHY_RSP_START_OTA, timeout)
        rep.detail(f"start_ota reply: {raw.hex()}")
        if not _check(raw, PHY_RSP_START_OTA, "Start OTA"):
            return False

        checksum = crc16_arc(firmware)
        rep.info(
            f"Sending partition info ({len(firmware)} bytes, "
            f"crc16/arc={checksum:#06x})…"
        )
        await send_cmd(
            PHY_CMD_PARTITION_INFO,
            build_partition_info(0, flash_addr, run_addr, len(firmware), checksum),
        )
        raw = await _wait_response(queue, PHY_RSP_PARTITION_INFO, timeout)
        if not _check(raw, PHY_RSP_PARTITION_INFO, "Partition info"):
            return False

        chunk_size = mtu_a
        total_len = len(firmware)
        offset = 0
        rep.info(
            f"Streaming {total_len} bytes "
            f"({chunk_size}B/write, ACK every {burst_bytes}B)…"
        )
        while offset < total_len:
            burst_start = offset
            while offset < total_len and (offset - burst_start) < burst_bytes:
                chunk = firmware[offset:offset + chunk_size]
                await write_char(client, CHAR_DATA, chunk, response=False)
                offset += len(chunk)
                rep.progress(offset, total_len)

            if (offset - burst_start) == burst_bytes or offset == total_len:
                try:
                    raw = await _wait_response(queue, PHY_RSP_BLOCK_BURST, timeout)
                except asyncio.TimeoutError:
                    rep.error(f"Timed out waiting for burst ACK at offset {offset}.")
                    return False
                if raw and raw[-1] == PHY_RSP_ERROR:
                    err = raw[0] if raw else None
                    rep.error(
                        f"Device reported {PHY_ERR_NAMES.get(err, f'error {err}')} "
                        f"at offset {offset} (raw: {raw.hex()})."
                    )
                    return False
                if not _check(raw, PHY_RSP_BLOCK_BURST, "Block burst"):
                    return False
                rep.detail(f"burst ack: {raw.hex()}")

        rep.success(
            "Partition written and CRC-checked on-device. Device will reboot into new firmware."
        )
        return True
    except asyncio.TimeoutError:
        rep.error("Timed out waiting for a response from the watch.")
        return False
    except Exception as exc:
        rep.error(f"PhyPlus OTA error: {exc}")
        return False
    finally:
        if started:
            try:
                await client.stop_notify(CHAR_RESPONSE)
            except Exception:
                pass
