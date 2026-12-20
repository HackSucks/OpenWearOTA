import struct
import zipfile
from pathlib import Path

import pytest

from openwearota.firmware import (
    FirmwareError,
    inspect_firmware,
    parse_intel_hex,
    parse_onmicro_package,
    read_firmware_bytes,
)


def _realsil_image(body: bytes, *, offset=0, sig=0x1234, ver=0x0102, chk=0xABCD, flag=0):
    header = struct.pack("<HHHHHBB", offset, sig, ver, chk, len(body) // 4, flag, 0)
    return header + body


def test_parse_intel_hex_flat_and_gap_fill(tmp_path):
    text = "\n".join([
        ":020000000102FB",
        ":020010000304E7",
        ":00000001FF",
    ])
    data, base = parse_intel_hex(text)
    assert base == 0
    assert data == b"\x01\x02" + b"\xff" * 14 + b"\x03\x04"
    p = tmp_path / "fw.hex"
    p.write_text(text)
    assert read_firmware_bytes(p) == data


def test_parse_intel_hex_extended_linear_address(tmp_path):
    text = ":020000040001F9\n:02001000AABB99\n:00000001FF\n"
    # checksum: 02+00+10+00+AA+BB = 0x177 -> 0x89? compute properly
    # 02+00+10+00+AA+BB = 0x177; low byte 0x77; 0x100-0x77 = 0x89
    text = ":020000040001F9\n:02001000AABB89\n:00000001FF\n"
    data, base = parse_intel_hex(text)
    assert base == 0x10010
    assert data == b"\xAA\xBB"
    p = tmp_path / "fw.hex"
    p.write_text(text)
    info = inspect_firmware(p)
    assert info.kind == "intel-hex"
    assert info.base_address == 0x10010
    assert any("base address" in w for w in info.warnings)


def test_parse_intel_hex_rejects_bad_checksum():
    with pytest.raises(FirmwareError):
        parse_intel_hex(":02000000010200\n:00000001FF\n")


def test_inspect_telink_and_slb(tmp_path):
    p = tmp_path / "fw.bin"
    p.write_bytes(b"\x00\x00\x11\x22\x33\x44" + b"\x00" * 10)
    info = inspect_firmware(p, "telink")
    assert info.ok
    assert info.metadata["telink_version"] == "11223344"

    res = tmp_path / "res_00110000.bin"
    res.write_bytes(b"\x01" * 64)
    info = inspect_firmware(res, "shb_slb")
    assert info.ok
    assert info.metadata["slb_res_addr"] == 0x00110000

    secure = tmp_path / "watch_hexe16.bin"
    secure.write_bytes(b"\x01" * 64)
    info = inspect_firmware(secure, "shb_slb")
    assert not info.ok
    assert any("hexe16" in e for e in info.errors)


def test_inspect_realsil_header(tmp_path):
    p = tmp_path / "rtk.bin"
    p.write_bytes(_realsil_image(b"\x55" * 40))
    info = inspect_firmware(p, "realsil")
    assert info.ok
    hdr = info.metadata["realsil_header"]
    assert hdr["signature"] == 0x1234
    assert hdr["body_size"] == 40

    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"\x00" * 12 + b"\x01" * 4)
    info = inspect_firmware(bad, "realsil")
    assert not info.ok


def test_inspect_beken_min_size(tmp_path):
    p = tmp_path / "bk.bin"
    p.write_bytes(b"\x00" * 16)
    info = inspect_firmware(p, "beken")
    assert not info.ok
    assert any("32" in e for e in info.errors)


def test_onmicro_zip_package(tmp_path):
    zpath = tmp_path / "onmicro.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("app_main.bin", b"\x10" * 100)
        zf.writestr("cfg_default.bin", b"\x20" * 50)
        zf.writestr("user_data.bin", b"\x30" * 25)
        zf.writestr("readme.txt", "ignore me")
    pkg = parse_onmicro_package(zpath)
    assert pkg.is_zip
    assert set(pkg.slots) == {"app", "cfg", "user"}
    assert len(pkg.slots["app"]) == 100
    assert pkg.sources["cfg"] == "cfg_default.bin"

    info = inspect_firmware(zpath, "onmicro")
    assert info.ok
    assert info.metadata["slots"]["app"] == 100
    assert info.kind == "onmicro-zip"

    raw = tmp_path / "raw.bin"
    raw.write_bytes(b"\xAA" * 10)
    pkg = parse_onmicro_package(raw)
    assert pkg.slots == {"app": b"\xAA" * 10}


def test_empty_and_missing_files(tmp_path):
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    info = inspect_firmware(empty)
    assert not info.ok
    info = inspect_firmware(tmp_path / "missing.bin")
    assert not info.ok
