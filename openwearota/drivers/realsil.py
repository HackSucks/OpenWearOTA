"""Realsil RTL876x DFU driver.

Protocol reverse-engineered from Realsil's own Android SDK:
  DfuService.java, BinInputStream.java, RealsilDfu.java
  (package com.realsil.android.blehub.dfu, Apache-2.0 licence)

See DOCUMENTATION.md §7 for the full protocol reference.
"""
from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Callable, Optional

from ..aes import aes256_ecb_encrypt
from ..ble import effective_mtu
from ..firmware import FirmwareError
from ..reporter import Reporter

# ── GATT UUIDs (DFU / OTA mode) ──────────────────────────────────────────────

DFU_SERVICE_UUID = "00006287-3c17-d293-8e48-14fe2e4da212"
DFU_DATA_UUID = "00006387-3c17-d293-8e48-14fe2e4da212"
DFU_CONTROL_PT_UUID = "00006487-3c17-d293-8e48-14fe2e4da212"

OTA_SERVICE_UUID_NEW = "0000d0ff-3c17-d293-8e48-14fe2e4da212"
OTA_SERVICE_UUID_OLD = "0000ffd0-0000-1000-8000-00805f9b34fb"
OTA_RESET_CHAR_UUID = "0000ffd1-0000-1000-8000-00805f9b34fb"

# ── Control-point opcodes ────────────────────────────────────────────────────

OP_START_DFU = 0x01
OP_RECEIVE_FW_IMAGE = 0x02
OP_VALIDATE_FW_IMAGE = 0x03
OP_ACTIVE_IMAGE_RESET = 0x04
OP_RESET = 0x05
OP_REPORT_RECEIVED_IMAGE_INFO = 0x06
OP_CONNECTION_PARAMETER_UPDATE = 0x07

NOTIFY_RESPONSE_CODE = 0x10

DFU_STATUS_SUCCESS = 0x01
DFU_STATUS_NOT_SUPPORTED = 0x02
DFU_STATUS_INVALID_PARAM = 0x03
DFU_STATUS_OPERATION_FAILED = 0x04
DFU_STATUS_DATA_SIZE_EXCEEDS = 0x05
DFU_STATUS_CRC_ERROR = 0x06

DFU_STATUS_NAMES = {
    DFU_STATUS_SUCCESS: "SUCCESS",
    DFU_STATUS_NOT_SUPPORTED: "NOT_SUPPORTED",
    DFU_STATUS_INVALID_PARAM: "INVALID_PARAM",
    DFU_STATUS_OPERATION_FAILED: "OPERATION_FAILED",
    DFU_STATUS_DATA_SIZE_EXCEEDS: "DATA_SIZE_EXCEEDS_LIMIT",
    DFU_STATUS_CRC_ERROR: "CRC_ERROR",
}

# ── Connection parameter update constants ────────────────────────────────────

CONN_INTERVAL_MIN = 0x0006
CONN_INTERVAL_MAX = 0x0011
SLAVE_LATENCY = 0x0000
SUPERVISION_TIMEOUT = 500

# ── Bin file header layout (12 bytes, all LE) ────────────────────────────────

BIN_HEADER_SIZE = 12
MAX_PACKET_SIZE = 20
BIG_IMAGE_SPECIAL_POINT = 104000
BIG_IMAGE_RESUME_POINT = 143372

# Default AES-256 key embedded in the Realsil Android SDK (DOCUMENTATION §7.5).
DEFAULT_AES_KEY = bytes.fromhex(
    "4EF8C509092B29E29A971A0CD1F610FB"
    "1F6763DF807A7E70960D4CD3118E601A"
)


class BinHeader:
    """Parsed representation of the 12-byte Realsil .bin file header."""

    __slots__ = ("offset", "signature", "version", "checksum",
                 "length", "ota_flag", "reserved_8", "body_size")

    def __init__(self, raw: bytes) -> None:
        if len(raw) < BIN_HEADER_SIZE:
            raise ValueError(f"BIN header too short: {len(raw)} < {BIN_HEADER_SIZE}")
        (self.offset, self.signature, self.version,
         self.checksum, self.length) = struct.unpack_from("<HHHHH", raw, 0)
        self.ota_flag = raw[10]
        self.reserved_8 = raw[11]
        self.body_size = (self.length & 0xFFFF) * 4

    def __repr__(self) -> str:
        return (
            f"BinHeader(offset=0x{self.offset:04x}, sig=0x{self.signature:04x}, "
            f"ver=0x{self.version:04x}, chk=0x{self.checksum:04x}, "
            f"body={self.body_size}B, ota_flag=0x{self.ota_flag:02x})"
        )


