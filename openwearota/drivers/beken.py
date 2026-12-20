from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Callable, Optional

from ..firmware import FirmwareError, read_firmware_bytes
from ..reporter import Reporter

CHAR_IDENTIFY = "f000ffc1-0451-4000-b000-000000000000"
CHAR_BLOCK = "f000ffc2-0451-4000-b000-000000000000"

CMD_GET_VERSION = 1
CMD_VERSION_REPLY = 2
CMD_OTA_REQUEST = 3
CMD_CAN_OTA_REPLY = 4
CMD_SEND_BLOCK = 5
CMD_RESEND = 6
CMD_SEND_COMPLETE = 7
CMD_OTA_DONE = 8
CMD_BLOCK_LEN_CHG = 9
CMD_ACK_BLOCK_LEN = 10
CMD_REBOOT = 11


def build_beken_frame(cmd_id, frame_seq, payload=b""):
    length = len(payload)
    return bytes([cmd_id, frame_seq & 0xFF, length & 0xFF, (length >> 8) & 0xFF]) + payload


def parse_beken_frame(raw: bytes) -> Optional[tuple[int, int, bytes]]:
    if len(raw) < 4:
        return None
    cmd_id = raw[0]
    seq = raw[1]
    length = raw[2] | (raw[3] << 8)
    if len(raw) < 4 + length:
        return None
    return cmd_id, seq, bytes(raw[4:4 + length])


def parse_version_reply(payload: bytes) -> dict:
    bank = payload[6] if len(payload) >= 7 else (payload[2] if len(payload) >= 3 else 0)
    bank_name = {1: "upper/app", 2: "lower/backup"}.get(bank, str(bank))
    return {"bank": bank, "bank_name": bank_name, "raw": payload.hex().upper()}


def format_version_reply(raw: bytes) -> Optional[str]:
    parsed = parse_beken_frame(raw)
    if not parsed:
        return None
    cmd, _seq, payload = parsed
    if not payload:
        return None
    info = parse_version_reply(payload)
    return f"bank={info['bank_name']} info={info['raw']}"


