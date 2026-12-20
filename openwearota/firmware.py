"""Firmware file loading, format conversion and pre-flight inspection.

OpenWearOTA can flash raw ``.bin`` images, Intel HEX (``.hex``/``.hex4``/
``.hex16``) images, and OnMicro ``.zip`` firmware packages.  The helpers here
normalise those formats and surface family-specific warnings *before* anything
is written to a watch.
"""
from __future__ import annotations

import re
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

RES_CONFIG_RE = re.compile(r"(?i)res_([0-9a-f]{8})\.bin$")


class FirmwareError(ValueError):
    """Raised when a firmware file cannot be parsed."""


# ── Intel HEX ────────────────────────────────────────────────────────────────

def parse_intel_hex(text: str) -> tuple[bytes, int]:
    """Parse Intel HEX into ``(contiguous_bytes, base_address)``.

    Gaps between data records are filled with ``0xFF`` (erased flash) and a
    warning is available through :func:`inspect_firmware`.  Returns the data
    and the lowest absolute address seen.
    """
    segments: list[tuple[int, bytearray]] = []
    upper = 0
    saw_eof = False

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise FirmwareError(f"Intel HEX line {lineno}: missing ':' start code")
        try:
            record = bytes.fromhex(line[1:])
        except ValueError as exc:
            raise FirmwareError(f"Intel HEX line {lineno}: invalid hex digits") from exc
        if len(record) < 5:
            raise FirmwareError(f"Intel HEX line {lineno}: record too short")
        count = record[0]
        if len(record) != count + 5:
            raise FirmwareError(f"Intel HEX line {lineno}: byte count mismatch")
        addr = (record[1] << 8) | record[2]
        rtype = record[3]
        data = record[4:4 + count]
        checksum = record[-1]
        if (sum(record[:-1]) + checksum) & 0xFF != 0:
            raise FirmwareError(f"Intel HEX line {lineno}: bad checksum")

        if rtype == 0x00:  # data
            segments.append((upper + addr, bytearray(data)))
        elif rtype == 0x01:  # EOF
            saw_eof = True
            break
        elif rtype == 0x02:  # extended segment address
            if count != 2:
                raise FirmwareError(f"Intel HEX line {lineno}: bad type-02 record")
            upper = ((data[0] << 8) | data[1]) << 4
        elif rtype == 0x03:  # start segment address (ignored)
            pass
        elif rtype == 0x04:  # extended linear address
            if count != 2:
                raise FirmwareError(f"Intel HEX line {lineno}: bad type-04 record")
            upper = ((data[0] << 8) | data[1]) << 16
        elif rtype == 0x05:  # start linear address (ignored)
            pass
        else:
            raise FirmwareError(f"Intel HEX line {lineno}: unsupported record type {rtype:#04x}")

    if not segments:
        raise FirmwareError("Intel HEX file contains no data records")
    if not saw_eof:
        # Many hand-edited HEX files omit EOF; accept but keep it deterministic.
        pass

    segments.sort(key=lambda item: item[0])
    base = segments[0][0]
    end = max(addr + len(data) for addr, data in segments)
    span = end - base
    if span > 32 * 1024 * 1024:
        raise FirmwareError("Intel HEX image spans more than 32 MiB; refusing to flatten")
    out = bytearray(b"\xFF" * span)
    for addr, data in segments:
        start = addr - base
        out[start:start + len(data)] = data
    return bytes(out), base


def read_firmware_bytes(path: Path) -> bytes:
    """Load a ``.bin`` or Intel HEX firmware file as a flat byte string."""
    path = Path(path)
    if not path.is_file():
        raise FirmwareError(f"Firmware file not found: {path}")
    suffix = path.suffix.lower()
    if suffix in (".hex", ".hex4", ".hex16", ".ihex"):
        text = path.read_text(encoding="ascii", errors="replace")
        data, _base = parse_intel_hex(text)
        return data
    if suffix == ".zip":
        raise FirmwareError("ZIP firmware packages must be unpacked by the OnMicro driver")
    return path.read_bytes()


# ── OnMicro packages ─────────────────────────────────────────────────────────

ONMICRO_SLOT_PREFIXES = {
    "app": "app_",
    "cfg": ("cfg_", "config_"),
    "patch": "patch_",
    "user": "user_",
}


@dataclass
class OnMicroPackage:
    slots: dict[str, bytes] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    is_zip: bool = False

    @property
    def slot_names(self) -> list[str]:
        return list(self.slots.keys())