# ── Command builders ─────────────────────────────────────────────────────────

def build_conn_param_update() -> bytes:
    """9-byte connection-parameter-update command (opcode 0x07)."""
    return struct.pack(
        "<BHHHH",
        OP_CONNECTION_PARAMETER_UPDATE,
        CONN_INTERVAL_MIN,
        CONN_INTERVAL_MAX,
        SLAVE_LATENCY,
        SUPERVISION_TIMEOUT,
    )


def build_report_image_info(signature: int) -> bytes:
    """3-byte query-image-info command (opcode 0x06)."""
    return struct.pack("<BH", OP_REPORT_RECEIVED_IMAGE_INFO, signature & 0xFFFF)


def build_start_dfu(
    hdr: BinHeader,
    update_offset: int = 0,
    *,
    encrypt: bool = True,
    key: Optional[bytes] = DEFAULT_AES_KEY,
) -> bytes:
    """17-byte START_DFU command (opcode 0x01).

    The 16 metadata bytes are AES-256-ECB encrypted with the SDK default key
    unless ``encrypt=False`` / ``key=None`` is passed (plaintext fallback for
    devices/firmware revisions with AES disabled).
    """
    plaintext = struct.pack(
        "<HHHHHBB",
        hdr.offset & 0xFFFF,
        hdr.signature & 0xFFFF,
        hdr.version & 0xFFFF,
        hdr.checksum & 0xFFFF,
        hdr.length & 0xFFFF,
        hdr.ota_flag,
        hdr.reserved_8,
    )  # 12 bytes
    plaintext += b"\x00" * 4  # 16 bytes total
    if encrypt and key:
        metadata = aes256_ecb_encrypt(key, plaintext)
    else:
        metadata = plaintext
    return bytes([OP_START_DFU]) + metadata


def build_receive_fw_image(signature: int, update_offset: int) -> bytes:
    """7-byte RECEIVE_FW_IMAGE command (opcode 0x02)."""
    actual_offset = update_offset if update_offset != 0 else BIN_HEADER_SIZE
    return struct.pack("<BHI", OP_RECEIVE_FW_IMAGE, signature & 0xFFFF, actual_offset)


def build_validate(signature: int) -> bytes:
    """3-byte VALIDATE_FW_IMAGE command (opcode 0x03)."""
    return struct.pack("<BH", OP_VALIDATE_FW_IMAGE, signature & 0xFFFF)


async def identify_realsil_chip(client) -> Optional[str]:
    """Realsil has no universal model-ID readout without a firmware signature."""
    return None


# ── DFU transfer ─────────────────────────────────────────────────────────────

async def run_realsil_upgrade(
    client,
    firmware_path: Path,
    *,
    verbose: bool = False,
    limit_function: Optional[bool] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    encrypt: bool = True,
    aes_key: Optional[bytes] = DEFAULT_AES_KEY,
    big_image_skip: bool = True,
    pace_ms: int = 0,
    timeout: float = 10.0,
) -> bool:
    """OTA-flash a Realsil RTL876x device.

    ``limit_function`` defaults to auto-detect: if the DFU service is present
    the driver goes straight to phase 2; otherwise it performs the phase-1
    app-mode handover write and returns ``False`` so the caller can reconnect.
    """
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    path = Path(firmware_path)
    try:
        raw_firmware = path.read_bytes()
    except OSError as exc:
        rep.error(f"Could not read firmware: {exc}")
        return False
    if len(raw_firmware) < BIN_HEADER_SIZE:
        rep.error(f"File too small to contain Realsil header ({len(raw_firmware)} bytes).")
        return False

    try:
        hdr = BinHeader(raw_firmware)
    except ValueError as exc:
        rep.error(str(exc))
        return False
    rep.info(str(hdr))

    body = raw_firmware[BIN_HEADER_SIZE:BIN_HEADER_SIZE + hdr.body_size]
    if len(body) < hdr.body_size:
        rep.error(
            f"File body shorter than header claims ({len(body)} < {hdr.body_size} bytes)."
        )
        return False
    if not body:
        rep.error("Firmware body is empty.")
        return False

    services = {str(getattr(s, "uuid", s)).lower() for s in (getattr(client, "services", None) or [])}
    if limit_function is None:
        limit_function = DFU_SERVICE_UUID.lower() in services

    if not limit_function:
        rep.info("Phase 1: sending enter-OTA command to normal firmware…")
        entered = await _enter_ota_mode(client, rep=rep)
        if not entered:
            rep.error(
                "Could not trigger OTA handover. If the device is already in DFU mode, "
                "connect to the DFU service (or pass limit_function=True / --limit-function)."
            )
            return False
        rep.warn(
            "Device rebooting into DFU mode. Re-scan and reconnect to the DFU-mode "
            "device (it may have a different MAC/address/name) before transferring."
        )
        return False

    return await _run_dfu_transfer(
        client, hdr, body, rep=rep, encrypt=encrypt, aes_key=aes_key,
        big_image_skip=big_image_skip, pace_ms=pace_ms, timeout=timeout,
    )


