from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Callable, Optional

from ..ble import effective_mtu
from ..firmware import FirmwareError, read_firmware_bytes
from ..reporter import Reporter

CHAR_WRITE = "0000ae01-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY = "0000ae02-0000-1000-8000-00805f9b34fb"
PREFIX = bytes([0xFE, 0xDC, 0xBA])
END = 0xEF

CMD_GET_TARGET_INFO = 0x03
CMD_OTA_GET_OFFSET = 0xE1
CMD_OTA_INQUIRE = 0xE2
CMD_OTA_ENTER = 0xE3
CMD_OTA_EXIT = 0xE4
CMD_OTA_SEND_BLOCK = 0xE5
CMD_OTA_REFRESH = 0xE6
CMD_REBOOT = 0xE7
CMD_OTA_NOTIFY_SIZE = 0xE8


def build_rcsp_frame(opcode, payload, sn):
    inner = bytes([sn, opcode]) + payload
    frame = bytearray(PREFIX)
    frame += bytes([len(inner) & 0xFF, (len(inner) >> 8) & 0xFF])
    frame += inner
    frame.append(END)
    return bytes(frame)


def parse_rcsp_frame(buf):
    if len(buf) < 6 or buf[:3] != PREFIX:
        raise ValueError("RCSP frame: missing prefix")
    length = buf[3] | (buf[4] << 8)
    if len(buf) < 6 + length:
        raise ValueError("RCSP frame: truncated")
    if buf[5 + length] != END:
        raise ValueError("RCSP frame: missing end marker")
    body = buf[5:5 + length]
    if len(body) < 3:
        raise ValueError("RCSP frame: body too short")
    return body[0], body[1], body[2], bytes(body[3:])


