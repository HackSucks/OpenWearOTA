import asyncio
import struct
from pathlib import Path

from openwearota.drivers import realsil
from openwearota.drivers.realsil import (
    BIN_HEADER_SIZE,
    DFU_CONTROL_PT_UUID,
    DFU_DATA_UUID,
    DFU_SERVICE_UUID,
    OP_ACTIVE_IMAGE_RESET,
    OP_CONNECTION_PARAMETER_UPDATE,
    OP_RECEIVE_FW_IMAGE,
    OP_REPORT_RECEIVED_IMAGE_INFO,
    OP_RESET,
    OP_START_DFU,
    OP_VALIDATE_FW_IMAGE,
    OTA_SERVICE_UUID_NEW,
    BinHeader,
    build_conn_param_update,
    build_receive_fw_image,
    build_report_image_info,
    build_start_dfu,
    build_validate,
    enter_realsil_ota_mode,
)
from fake_ble import FakeChar, FakeClient, FakeService


def _image(body: bytes, *, offset=0, sig=0x1234, ver=0x0102, chk=0xABCD, flag=0):
    header = struct.pack("<HHHHHBB", offset, sig, ver, chk, len(body) // 4, flag, 0)
    return header + body


def _both_services():
    return [
        FakeService(DFU_SERVICE_UUID, [
            FakeChar(DFU_CONTROL_PT_UUID, ["write", "notify"]),
            FakeChar(DFU_DATA_UUID, ["write"]),
        ]),
    ]


def test_command_builders():
    conn = build_conn_param_update()
    assert len(conn) == 9
    op, imin, imax, lat, timeout = struct.unpack("<BHHHH", conn)
    assert op == OP_CONNECTION_PARAMETER_UPDATE
    assert (imin, imax, lat, timeout) == (0x0006, 0x0011, 0x0000, 500)

    assert build_report_image_info(0x1234) == struct.pack("<BH", 0x06, 0x1234)
    assert len(build_validate(0x1234)) == 3
    assert build_receive_fw_image(0x1234, 0) == struct.pack("<BHI", 0x02, 0x1234, 12)
    assert build_receive_fw_image(0x1234, 20) == struct.pack("<BHI", 0x02, 0x1234, 20)


def test_bin_header_and_start_dfu():
    raw = _image(b"\x00" * 40)
    hdr = BinHeader(raw)
    assert hdr.offset == 0
    assert hdr.signature == 0x1234
    assert hdr.version == 0x0102
    assert hdr.checksum == 0xABCD
    assert hdr.body_size == 40

    plain = build_start_dfu(hdr, encrypt=False)
    assert len(plain) == 17
    assert plain[0] == OP_START_DFU
    assert plain[1:] == struct.pack("<HHHHHBB", 0, 0x1234, 0x0102, 0xABCD, 10, 0, 0) + b"\x00" * 4

    enc = build_start_dfu(hdr)
    assert len(enc) == 17
    assert enc[0] == OP_START_DFU
    assert enc[1:] != plain[1:]
    # Deterministic AES-256-ECB with the SDK default key.
    assert enc == build_start_dfu(hdr, encrypt=True, key=realsil.DEFAULT_AES_KEY)
    assert len(realsil.DEFAULT_AES_KEY) == 32


def test_dfu_transfer_success(tmp_path):
    body = bytes(range(40))
    fw = tmp_path / "rtk.bin"
    fw.write_bytes(_image(body))

    writes_cp = []
    data_bytes = bytearray()

    def handler(uuid, data, response):
        if uuid == DFU_CONTROL_PT_UUID:
            writes_cp.append(data)
            op = data[0]
            if op == OP_CONNECTION_PARAMETER_UPDATE:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
            elif op == OP_REPORT_RECEIVED_IMAGE_INFO:
                payload = bytes([0x10, op, 0x01]) + struct.pack("<HI", 0x0102, 0)
                client.notify(DFU_CONTROL_PT_UUID, payload)
            elif op == OP_START_DFU:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
            elif op == OP_VALIDATE_FW_IMAGE:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
        elif uuid == DFU_DATA_UUID:
            data_bytes.extend(data)

    client = FakeClient(_both_services(), on_write=handler, mtu_size=247)
    ok = asyncio.run(realsil.run_realsil_upgrade(client, fw, timeout=1.0))
    assert ok
    assert bytes(data_bytes) == body
    ops = [w[0] for w in writes_cp]
    assert ops[0] == OP_CONNECTION_PARAMETER_UPDATE
    assert OP_REPORT_RECEIVED_IMAGE_INFO in ops
    assert OP_START_DFU in ops
    assert OP_RECEIVE_FW_IMAGE in ops
    assert OP_VALIDATE_FW_IMAGE in ops
    assert ops[-1] == OP_ACTIVE_IMAGE_RESET
    assert DFU_CONTROL_PT_UUID in client.stopped_notify


def test_dfu_resume_skips_start_dfu(tmp_path):
    body = bytes(range(40))
    fw = tmp_path / "rtk.bin"
    fw.write_bytes(_image(body))
    data_bytes = bytearray()
    writes_cp = []

    def handler(uuid, data, response):
        if uuid == DFU_CONTROL_PT_UUID:
            writes_cp.append(data)
            op = data[0]
            if op == OP_CONNECTION_PARAMETER_UPDATE:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
            elif op == OP_REPORT_RECEIVED_IMAGE_INFO:
                # Resume offset 22 = header 12 + 10 body bytes.
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]) + struct.pack("<HI", 1, 22))
            elif op == OP_VALIDATE_FW_IMAGE:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
        elif uuid == DFU_DATA_UUID:
            data_bytes.extend(data)

    client = FakeClient(_both_services(), on_write=handler, mtu_size=247)
    ok = asyncio.run(realsil.run_realsil_upgrade(client, fw, timeout=1.0))
    assert ok
    assert OP_START_DFU not in [w[0] for w in writes_cp]
    receive = [w for w in writes_cp if w[0] == OP_RECEIVE_FW_IMAGE][0]
    assert struct.unpack_from("<I", receive, 3)[0] == 22
    assert bytes(data_bytes) == body[10:]