async def enter_realsil_ota_mode(client, log: Optional[Callable[[str], None]] = None) -> bool:
    """Public helper for phase-1 app-mode handover (sends 0x01 to OTA reset)."""
    return await _enter_ota_mode(client, rep=Reporter(log=log))


async def _enter_ota_mode(client, *, rep: Reporter) -> bool:
    services = {str(getattr(s, "uuid", s)).lower() for s in (getattr(client, "services", None) or [])}
    char_uuids = set()
    for svc in getattr(client, "services", None) or []:
        for ch in getattr(svc, "characteristics", []) or []:
            char_uuids.add(str(getattr(ch, "uuid", ch)).lower())

    found_service = None
    if OTA_SERVICE_UUID_NEW.lower() in services:
        found_service = OTA_SERVICE_UUID_NEW
    elif OTA_SERVICE_UUID_OLD.lower() in services:
        found_service = OTA_SERVICE_UUID_OLD
    if found_service is None:
        rep.error("Neither OTA handover service found on this device.")
        return False
    if char_uuids and OTA_RESET_CHAR_UUID.lower() not in char_uuids:
        rep.error("OTA reset characteristic 0000ffd1-… not found on this device.")
        return False
    rep.detail(f"Using OTA handover service {found_service}")
    try:
        await client.write_gatt_char(OTA_RESET_CHAR_UUID, bytes([0x01]), response=False)
        rep.detail("Enter-OTA command sent (0x01, write-no-response).")
        await asyncio.sleep(1.0)
        return True
    except Exception as exc:
        rep.error(f"Failed to write enter-OTA command: {exc}")
        return False