class RcspStreamParser:
    """Reassembles RCSP frames across BLE notification boundaries."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        frames: list[bytes] = []
        while True:
            idx = self._buf.find(PREFIX)
            if idx < 0:
                if len(self._buf) > 2:
                    del self._buf[:-2]
                break
            if idx > 0:
                del self._buf[:idx]
            if len(self._buf) < 6:
                break
            length = self._buf[3] | (self._buf[4] << 8)
            if length > 8192:
                del self._buf[:3]
                continue
            total = 6 + length
            if len(self._buf) < total:
                break
            if self._buf[total - 1] != END:
                del self._buf[:3]
                continue
            frames.append(bytes(self._buf[:total]))
            del self._buf[:total]
        return frames


def _printable_runs(data: bytes, minimum: int = 3) -> list[str]:
    runs: list[str] = []
    current: list[str] = []
    for byte in data:
        ch = chr(byte)
        if 32 <= byte < 127:
            current.append(ch)
        else:
            if len(current) >= minimum:
                runs.append("".join(current))
            current = []
    if len(current) >= minimum:
        runs.append("".join(current))
    return runs


def parse_target_info(payload: bytes) -> dict:
    """Best-effort parse of JieLi GetTargetInfo (opcode 0x03) response."""
    info: dict = {"raw": payload.hex().upper()}
    if payload:
        name_len = payload[0]
        if 1 + name_len <= len(payload):
            try:
                name = payload[1:1 + name_len].decode("utf-8")
            except UnicodeDecodeError:
                name = ""
            if name and all(ch.isprintable() for ch in name):
                info["name"] = name
    strings = _printable_runs(payload, minimum=4)
    if strings:
        info["strings"] = strings
        info.setdefault("name", strings[0])
    return info


class _RcspSession:
    def __init__(self, client, rep: Reporter) -> None:
        self.client = client
        self.rep = rep
        self.parser = RcspStreamParser()
        self.queue: asyncio.Queue[tuple[int, int, int, bytes]] = asyncio.Queue()
        self.sn = 0
        self._started = False

    def _handler(self, _sender, data: bytearray) -> None:
        for frame in self.parser.feed(bytes(data)):
            try:
                status, sn, opcode, payload = parse_rcsp_frame(frame)
            except ValueError as exc:
                self.rep.detail(f"Dropping malformed RCSP frame: {exc}")
                continue
            self.queue.put_nowait((status, sn, opcode, payload))

    async def start(self) -> None:
        await self.client.start_notify(CHAR_NOTIFY, self._handler)
        self._started = True

    async def close(self) -> None:
        if self._started:
            self._started = False
            try:
                await self.client.stop_notify(CHAR_NOTIFY)
            except Exception:
                pass

    async def send(
        self,
        opcode: int,
        payload: bytes = b"",
        *,
        expect: bool = True,
        timeout: float = 10.0,
    ):
        sn = self.sn
        self.sn = (self.sn + 1) & 0xFF
        frame = build_rcsp_frame(opcode, payload, sn)
        await self.client.write_gatt_char(CHAR_WRITE, frame, response=True)
        if not expect:
            return None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"RCSP timeout waiting for opcode {opcode:#04x}")
            status, rsn, ropcode, rpayload = await asyncio.wait_for(
                self.queue.get(), timeout=remaining
            )
            if ropcode == opcode:
                if rsn != sn:
                    self.rep.detail(
                        f"RCSP sequence mismatch (sent {sn}, got {rsn}) for opcode {opcode:#04x}"
                    )
                if status not in (0, 1):
                    self.rep.detail(f"RCSP status {status} for opcode {opcode:#04x}")
                return status, rsn, ropcode, rpayload
            self.rep.detail(
                f"Ignoring RCSP frame status={status} sn={rsn} opcode={ropcode:#04x}"
            )


async def identify_jieli_chip(client) -> Optional[str]:
    rep = Reporter()
    session = _RcspSession(client, rep)
    try:
        await session.start()
        _, _, _, payload = await session.send(CMD_GET_TARGET_INFO, timeout=4.0)
        info = parse_target_info(payload)
        if info.get("name"):
            return info["name"]
        if info.get("raw"):
            return info["raw"][:32]
    except Exception:
        return None
    finally:
        await session.close()
    return None


async def run_jieli_upgrade(
    client,
    firmware_path: Path,
    verbose: bool = False,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 10.0,
    poll_interval: float = 1.0,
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
    total_len = len(firmware)
    session = _RcspSession(client, rep)
    in_update = False

    async def safe_exit() -> None:
        try:
            await session.send(CMD_OTA_EXIT, expect=False)
        except Exception:
            pass

    try:
        await session.start()

        rep.info("Getting device info...")
        try:
            _, _, _, payload = await session.send(CMD_GET_TARGET_INFO, timeout=timeout)
            if payload:
                info = parse_target_info(payload)
                if info.get("name"):
                    rep.detail(f"Device name: {info['name']}")
                if info.get("strings"):
                    rep.detail(f"Info strings: {', '.join(info['strings'][:4])}")
                else:
                    rep.detail(f"Info raw: {payload.hex()}")
        except asyncio.TimeoutError:
            rep.warn("Device did not answer GetTargetInfo; continuing.")

        rep.info("Checking if device can update...")
        _, _, _, payload = await session.send(CMD_OTA_INQUIRE, timeout=timeout)
        if payload and payload[0] != 0:
            rep.error(
                f"Refused (reason: {payload[0]}). Low battery, wrong product, or in progress."
            )
            await safe_exit()
            return False

        rep.info("Entering update mode...")
        _, _, _, payload = await session.send(CMD_OTA_ENTER, timeout=timeout)
        if not payload or payload[0] != 1:
            rep.error("Failed to enter update mode.")
            return False
        in_update = True

        rep.info(f"Notifying firmware size: {total_len} bytes...")
        await session.send(
            CMD_OTA_NOTIFY_SIZE, struct.pack("<II", total_len, 0), timeout=timeout
        )

        rep.info("Checking resume offset...")
        _, _, _, payload = await session.send(CMD_OTA_GET_OFFSET, timeout=timeout)
        offset = struct.unpack_from("<I", payload)[0] if len(payload) >= 4 else 0
        chunk_size = struct.unpack_from("<H", payload, 4)[0] if len(payload) >= 6 else 128
        mtu = effective_mtu(client)
        # RCSP frame overhead around a block payload is 12 bytes, and an ATT
        # write can carry at most MTU-3 bytes.
        max_chunk = max(1, mtu - 15)
        if chunk_size <= 0:
            chunk_size = max_chunk
        chunk_size = max(1, min(chunk_size, max_chunk))
        if offset > total_len:
            rep.error(f"Device resume offset {offset} exceeds image size {total_len}.")
            await safe_exit()
            return False
        if offset:
            rep.info(f"Resuming from offset {offset}")

        rep.info(f"Streaming firmware ({total_len} bytes, chunk={chunk_size})...")
        stalls = 0
        iterations = 0
        max_iterations = (total_len // max(1, chunk_size) + 1) * 25 + 1000
        while offset < total_len:
            iterations += 1
            if iterations > max_iterations:
                rep.error("Too many retries while streaming firmware.")
                await safe_exit()
                return False
            chunk = firmware[offset:offset + chunk_size]
            _, _, _, rsp = await session.send(
                CMD_OTA_SEND_BLOCK,
                struct.pack("<I", offset) + chunk,
                timeout=timeout,
            )
            expected = offset + len(chunk)
            if len(rsp) >= 4:
                confirmed = struct.unpack_from("<I", rsp)[0]
                if confirmed != expected:
                    if confirmed == offset:
                        stalls += 1
                        if stalls > 5:
                            rep.error(f"Device is not advancing (stuck at offset {offset}).")
                            await safe_exit()
                            return False
                        rep.detail(f"Device asked to resend block at offset {offset}")
                        continue
                    if confirmed > total_len:
                        rep.error(f"Device requested offset {confirmed} beyond image size.")
                        await safe_exit()
                        return False
                    stalls = 0
                    rep.detail(f"Device confirmed offset {confirmed}, resuming from there")
                    offset = confirmed
                    continue
                offset = expected
                stalls = 0
            else:
                offset = expected
                stalls = 0
            rep.progress(offset, total_len)

        rep.info("Waiting for verification...")
        verified = False
        for _ in range(30):
            _, _, _, rsp = await session.send(CMD_OTA_REFRESH, timeout=timeout)
            if rsp and rsp[0] != 0:
                verified = True
                break
            await asyncio.sleep(poll_interval)
        if not verified:
            rep.error("Device did not report successful firmware verification.")
            await safe_exit()
            return False

        rep.info("Rebooting...")
        try:
            await session.send(CMD_REBOOT, b"\x00", expect=False)
        except Exception as exc:
            rep.detail(f"Reboot write returned: {exc}")
        try:
            await session.send(CMD_OTA_EXIT, expect=False)
        except Exception:
            pass
        in_update = False
        rep.success("JieLi OTA complete.")
        return True
    except asyncio.TimeoutError as exc:
        rep.error(str(exc) or "Timed out waiting for the watch.")
        if in_update:
            await safe_exit()
        return False
    except Exception as exc:
        rep.error(f"JieLi OTA error: {exc}")
        if in_update:
            await safe_exit()
        return False
    finally:
        await session.close()
