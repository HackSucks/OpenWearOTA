from __future__ import annotations

import asyncio
import re
import struct
from pathlib import Path
from typing import Callable, Optional

from ..ble import effective_mtu, write_char
from ..crc import crc16_xmodem
from ..firmware import FirmwareError, read_firmware_bytes
from ..reporter import Reporter

CHAR_WRITE_RSP = "0000fed5-0000-1000-8000-00805f9b34fb"
CHAR_WRITE_NORSP = "0000fed7-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY = "0000fed8-0000-1000-8000-00805f9b34fb"

SHB_CHAR_COMMAND = "5833ff02-9b8b-5191-6142-22a4536ef123"

OP_REQUEST_FW_VERSION = 0x20
OP_RESPONSE_FW_VERSION = 0x21
OP_UPGRADE_REQUEST = 0x22
OP_UPGRADE_RESPONSE = 0x23
OP_DATA_CHECK = 0x24
OP_SEND_COMPLETE = 0x25
OP_VERIFY_RESULT = 0x26
OP_SEND_DATA = 0x2F


def build_slb_frame(seq, opcode, payload, total_packets, packet_index, mtu=517):
    n = min(len(payload), max(0, mtu - 7))
    frame = bytearray(4 + n)
    frame[0] = seq & 0x0F
    frame[1] = opcode
    frame[2] = (((total_packets - 1) & 0x0F) << 4) | (packet_index & 0x0F)
    frame[3] = n
    frame[4:4 + n] = payload[:n]
    return bytes(frame)


def build_upgrade_request(firmware, res_config_address=None):
    crc = crc16_xmodem(firmware)
    length = len(firmware)
    flag = 0x01 if res_config_address is not None else 0x00
    addr = res_config_address or 0
    payload = struct.pack("<B", flag)
    payload += struct.pack("<I", addr)
    payload += struct.pack("<I", length)
    payload += struct.pack("<H", crc)
    payload += b"\x00"
    return payload


_RES_NAME_RE = re.compile(r"(?i)res_([0-9a-f]{8})\.bin$")


def parse_slb_file(path: Path):
    data = read_firmware_bytes(path)
    m = _RES_NAME_RE.search(Path(path).name)
    return (data, int(m.group(1), 16)) if m else (data, None)


def is_secure_firmware(path: Path) -> bool:
    return "hexe16" in Path(path).name.lower()


def parse_slb_version_reply(raw: bytes) -> Optional[dict]:
    """Extract best-effort version/product info from a 0x21/0x23 notification."""
    if len(raw) < 4:
        return None
    payload = raw[4:]
    info: dict = {"raw": raw.hex().upper(), "payload": payload.hex().upper()}
    if len(payload) >= 4:
        info["version"] = payload[:4].hex().upper()
    if len(raw) >= 13:
        # FitPro's longer product reply carries a 2-byte product ID and a
        # 6-byte boot version after the leading accept/version byte.
        info["product_id"] = payload[5:7].hex().upper() if len(payload) >= 7 else None
    return info


def parse_slb_data_check(raw: bytes) -> Optional[int]:
    """Parse the confirmed byte offset from an OP_DATA_CHECK notification.

    The notification frame is ``[seq, opcode, packet_info, length, payload...]``
    and the 4-byte little-endian offset lives at payload bytes 1..4 (raw[5:9]).
    Older captures occasionally put it at payload[0:4]; accept that fallback too.
    """
    if len(raw) < 5 or raw[1] != OP_DATA_CHECK:
        return None
    payload = raw[4:]
    if len(payload) >= 5:
        return struct.unpack_from("<I", payload, 1)[0]
    if len(payload) >= 4:
        return struct.unpack_from("<I", payload, 0)[0]
    return None