async def _run_dfu_transfer(
    client,
    hdr: BinHeader,
    body: bytes,
    *,
    rep: Reporter,
    encrypt: bool,
    aes_key: Optional[bytes],
    big_image_skip: bool,
    pace_ms: int,
    timeout: float,
) -> bool:
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def _handler(_sender, data: bytes) -> None:
        queue.put_nowait(bytes(data))

    started = False

    async def send_cp(data: bytes) -> None:
        await client.write_gatt_char(DFU_CONTROL_PT_UUID, data, response=True)

    async def wait_notif(wait_timeout: float = timeout) -> bytes:
        return await asyncio.wait_for(queue.get(), timeout=wait_timeout)

    async def send_and_ack(data: bytes, expect_op: int, what: str,
                           wait_timeout: float = timeout) -> tuple[bool, bytes]:
        await send_cp(data)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"{what}: timed out waiting for notification")
            raw = await asyncio.wait_for(queue.get(), timeout=remaining)
            rep.detail(f"notif ({what}): {raw.hex()}")
            if len(raw) >= 2 and raw[1] == OP_CONNECTION_PARAMETER_UPDATE:
                continue
            if len(raw) < 3:
                rep.error(f"{what}: notification too short ({raw.hex()})")
                return False, raw
            if raw[0] != NOTIFY_RESPONSE_CODE:
                rep.detail(f"unexpected notification type {raw[0]:#04x}: {raw.hex()}")
                continue
            if raw[1] != expect_op:
                rep.error(
                    f"{what}: expected ack for op {expect_op:#04x}, got {raw[1]:#04x}"
                )
                return False, raw
            status = raw[2]
            if status != DFU_STATUS_SUCCESS:
                name = DFU_STATUS_NAMES.get(status, f"status {status:#04x}")
                rep.error(f"{what}: device returned {name} (raw: {raw.hex()})")
                return False, raw
            return True, raw

    try:
        await client.start_notify(DFU_CONTROL_PT_UUID, _handler)
        started = True
        packet_size = min(MAX_PACKET_SIZE, max(1, effective_mtu(client) - 3))

        # Step 1: request faster connection parameters (fire-and-forget; its
        # informational notification is transparently skipped by send_and_ack).
        rep.info("Requesting faster connection parameters…")
        await send_cp(build_conn_param_update())

        # Step 2: query existing image info (resume support).
        rep.info("Querying device image info…")
        ok, raw_info = await send_and_ack(
            build_report_image_info(hdr.signature),
            OP_REPORT_RECEIVED_IMAGE_INFO,
            "ReportImageInfo",
        )
        if not ok:
            return False

        original_version = 0
        update_offset = 0
        if len(raw_info) >= 9:
            original_version = struct.unpack_from("<H", raw_info, 3)[0]
            update_offset = struct.unpack_from("<I", raw_info, 5)[0]
        rep.info(
            f"Device image version: 0x{original_version:04x}  resume offset: {update_offset}"
        )
        if update_offset > len(body) + BIN_HEADER_SIZE or update_offset < 0:
            rep.warn(f"Device reported out-of-range resume offset {update_offset}; starting fresh.")
            update_offset = 0

        # Step 3: START_DFU (only for fresh transfers).
        if update_offset == 0:
            rep.info(
                "Sending START_DFU (full image, AES-256 metadata)…"
                if encrypt and aes_key else "Sending START_DFU (full image, plaintext metadata)…"
            )
            ok, _ = await send_and_ack(
                build_start_dfu(hdr, update_offset, encrypt=encrypt, key=aes_key),
                OP_START_DFU,
                "StartDfu",
            )
            if not ok:
                return False
        else:
            rep.info(f"Resuming from offset {update_offset} — skipping START_DFU.")

        # Step 4: RECEIVE_FW_IMAGE — arm data channel.
        rep.info("Sending RECEIVE_FW_IMAGE…")
        await send_cp(build_receive_fw_image(hdr.signature, update_offset))

        # Step 5: stream image body.
        start_byte = max(0, update_offset - BIN_HEADER_SIZE) if update_offset else 0
        total = len(body)
        offset = min(start_byte, total)
        pace = max(0, int(pace_ms)) / 1000.0
        rep.info(f"Streaming {total - offset} bytes ({packet_size}B/packet)…")
        skipped = False
        while offset < total:
            if (
                big_image_skip
                and not skipped
                and offset < BIG_IMAGE_SPECIAL_POINT < total
                and total > BIG_IMAGE_RESUME_POINT
            ):
                if offset + packet_size > BIG_IMAGE_SPECIAL_POINT:
                    end = BIG_IMAGE_SPECIAL_POINT
                else:
                    end = min(offset + packet_size, total)
                chunk = body[offset:end]
                await client.write_gatt_char(DFU_DATA_UUID, chunk, response=False)
                offset = end
                rep.progress(offset, total)
                if offset == BIG_IMAGE_SPECIAL_POINT:
                    rep.info(
                        f"Big-image workaround: skipping {BIG_IMAGE_SPECIAL_POINT}–"
                        f"{BIG_IMAGE_RESUME_POINT} (reserved flash region)."
                    )
                    offset = min(BIG_IMAGE_RESUME_POINT, total)
                    skipped = True
                continue
            if (
                big_image_skip
                and not skipped
                and offset < BIG_IMAGE_RESUME_POINT
                and offset >= BIG_IMAGE_SPECIAL_POINT
                and total > BIG_IMAGE_RESUME_POINT
            ):
                offset = BIG_IMAGE_RESUME_POINT
                skipped = True
                continue
            chunk = body[offset:offset + packet_size]
            await client.write_gatt_char(DFU_DATA_UUID, chunk, response=False)
            offset += len(chunk)
            rep.progress(offset, total)
            if pace > 0:
                await asyncio.sleep(pace)

        # Step 6: VALIDATE_FW_IMAGE.
        rep.info("Validating firmware image…")
        ok, _ = await send_and_ack(
            build_validate(hdr.signature),
            OP_VALIDATE_FW_IMAGE,
            "ValidateFW",
            wait_timeout=max(timeout, 30.0),
        )
        if not ok:
            await _send_reset(client, rep)
            return False

        # Step 7: ACTIVE_IMAGE_RESET — activate + reboot.
        rep.info("Activating image and rebooting…")
        try:
            await send_cp(bytes([OP_ACTIVE_IMAGE_RESET]))
        except Exception:
            pass
        rep.success("Realsil DFU complete. Device is rebooting into new firmware.")
        return True
    except asyncio.TimeoutError as exc:
        rep.error(str(exc) or "Timed out waiting for device notification.")
        await _send_reset(client, rep)
        return False
    except Exception as exc:
        rep.error(f"DFU error: {exc}")
        await _send_reset(client, rep)
        return False
    finally:
        if started:
            try:
                await client.stop_notify(DFU_CONTROL_PT_UUID)
            except Exception:
                pass


async def _send_reset(client, rep: Reporter) -> None:
    try:
        await client.write_gatt_char(DFU_CONTROL_PT_UUID, bytes([OP_RESET]), response=True)
        rep.detail("Reset command sent.")
    except Exception:
        pass