async def identify_beken_chip(client) -> Optional[str]:
    queue: asyncio.Queue[tuple[int, int, bytes]] = asyncio.Queue()

    def _handler(_sender, data):
        parsed = parse_beken_frame(bytes(data))
        if parsed:
            queue.put_nowait(parsed)

    started = False
    try:
        await client.start_notify(CHAR_BLOCK, _handler)
        started = True
        await client.write_gatt_char(
            CHAR_IDENTIFY, build_beken_frame(CMD_GET_VERSION, 0), response=True
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 4.0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                cmd, _seq, payload = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            if cmd == CMD_VERSION_REPLY and payload:
                info = parse_version_reply(payload)
                return f"bank={info['bank_name']} info={info['raw']}"
        return None
    except Exception:
        return None
    finally:
        if started:
            try:
                await client.stop_notify(CHAR_BLOCK)
            except Exception:
                pass


class _BekenSession:
    def __init__(self, client, rep: Reporter) -> None:
        self.client = client
        self.rep = rep
        self.queue: asyncio.Queue[tuple[int, int, bytes]] = asyncio.Queue()
        self.frame_seq = 0
        self._started = False

    def _handler(self, _sender, data) -> None:
        parsed = parse_beken_frame(bytes(data))
        if parsed:
            self.queue.put_nowait(parsed)

    async def start(self) -> None:
        await self.client.start_notify(CHAR_BLOCK, self._handler)
        self._started = True

    async def close(self) -> None:
        if self._started:
            self._started = False
            try:
                await self.client.stop_notify(CHAR_BLOCK)
            except Exception:
                pass

    async def send_cmd(self, cmd_id: int, payload: bytes = b"") -> int:
        seq = self.frame_seq
        self.frame_seq = (self.frame_seq + 1) & 0xFF
        await self.client.write_gatt_char(
            CHAR_IDENTIFY, build_beken_frame(cmd_id, seq, payload), response=True
        )
        return seq

    async def write_block(self, frame: bytes) -> None:
        try:
            await self.client.write_gatt_char(CHAR_IDENTIFY, frame, response=False)
        except Exception:
            # Some firmware revisions expect bulk blocks on the block char.
            await self.client.write_gatt_char(CHAR_BLOCK, frame, response=False)

    async def wait_for(self, cmd_id: int, timeout: float = 10.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"Timed out waiting for Beken cmd {cmd_id}")
            cmd, seq, payload = await asyncio.wait_for(self.queue.get(), timeout=remaining)
            if cmd == cmd_id:
                return seq, payload
            self.rep.detail(f"Ignoring Beken frame cmd={cmd} seq={seq} ({payload.hex()})")

    def drain_nowait(self) -> list[tuple[int, int, bytes]]:
        frames: list[tuple[int, int, bytes]] = []
        while True:
            try:
                frames.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                return frames


async def run_beken_upgrade(
    client,
    firmware_path: Path,
    verbose: bool = False,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 30.0,
    pace_ms: int = 0,
) -> bool:
    rep = Reporter(log=log, progress=progress, verbose=verbose)
    try:
        firmware = read_firmware_bytes(Path(firmware_path))
    except FirmwareError as exc:
        rep.error(str(exc))
        return False
    if len(firmware) < 32:
        rep.error("Beken OTA requires at least 32 header bytes of firmware.")
        return False

    session = _BekenSession(client, rep)
    try:
        await session.start()

        rep.info("Requesting device info...")
        await session.send_cmd(CMD_GET_VERSION)
        _seq, payload = await session.wait_for(CMD_VERSION_REPLY, timeout=min(timeout, 10.0))
        info = parse_version_reply(payload)
        rep.info(f"Flash bank: {info['bank_name']}")

        rep.info("Sending OTA request (first 32 bytes)...")
        await session.send_cmd(CMD_OTA_REQUEST, firmware[:32])
        _seq, payload = await session.wait_for(CMD_CAN_OTA_REPLY, timeout=min(timeout, 15.0))

        if len(payload) >= 1 and payload[0] == 1:
            rep.error("Watch refused OTA — firmware header mismatch.")
            return False

        try:
            start_offset = struct.unpack_from("<I", payload, 0)[0]
            req_length = struct.unpack_from("<I", payload, 4)[0]
            block_size = struct.unpack_from("<H", payload, 8)[0]
        except struct.error:
            start_offset, req_length, block_size = 0, len(firmware), 128
        if block_size <= 0 or block_size > 4096:
            block_size = 128

        if start_offset >= len(firmware):
            rep.error(f"Watch requested start offset {start_offset} beyond firmware size.")
            return False
        total = start_offset + req_length
        if total > len(firmware):
            rep.warn(
                f"Watch requested {req_length} bytes from {start_offset}, "
                f"clamping to available {len(firmware)} bytes."
            )
            total = len(firmware)
        if total <= start_offset:
            rep.error("Watch requested a zero-length transfer.")
            return False

        rep.info(f"Start: {start_offset}, length: {total - start_offset}, block: {block_size}B")
        offset = start_offset
        pace = max(0, int(pace_ms)) / 1000.0
        resend_guard = 0
        rep.info(f"Streaming {total - start_offset} bytes...")

        while offset < total:
            resend_guard += 1
            if resend_guard > (total // max(1, block_size) + 1) * 25 + 1000:
                rep.error("Too many resend requests; aborting.")
                return False
            chunk = firmware[offset:offset + block_size]
            payload_block = offset.to_bytes(4, "little") + chunk
            seq = session.frame_seq
            session.frame_seq = (session.frame_seq + 1) & 0xFF
            frame = build_beken_frame(CMD_SEND_BLOCK, seq, payload_block)
            await session.write_block(frame)
            if pace > 0:
                await asyncio.sleep(pace)
            else:
                await asyncio.sleep(0)

            frames = session.drain_nowait()
            if frames:
                # Need to await inside handler for block-len ACK; do it inline.
                new_offset = offset
                new_block = block_size
                for cmd, cseq, cpayload in frames:
                    if cmd == CMD_RESEND:
                        if len(cpayload) >= 8:
                            new_offset = struct.unpack_from("<I", cpayload, 4)[0]
                        elif len(cpayload) >= 4:
                            new_offset = struct.unpack_from("<I", cpayload, 0)[0]
                        rep.detail(f"Device requested resend from offset {new_offset}")
                    elif cmd == CMD_BLOCK_LEN_CHG:
                        if len(cpayload) >= 6:
                            new_block = struct.unpack_from("<H", cpayload, 4)[0]
                        elif len(cpayload) >= 2:
                            new_block = struct.unpack_from("<H", cpayload, 0)[0]
                        if new_block <= 0 or new_block > 4096:
                            new_block = block_size
                        rep.detail(f"Device changed block size to {new_block}B")
                        try:
                            # Echo the notification's frame sequence number.
                            await session.client.write_gatt_char(
                                CHAR_IDENTIFY,
                                build_beken_frame(CMD_ACK_BLOCK_LEN, cseq),
                                response=True,
                            )
                        except Exception as exc:
                            rep.detail(f"Failed to ACK block length change: {exc}")
                block_size = new_block
                if new_offset != offset:
                    if new_offset < start_offset or new_offset > total:
                        rep.error(f"Device requested invalid resend offset {new_offset}.")
                        return False
                    offset = new_offset
                    continue

            offset += len(chunk)
            rep.progress(offset - start_offset, total - start_offset)

        rep.info("Sending complete...")
        await session.send_cmd(CMD_SEND_COMPLETE)
        _seq, payload = await session.wait_for(CMD_OTA_DONE, timeout=timeout)
        success = len(payload) >= 1 and payload[0] == 0

        rep.info("Rebooting...")
        try:
            await session.send_cmd(CMD_REBOOT)
        except Exception as exc:
            rep.detail(f"Reboot command write returned: {exc}")

        if success:
            rep.success("Beken OTA succeeded.")
            return True
        rep.error("Watch reported failure. Reboot sent regardless.")
        return False
    except asyncio.TimeoutError as exc:
        rep.error(str(exc) or "Timed out waiting for the watch.")
        return False
    except Exception as exc:
        rep.error(f"Beken OTA error: {exc}")
        return False
    finally:
        await session.close()
