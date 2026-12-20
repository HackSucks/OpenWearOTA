"""BLE-UART bridge (Nordic UART Service / custom characteristic pairs)."""
from __future__ import annotations

import asyncio
import codecs
import sys
from typing import Callable, Optional

NUS_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
MTU_TARGET = 247
PACE_S = 0.02


def detect_uart_service(discovered_service_uuids: set[str]) -> bool:
    u = {x.lower() for x in discovered_service_uuids}
    return NUS_SERVICE.lower() in u or "6e40ff01-b5a3-f393-e0a9-e50e24dcca9e" in u


def parse_hex_input(text: str) -> bytes:
    """Parse a line of hex bytes (whitespace/commas/0x prefixes allowed)."""
    cleaned = (
        text.replace(",", " ").replace("0x", " ").replace("0X", " ")
    )
    parts = cleaned.split()
    if len(parts) == 1 and len(parts[0]) % 2 == 0 and len(parts[0]) > 2:
        parts = [parts[0][i:i + 2] for i in range(0, len(parts[0]), 2)]
    try:
        return bytes(int(part, 16) for part in parts)
    except ValueError as exc:
        raise ValueError(f"Invalid hex input: {text!r}") from exc


class UartBridge:
    """Transparent BLE-UART session usable by both CLI and GUI."""

    def __init__(
        self,
        client,
        *,
        service_uuid: str = NUS_SERVICE,
        tx_uuid: str = NUS_TX,
        rx_uuid: str = NUS_RX,
        pace_s: float = PACE_S,
        on_data: Optional[Callable[[bytes], None]] = None,
        on_text: Optional[Callable[[str], None]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.client = client
        self.service_uuid = service_uuid
        self.tx_uuid = tx_uuid
        self.rx_uuid = rx_uuid
        self.pace_s = pace_s
        self.on_data = on_data
        self.on_text = on_text
        self._log = log
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._started = False

    def _rx_handler(self, _sender, data: bytearray) -> None:
        raw = bytes(data)
        if self.on_data:
            try:
                self.on_data(raw)
            except Exception:
                pass
        if self.on_text:
            try:
                text = self._decoder.decode(raw)
                if text:
                    self.on_text(text)
            except Exception:
                pass

    async def start(self) -> None:
        await self.client.start_notify(self.rx_uuid, self._rx_handler)
        self._started = True

    async def send(self, data: bytes) -> None:
        if not data:
            return
        try:
            await self.client.write_gatt_char(self.tx_uuid, data, response=False)
        except Exception:
            await self.client.write_gatt_char(self.tx_uuid, data, response=True)
        if self.pace_s > 0:
            await asyncio.sleep(self.pace_s)

    async def close(self) -> None:
        if self._started:
            self._started = False
            try:
                await self.client.stop_notify(self.rx_uuid)
            except Exception:
                pass


async def run_uart_bridge(
    client,
    service_uuid=NUS_SERVICE,
    tx_uuid=NUS_TX,
    rx_uuid=NUS_RX,
    pace_s=PACE_S,
    *,
    hex_mode: bool = False,
    log: Optional[Callable[[str], None]] = None,
    input_fn: Optional[Callable[[], str]] = None,
) -> None:
    """Interactive line-based BLE-UART bridge (Ctrl-C / EOF to exit)."""

    def _write_text(text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    bridge = UartBridge(
        client,
        service_uuid=service_uuid,
        tx_uuid=tx_uuid,
        rx_uuid=rx_uuid,
        pace_s=pace_s,
        on_text=_write_text,
        log=log,
    )
    mode = "hex" if hex_mode else "text"
    if log:
        log(f"UART bridge active ({mode} mode)  TX-> {tx_uuid}  RX<- {rx_uuid}")
    try:
        await bridge.start()
        loop = asyncio.get_running_loop()
        while True:
            if input_fn is not None:
                line = input_fn()
            else:
                line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            if hex_mode:
                try:
                    payload = parse_hex_input(line)
                except ValueError as exc:
                    if log:
                        log(str(exc))
                    continue
            else:
                payload = line.encode("utf-8")
                if not payload.endswith(b"\n") and input_fn is None:
                    payload += b"\n"
            await bridge.send(payload)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Exception as exc:
        if log:
            log(f"UART bridge error: {exc}")
    finally:
        await bridge.close()
        if log:
            log("UART bridge closed.")