def _slot_for_name(name: str) -> Optional[str]:
    base = Path(name).name.lower()
    for slot, prefixes in ONMICRO_SLOT_PREFIXES.items():
        if isinstance(prefixes, str):
            prefixes = (prefixes,)
        if any(base.startswith(p) for p in prefixes) and base.endswith(".bin"):
            return slot
    return None


def parse_onmicro_package(path: Path) -> OnMicroPackage:
    """Load a raw OnMicro ``.bin`` or a FitPro-style multi-slot ``.zip``."""
    path = Path(path)
    if not path.is_file():
        raise FirmwareError(f"Firmware file not found: {path}")
    if path.suffix.lower() != ".zip":
        return OnMicroPackage(
            slots={"app": read_firmware_bytes(path)},
            sources={"app": path.name},
            is_zip=False,
        )
    pkg = OnMicroPackage(is_zip=True)
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                slot = _slot_for_name(info.filename)
                if slot is None:
                    continue
                if info.file_size > 16 * 1024 * 1024:
                    raise FirmwareError(f"ZIP member too large: {info.filename}")
                data = zf.read(info)
                if slot in pkg.slots:
                    # Keep the largest image if the archive has duplicates.
                    if len(data) > len(pkg.slots[slot]):
                        pkg.slots[slot] = data
                        pkg.sources[slot] = info.filename
                else:
                    pkg.slots[slot] = data
                    pkg.sources[slot] = info.filename
    except zipfile.BadZipFile as exc:
        raise FirmwareError(f"Not a valid ZIP archive: {path}") from exc
    if not pkg.slots:
        raise FirmwareError(
            "ZIP contains no recognised OnMicro slots "
            "(expected app_*.bin / cfg_*.bin / patch_*.bin / user_*.bin)"
        )
    return pkg


# ── Inspection ───────────────────────────────────────────────────────────────

@dataclass
class FirmwareInfo:
    path: Path
    size: int
    kind: str
    data: Optional[bytes] = None
    base_address: Optional[int] = None
    metadata: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _looks_like_realsil_header(raw: bytes) -> Optional[dict]:
    if len(raw) < 12:
        return None
    offset, signature, version, checksum, length = struct.unpack_from("<HHHHH", raw, 0)
    body_size = (length & 0xFFFF) * 4
    if body_size == 0 or body_size > len(raw) - 12:
        return None
    return {
        "offset": offset,
        "signature": signature,
        "version": version,
        "checksum": checksum,
        "length_words": length,
        "body_size": body_size,
        "ota_flag": raw[10],
        "reserved_8": raw[11],
    }


