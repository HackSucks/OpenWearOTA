from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional


@dataclass
class FakeChar:
    uuid: str
    properties: list[str] = field(default_factory=lambda: ["read", "write", "notify"])
    description: str = ""


@dataclass
class FakeService:
    uuid: str
    characteristics: list[FakeChar] = field(default_factory=list)
    description: str = ""


class FakeClient:
    """Minimal async BLE client double for protocol tests."""

    def __init__(
        self,
        services: Optional[list[FakeService]] = None,
        *,
        on_write: Optional[Callable[[str, bytes, bool], None]] = None,
        mtu_size: int = 247,
        read_values: Optional[dict[str, bytes]] = None,
    ) -> None:
        self.services = services or []
        self.on_write = on_write
        self.mtu_size = mtu_size
        self.read_values = read_values or {}
        self.is_connected = True
        self.writes: list[tuple[str, bytes, bool]] = []
        self.notify_callbacks: dict[str, Callable] = {}
        self.started_notify: list[str] = []
        self.stopped_notify: list[str] = []
        self.disconnected = False
        self.mtu_requests: list[int] = []

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False
        self.disconnected = True

    async def request_mtu(self, mtu):
        self.mtu_requests.append(mtu)
        return self.mtu_size

    async def start_notify(self, uuid, callback):
        self.notify_callbacks[uuid.lower()] = callback
        self.started_notify.append(uuid.lower())

    async def stop_notify(self, uuid):
        self.notify_callbacks.pop(uuid.lower(), None)
        self.stopped_notify.append(uuid.lower())

    async def write_gatt_char(self, uuid, data, response=False):
        raw = bytes(data)
        self.writes.append((uuid.lower(), raw, response))
        if self.on_write:
            self.on_write(uuid.lower(), raw, response)

    async def read_gatt_char(self, uuid):
        key = uuid.lower()
        if key in self.read_values:
            return self.read_values[key]
        raise KeyError(key)

    def notify(self, uuid, data: bytes):
        cb = self.notify_callbacks.get(uuid.lower())
        if cb is not None:
            cb(None, bytearray(data))
        return cb is not None

    def writes_to(self, uuid: str) -> list[tuple[bytes, bool]]:
        key = uuid.lower()
        return [(data, resp) for u, data, resp in self.writes if u == key]