def test_dfu_validate_failure_sends_reset(tmp_path):
    body = bytes(range(40))
    fw = tmp_path / "rtk.bin"
    fw.write_bytes(_image(body))
    writes_cp = []

    def handler(uuid, data, response):
        if uuid != DFU_CONTROL_PT_UUID:
            return
        writes_cp.append(data)
        op = data[0]
        if op == OP_CONNECTION_PARAMETER_UPDATE:
            client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
        elif op == OP_REPORT_RECEIVED_IMAGE_INFO:
            client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]) + struct.pack("<HI", 1, 0))
        elif op == OP_START_DFU:
            client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
        elif op == OP_VALIDATE_FW_IMAGE:
            client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x06]))  # CRC error

    client = FakeClient(_both_services(), on_write=handler, mtu_size=247)
    ok = asyncio.run(realsil.run_realsil_upgrade(client, fw, timeout=1.0))
    assert not ok
    ops = [w[0] for w in writes_cp]
    assert OP_RESET in ops
    assert OP_ACTIVE_IMAGE_RESET not in ops


def test_app_mode_handover(tmp_path):
    fw = tmp_path / "rtk.bin"
    fw.write_bytes(_image(b"\x00" * 40))
    services = [
        FakeService(OTA_SERVICE_UUID_NEW, [FakeChar(realsil.OTA_RESET_CHAR_UUID, ["write"])]),
    ]
    client = FakeClient(services)
    ok = asyncio.run(realsil.run_realsil_upgrade(client, fw, timeout=1.0))
    assert ok is False
    assert client.writes_to(realsil.OTA_RESET_CHAR_UUID) == [(b"\x01", False)]


def test_public_enter_ota_mode():
    services = [
        FakeService(OTA_SERVICE_UUID_NEW, [FakeChar(realsil.OTA_RESET_CHAR_UUID, ["write"])]),
    ]
    client = FakeClient(services)
    assert asyncio.run(enter_realsil_ota_mode(client)) is True
    assert client.writes_to(realsil.OTA_RESET_CHAR_UUID) == [(b"\x01", False)]


def test_big_image_skip(tmp_path):
    body_len = 150000
    body = b"\x55" * 104000 + b"\xAA" * (143372 - 104000) + b"\x55" * (body_len - 143372)
    fw = tmp_path / "big.bin"
    fw.write_bytes(_image(body))
    data_bytes = bytearray()

    def handler(uuid, data, response):
        if uuid == DFU_CONTROL_PT_UUID:
            op = data[0]
            if op == OP_CONNECTION_PARAMETER_UPDATE:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
            elif op == OP_REPORT_RECEIVED_IMAGE_INFO:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]) + struct.pack("<HI", 1, 0))
            elif op == OP_START_DFU:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
            elif op == OP_VALIDATE_FW_IMAGE:
                client.notify(DFU_CONTROL_PT_UUID, bytes([0x10, op, 0x01]))
        elif uuid == DFU_DATA_UUID:
            data_bytes.extend(data)

    client = FakeClient(_both_services(), on_write=handler, mtu_size=247)
    ok = asyncio.run(realsil.run_realsil_upgrade(client, fw, timeout=1.0, big_image_skip=True))
    assert ok
    sent = bytes(data_bytes)
    assert len(sent) == body_len - (143372 - 104000)
    assert sent == body[:104000] + body[143372:]
    assert b"\xAA" not in sent