async def identify_shb_slb_chip(client, mode: Optional[str] = None) -> Optional[str]:
    """Query the SLB firmware-version opcode; returns a version string or None."""
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def _handler(_sender, data):
        queue.put_nowait(bytes(data))

    started = False
    try:
        await client.start_notify(CHAR_NOTIFY, _handler)
        started = True
        frame = build_slb_frame(0, OP_REQUEST_FW_VERSION, b"\x00", 1, 0, 517)
        await client.write_gatt_char(CHAR_WRITE_RSP, frame, response=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            if len(raw) >= 2 and raw[1] in (OP_RESPONSE_FW_VERSION, OP_UPGRADE_RESPONSE):
                info = parse_slb_version_reply(raw)
                if info:
                    return info.get("version") or info.get("raw")
        return None
    except Exception:
        return None
    finally:
        if started:
            try:
                await client.stop_notify(CHAR_NOTIFY)
            except Exception:
                pass


async def enter_shb_ota_mode(client, *, resource: bool = False,
                            log: Optional[Callable[[str], None]] = None) -> bool:
    """Send the SHB app-mode handover command (0102 hex / 0103 for .res).

    The watch disconnects and re-advertises in OTA mode (often with the last
    MAC octet incremented), so the caller must reconnect afterwards.
    """
    rep = Reporter(log=log)
    cmd = b"\x01\x03" if resource else b"\x01\x02"
    try:
        await client.write_gatt_char(SHB_CHAR_COMMAND, cmd, response=True)
        rep.info(
            "Sent SHB enter-OTA command "
            f"({'0103 resource' if resource else '0102 firmware'}); "
            "watch should disconnect and re-advertise in OTA mode."
        )
        return True
    except Exception as exc:
        rep.error(f"Failed to send SHB handover command: {exc}")
        return False


async def run_slb_upgrade(
    client,
    firmware_path: Path,
    verbose: bool = False,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    pace_ms: int = 0,
    timeout: float = 30.0,
) -> bool:
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    if is_secure_firmware(Path(firmware_path)):
        rep.error("AES-secured firmware (hexe16) — cannot flash without the per-product key.")
        return False
    try:
        firmware, res_addr = parse_slb_file(Path(firmware_path))
    except FirmwareError as exc:
        rep.error(str(exc))
        return False
    if not firmware:
        rep.error("Firmware image is empty.")
        return False

    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def _handler(_sender, data):
        queue.put_nowait(bytes(data))

    async def wait_notif(opcodes, wait_timeout=10.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            raw = await asyncio.wait_for(queue.get(), timeout=remaining)
            if len(raw) >= 2 and raw[1] in opcodes:
                return raw
            rep.detail(f"Ignoring notification: {raw.hex()}")

    started = False
    try:
        await client.start_notify(CHAR_NOTIFY, _handler)
        started = True
        mtu = effective_mtu(client)
        seq = 0

        async def send_cmd(opcode, payload=b""):
            nonlocal seq
            frame = build_slb_frame(seq, opcode, payload, 1, 0, mtu)
            seq = (seq + 1) & 0x0F
            await client.write_gatt_char(CHAR_WRITE_RSP, frame, response=True)

        rep.info("Requesting firmware version...")
        await send_cmd(OP_REQUEST_FW_VERSION, b"\x00")
        try:
            raw = await wait_notif((OP_RESPONSE_FW_VERSION, OP_UPGRADE_RESPONSE), 5.0)
            rep.detail(f"Version reply: {raw.hex()}")
        except asyncio.TimeoutError:
            rep.warn("No version reply received; continuing with upgrade request.")

        rep.info("Sending upgrade request...")
        await send_cmd(OP_UPGRADE_REQUEST, build_upgrade_request(firmware, res_addr))
        raw = await wait_notif((OP_UPGRADE_RESPONSE,), 10.0)
        payload = raw[4:]
        if len(payload) < 1 or payload[0] != 1:
            rep.error(
                f"Watch rejected upgrade (raw: {raw.hex()}) — firmware product-ID mismatch?"
            )
            return False

        packets_per_burst = (payload[5] & 0x0F) + 1 if len(payload) > 5 else 1
        chunk_size = max(1, mtu - 7)
        rep.info(f"Accepted. Burst size: {packets_per_burst}, chunk: {chunk_size}B")

        total_len = len(firmware)
        offset = 0
        pace = max(0, int(pace_ms)) / 1000.0
        max_loops = (total_len // max(1, chunk_size * packets_per_burst) + 1) * 25 + 1000
        loops = 0
        stall_count = 0
        rep.info(f"Streaming {total_len} bytes...")
        while offset < total_len:
            loops += 1
            if loops > max_loops:
                rep.error("Too many retries while streaming firmware.")
                return False
            burst_start = offset
            chunks = []
            while len(chunks) < packets_per_burst and offset < total_len:
                chunk = firmware[offset:offset + chunk_size]
                chunks.append(chunk)
                offset += len(chunk)
            for packet_index, chunk in enumerate(chunks):
                frame = build_slb_frame(
                    seq, OP_SEND_DATA, chunk, len(chunks), packet_index, mtu
                )
                seq = (seq + 1) & 0x0F
                await write_char(client, CHAR_WRITE_NORSP, frame, response=False)
                if pace > 0:
                    await asyncio.sleep(pace)
            rep.progress(offset, total_len)

            raw = await wait_notif((OP_DATA_CHECK,), timeout)
            confirmed = parse_slb_data_check(raw)
            if confirmed is None:
                rep.error(f"Malformed data-check reply: {raw.hex()}")
                return False
            if confirmed > total_len:
                rep.error(f"Watch requested offset {confirmed} beyond image size {total_len}.")
                return False
            if confirmed != offset:
                if confirmed == burst_start:
                    stall_count += 1
                    if stall_count > 10:
                        rep.error(f"No progress from watch (stuck at offset {confirmed}).")
                        return False
                else:
                    stall_count = 0
                rep.detail(f"Watch requested resend from offset {confirmed}")
                offset = confirmed
            else:
                stall_count = 0

        rep.info("Sending completion...")
        await send_cmd(OP_SEND_COMPLETE, b"\x01")
        raw = await wait_notif((OP_VERIFY_RESULT,), 60.0)
        payload = raw[4:]
        if len(payload) >= 1 and payload[0] == 1:
            rep.success("Verified — watch will reboot. OTA succeeded.")
            return True
        rep.error(f"Verification failed (raw: {raw.hex()}).")
        return False
    except asyncio.TimeoutError:
        rep.error("Timed out waiting for the watch.")
        return False
    except Exception as exc:
        rep.error(f"SLB OTA error: {exc}")
        return False
    finally:
        if started:
            try:
                await client.stop_notify(CHAR_NOTIFY)
            except Exception:
                pass


async def run_shb_ota_upgrade(
    client,
    firmware_path: Path,
    verbose: bool = False,
    flash_addr: int = 0x11000000,
    run_addr: Optional[int] = None,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 30.0,
) -> bool:
    """SHB_OTA mode is the PhyPlus SDK 3.x profile; delegate to that driver."""
    from .phyplus import run_phyplus_upgrade

    return await run_phyplus_upgrade(
        client,
        firmware_path,
        verbose=verbose,
        flash_addr=flash_addr,
        run_addr=run_addr,
        progress=progress,
        log=log,
        timeout=timeout,
    )