def inspect_firmware(path: Path, family: Optional[str] = None) -> FirmwareInfo:
    """Parse and sanity-check a firmware file for a given chip family."""
    path = Path(path)
    info = FirmwareInfo(path=path, size=0, kind="unknown")
    if not path.is_file():
        info.errors.append(f"File not found: {path}")
        return info
    info.size = path.stat().st_size
    if info.size == 0:
        info.errors.append("Firmware file is empty")
        return info
    info.kind = path.suffix.lower().lstrip(".") or "bin"
    name_lower = path.name.lower()

    try:
        if path.suffix.lower() == ".zip":
            pkg = parse_onmicro_package(path)
            info.metadata["slots"] = {slot: len(data) for slot, data in pkg.slots.items()}
            info.metadata["slot_sources"] = dict(pkg.sources)
            info.metadata["is_zip"] = True
            info.kind = "onmicro-zip"
            if family and family != "onmicro":
                info.warnings.append(
                    "ZIP firmware packages are an OnMicro format; this watch is not OnMicro."
                )
        elif path.suffix.lower() in (".hex", ".hex4", ".hex16", ".ihex"):
            text = path.read_text(encoding="ascii", errors="replace")
            data, base = parse_intel_hex(text)
            info.data = data
            info.base_address = base
            info.kind = "intel-hex"
            info.metadata["flat_size"] = len(data)
            if base:
                info.warnings.append(
                    f"Intel HEX base address is {base:#010x}; OTA drivers send a flat image "
                    "and ignore the original load address."
                )
            if "hexe16" in name_lower:
                info.warnings.append(
                    "Secure (hexe16) firmware requires the per-product AES key and cannot be flashed."
                )
        else:
            raw = path.read_bytes()
            info.data = raw
            info.kind = "bin"
            if "hexe16" in name_lower:
                info.warnings.append(
                    "Secure (hexe16) firmware requires the per-product AES key and cannot be flashed."
                )
    except FirmwareError as exc:
        info.errors.append(str(exc))
        return info

    # Common warnings.
    if info.data is not None and len(info.data) == 0:
        info.errors.append("Firmware image contains no bytes")

    # Filename-based SLB resource config address.
    if RES_CONFIG_RE.search(path.name):
        info.metadata["slb_res_addr"] = int(RES_CONFIG_RE.search(path.name).group(1), 16)

    # Family-specific checks.
    raw_for_headers = info.data
    if raw_for_headers is None and path.suffix.lower() == ".zip":
        raw_for_headers = None

    if family == "telink" and info.data is not None:
        if len(info.data) < 6:
            info.warnings.append("Image is shorter than 6 bytes; Telink version field is missing.")
        else:
            info.metadata["telink_version"] = info.data[2:6].hex().upper()
    elif family == "realsil":
        if path.suffix.lower() == ".zip":
            info.errors.append("Realsil firmware must be a .bin with a 12-byte header, not a ZIP.")
        elif info.data is not None:
            hdr = _looks_like_realsil_header(info.data)
            if hdr is None:
                info.errors.append(
                    "Not a valid Realsil .bin: missing/invalid 12-byte header "
                    "(body length exceeds file size)."
                )
            else:
                info.metadata["realsil_header"] = hdr
                extra = len(info.data) - 12 - hdr["body_size"]
                if extra > 0:
                    info.warnings.append(
                        f"Realsil header declares {hdr['body_size']} body bytes; "
                        f"{extra} trailing bytes will be ignored."
                    )
                if hdr["body_size"] > 100 * 1024:
                    info.metadata["big_image_skip"] = True
    elif family == "shb_slb":
        if "hexe16" in name_lower:
            info.errors.append("AES-secured hexe16 firmware cannot be flashed without the product key.")
        if path.suffix.lower() in (".hex", ".hex4", ".hex16", ".ihex"):
            info.warnings.append(
                "SLB flat-bin protocol expects raw .bin data; the Intel HEX file will be flattened."
            )
    elif family == "onmicro":
        if path.suffix.lower() != ".zip" and path.suffix.lower() != ".bin":
            info.warnings.append("OnMicro firmware is normally a .bin or FitPro .zip package.")
        if path.suffix.lower() == ".zip":
            slots = info.metadata.get("slots", {})
            if "app" not in slots:
                info.warnings.append("OnMicro ZIP has no app_*.bin slot; only auxiliary slots present.")
    elif family == "beken":
        if info.data is not None and len(info.data) < 32:
            info.errors.append("Beken OTA requires at least the first 32 header bytes of firmware.")
    elif family == "jieli" and info.data is not None and len(info.data) < 16:
        info.warnings.append("Firmware image is unusually small (<16 bytes).")

    if info.size > 8 * 1024 * 1024:
        info.warnings.append("Firmware is larger than 8 MiB; most supported watches have far less flash.")

    return info


def describe_firmware(info: FirmwareInfo) -> list[tuple[str, str]]:
    """Return human-readable ``(label, value)`` rows for UI/CLI display."""
    rows: list[tuple[str, str]] = [
        ("Path", str(info.path)),
        ("Size", f"{info.size} bytes ({info.size / 1024:.1f} KiB)"),
        ("Format", info.kind),
    ]
    if info.base_address is not None:
        rows.append(("Load address", f"{info.base_address:#010x}"))
    if info.data is not None and info.kind != "intel-hex":
        rows.append(("Flat size", f"{len(info.data)} bytes"))
    md = info.metadata
    if "telink_version" in md:
        rows.append(("Telink version bytes", md["telink_version"]))
    if "slb_res_addr" in md:
        rows.append(("SLB resource address", f"{md['slb_res_addr']:#010x}"))
    if "realsil_header" in md:
        h = md["realsil_header"]
        rows.append((
            "Realsil header",
            f"offset={h['offset']:#06x} sig={h['signature']:#06x} ver={h['version']:#06x} "
            f"chk={h['checksum']:#06x} body={h['body_size']}B",
        ))
        if md.get("big_image_skip"):
            rows.append(("Big-image skip", "yes (>100 KiB workaround will be applied)"))
    if "slots" in md:
        rows.append(("OnMicro slots", ", ".join(f"{k}={v}B" for k, v in md["slots"].items())))
    return rows
