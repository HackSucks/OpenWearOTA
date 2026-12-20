import asyncio
import math
import struct
import zipfile
from pathlib import Path

from openwearota.crc import crc16_arc
from openwearota.drivers import beken, jieli, omnicro, phyplus, shb_slb, telink
from openwearota.uart import parse_hex_input
from fake_ble import FakeChar, FakeClient, FakeService


# ── Telink ───────────────────────────────────────────────────────────────────

def test_telink_success(tmp_path):
    fw = tmp_path / "fw.bin"
    data = bytes(range(40))
    fw.write_bytes(data)
    writes = []

    def handler(uuid, raw, response):
        writes.append(raw)
        if raw[0:2] == struct.pack("<H", math.ceil(len(data) / 16)):
            client.notify(telink.CHAR_OTA, b"\x00")

    client = FakeClient(on_write=handler, mtu_size=247)
    ok = asyncio.run(telink.run_telink_upgrade(client, fw, pace_ms=0, timeout=1.0))
    assert ok
    assert len(writes) == math.ceil(len(data) / 16) + 1
    assert all(len(w) == 20 for w in writes)
    assert client.started_notify == [telink.CHAR_OTA]


def test_telink_failure_status(tmp_path):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x01" * 32)

    def handler(uuid, raw, response):
        if raw[0:2] == struct.pack("<H", 2):
            client.notify(telink.CHAR_OTA, bytes([19]))

    client = FakeClient(on_write=handler)
    ok = asyncio.run(telink.run_telink_upgrade(client, fw, pace_ms=0, timeout=1.0))
    assert not ok
    assert telink.CHAR_OTA in client.stopped_notify


def test_telink_identify_reads_version_char():
    client = FakeClient(read_values={telink.CHAR_VERSION: bytes([0, 0, 0x11, 0x22, 0x33, 0x44])})
    assert asyncio.run(telink.identify_telink_chip(client)) == "11223344"


# ── PhyPlus ──────────────────────────────────────────────────────────────────

def test_phyplus_success(tmp_path):
    fw = tmp_path / "fw.bin"
    data = bytes(range(100))
    fw.write_bytes(data)
    data_sent = bytearray()
    commands = []

    def handler(uuid, raw, response):
        if uuid == phyplus.CHAR_COMMAND:
            commands.append(raw)
            if raw[0] == phyplus.PHY_CMD_START_OTA:
                client.notify(phyplus.CHAR_RESPONSE, bytes([0x00, phyplus.PHY_RSP_START_OTA]))
            elif raw[0] == phyplus.PHY_CMD_PARTITION_INFO:
                client.notify(phyplus.CHAR_RESPONSE, bytes([0x00, phyplus.PHY_RSP_PARTITION_INFO]))
        elif uuid == phyplus.CHAR_DATA:
            data_sent.extend(raw)
            client.notify(phyplus.CHAR_RESPONSE, bytes([0x00, phyplus.PHY_RSP_BLOCK_BURST]))

    client = FakeClient(on_write=handler, mtu_size=247)
    ok = asyncio.run(phyplus.run_phyplus_upgrade(client, fw, timeout=1.0))
    assert ok
    assert bytes(data_sent) == data
    assert commands[0][0] == phyplus.PHY_CMD_START_OTA
    assert commands[1][0] == phyplus.PHY_CMD_PARTITION_INFO
    part = commands[1][1:]
    idx, flash, run, size, checksum = struct.unpack("<BIIIH", part)
    assert (idx, flash, run, size) == (0, 0x11000000, 0x11000000, len(data))
    assert checksum == crc16_arc(data)


def test_phyplus_error_response(tmp_path):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x01" * 40)

    def handler(uuid, raw, response):
        if uuid == phyplus.CHAR_COMMAND and raw[0] == phyplus.PHY_CMD_START_OTA:
            client.notify(phyplus.CHAR_RESPONSE, bytes([100, phyplus.PHY_RSP_ERROR]))

    client = FakeClient(on_write=handler)
    assert asyncio.run(phyplus.run_phyplus_upgrade(client, fw, timeout=1.0)) is False


# ── JieLi ────────────────────────────────────────────────────────────────────

def _rcsp_request(raw: bytes):
    assert raw[:3] == jieli.PREFIX
    length = raw[3] | (raw[4] << 8)
    body = raw[5:5 + length]
    return body[0], body[1], body[2:]


def _rcsp_response(sn: int, opcode: int, payload: bytes = b"", status: int = 0) -> bytes:
    inner = bytes([status, sn, opcode]) + payload
    frame = bytearray(jieli.PREFIX)
    frame += struct.pack("<H", len(inner))
    frame += inner
    frame.append(jieli.END)
    return bytes(frame)


def test_jieli_success_and_fragment_reassembly(tmp_path):
    fw = tmp_path / "fw.bin"
    data = bytes(range(150))
    fw.write_bytes(data)
    blocks = []
    requests = []

    def handler(uuid, raw, response):
        sn, opcode, payload = _rcsp_request(raw)
        requests.append((opcode, len(raw)))
        reply_payload = b""
        if opcode == jieli.CMD_GET_TARGET_INFO:
            reply_payload = bytes([5]) + b"Watch"
        elif opcode == jieli.CMD_OTA_INQUIRE:
            reply_payload = b"\x00"
        elif opcode == jieli.CMD_OTA_ENTER:
            reply_payload = b"\x01"
        elif opcode == jieli.CMD_OTA_NOTIFY_SIZE:
            reply_payload = b"\x01"
        elif opcode == jieli.CMD_OTA_GET_OFFSET:
            reply_payload = struct.pack("<IH", 0, 64)
        elif opcode == jieli.CMD_OTA_SEND_BLOCK:
            offset = struct.unpack_from("<I", payload, 0)[0]
            chunk = payload[4:]
            blocks.append((offset, chunk))
            reply_payload = struct.pack("<I", offset + len(chunk))
        elif opcode == jieli.CMD_OTA_REFRESH:
            reply_payload = b"\x01"
        elif opcode in (jieli.CMD_REBOOT, jieli.CMD_OTA_EXIT):
            return
        frame = _rcsp_response(sn, opcode, reply_payload)
        # Simulate a fragmented BLE notification.
        client.notify(jieli.CHAR_NOTIFY, frame[:4])
        client.notify(jieli.CHAR_NOTIFY, frame[4:])

    client = FakeClient(on_write=handler, mtu_size=64)
    ok = asyncio.run(jieli.run_jieli_upgrade(client, fw, timeout=1.0, poll_interval=0.0))
    assert ok
    assert b"".join(chunk for _off, chunk in blocks) == data
    assert all(len(chunk) <= 64 - 15 for _off, chunk in blocks)
    assert all(length <= 64 - 3 for _op, length in requests)
    assert any(op == jieli.CMD_REBOOT for op, _ in requests)
    assert any(op == jieli.CMD_OTA_EXIT for op, _ in requests)


def test_jieli_refused_sends_exit(tmp_path):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x01" * 40)
    requests = []

    def handler(uuid, raw, response):
        sn, opcode, payload = _rcsp_request(raw)
        requests.append(opcode)
        if opcode == jieli.CMD_GET_TARGET_INFO:
            client.notify(jieli.CHAR_NOTIFY, _rcsp_response(sn, opcode, b"\x00"))
        elif opcode == jieli.CMD_OTA_INQUIRE:
            client.notify(jieli.CHAR_NOTIFY, _rcsp_response(sn, opcode, b"\x02"))
        elif opcode == jieli.CMD_OTA_EXIT:
            return

    client = FakeClient(on_write=handler)
    assert asyncio.run(jieli.run_jieli_upgrade(client, fw, timeout=1.0, poll_interval=0.0)) is False
    assert jieli.CMD_OTA_EXIT in requests


def test_jieli_stream_parser_multiple_and_resync():
    parser = jieli.RcspStreamParser()
    f1 = _rcsp_response(1, 0x03, b"abc")
    f2 = _rcsp_response(2, 0xE6, b"\x01")
    frames = parser.feed(b"\x00\xff" + f1 + f2[:3])
    assert frames == [f1]
    frames = parser.feed(f2[3:])
    assert frames == [f2]
    s, sn, op, payload = jieli.parse_rcsp_frame(f2)
    assert (s, sn, op, payload) == (0, 2, 0xE6, b"\x01")


# ── Beken ────────────────────────────────────────────────────────────────────

def _beken_request(raw: bytes):
    cmd, seq, payload = beken.parse_beken_frame(raw)
    return cmd, seq, payload


def test_beken_success_and_block_size_change(tmp_path):
    fw = tmp_path / "fw.bin"
    data = bytes(range(200))
    fw.write_bytes(data)
    blocks = []
    ack_seen = []
    state = {"first_block": True, "complete": False}

    def handler(uuid, raw, response):
        if uuid == beken.CHAR_IDENTIFY and response:
            cmd, seq, payload = _beken_request(raw)
            if cmd == beken.CMD_GET_VERSION:
                version_payload = bytes([0, 1, 2, 3, 4, 5, 1])
                client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_VERSION_REPLY, seq, version_payload))
            elif cmd == beken.CMD_OTA_REQUEST:
                payload = struct.pack("<IIH", 0, len(data), 128)
                client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_CAN_OTA_REPLY, seq, payload))
            elif cmd == beken.CMD_SEND_COMPLETE:
                client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_OTA_DONE, seq, b"\x00"))
            elif cmd == beken.CMD_ACK_BLOCK_LEN:
                ack_seen.append(seq)
        elif uuid == beken.CHAR_IDENTIFY and not response:
            cmd, seq, payload = _beken_request(raw)
            if cmd == beken.CMD_SEND_BLOCK:
                offset = struct.unpack_from("<I", payload, 0)[0]
                chunk = payload[4:]
                blocks.append((offset, chunk))
                if state["first_block"]:
                    state["first_block"] = False
                    ctrl = bytes([seq]) + b"\x00\x00\x00" + struct.pack("<H", 32) + b"\x00\x00"
                    client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_BLOCK_LEN_CHG, 42, ctrl))

    client = FakeClient(on_write=handler)
    ok = asyncio.run(beken.run_beken_upgrade(client, fw, timeout=1.0, pace_ms=0))
    assert ok
    assert ack_seen == [42]
    assert blocks[0] == (0, data[:128])
    assert all(len(chunk) <= 32 for off, chunk in blocks[1:])
    assert b"".join(chunk for _off, chunk in blocks) == data
    assert any(cmd == beken.CMD_REBOOT for cmd, _seq, _p in [_beken_request(r) for u, r, resp in client.writes if u == beken.CHAR_IDENTIFY and resp])


def test_beken_refused(tmp_path):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x01" * 40)

    def handler(uuid, raw, response):
        if not response:
            return
        cmd, seq, payload = _beken_request(raw)
        if cmd == beken.CMD_GET_VERSION:
            client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_VERSION_REPLY, seq, bytes(7)))
        elif cmd == beken.CMD_OTA_REQUEST:
            client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_CAN_OTA_REPLY, seq, b"\x01"))

    client = FakeClient(on_write=handler)
    assert asyncio.run(beken.run_beken_upgrade(client, fw, timeout=1.0)) is False


def test_beken_identify():
    def handler(uuid, raw, response):
        if uuid == beken.CHAR_IDENTIFY:
            cmd, seq, payload = _beken_request(raw)
            if cmd == beken.CMD_GET_VERSION:
                client.notify(beken.CHAR_BLOCK, beken.build_beken_frame(beken.CMD_VERSION_REPLY, seq, bytes([1, 2, 3, 4, 5, 6, 2])))

    client = FakeClient(on_write=handler)
    ident = asyncio.run(beken.identify_beken_chip(client))
    assert ident is not None and "lower/backup" in ident


# ── SHB/SLB ──────────────────────────────────────────────────────────────────

def _slb_notify(opcode: int, payload: bytes, seq: int = 0) -> bytes:
    return bytes([seq & 0x0F, opcode, 0x00, len(payload)]) + payload


def test_parse_slb_helpers():
    raw = bytearray(_slb_notify(shb_slb.OP_DATA_CHECK, b"\x00" + struct.pack("<I", 1234)))
    assert len(raw) == 4 + 5
    assert shb_slb.parse_slb_data_check(bytes(raw)) == 1234
    # payload[0:4] fallback
    raw2 = _slb_notify(shb_slb.OP_DATA_CHECK, struct.pack("<I", 77))
    assert shb_slb.parse_slb_data_check(raw2) == 77
    info = shb_slb.parse_slb_version_reply(_slb_notify(shb_slb.OP_RESPONSE_FW_VERSION, b"\x01\x02\x03\x04"))
    assert info["version"] == "01020304"
    req = shb_slb.build_upgrade_request(b"\x00" * 32, None)
    assert len(req) == 12
    assert req[0] == 0
    req2 = shb_slb.build_upgrade_request(b"\x00" * 32, 0x00110000)
    assert req2[0] == 1
    assert struct.unpack_from("<I", req2, 1)[0] == 0x00110000


def test_slb_upgrade_success(tmp_path):
    fw = tmp_path / "fw.bin"
    data = bytes(range(64))  # exactly one 4-frame burst at MTU 23 (chunk 16)
    fw.write_bytes(data)
    frames = []
    burst_size = 4
    pending = {"frames": 0, "bytes_in_burst": 0, "received": bytearray()}

    def handler(uuid, raw, response):
        if uuid == shb_slb.CHAR_WRITE_RSP:
            opcode = raw[1]
            if opcode == shb_slb.OP_REQUEST_FW_VERSION:
                client.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_RESPONSE_FW_VERSION, b"\x01\x02\x03\x04"))
            elif opcode == shb_slb.OP_UPGRADE_REQUEST:
                payload = bytes([1, 0, 0, 0, 0, burst_size - 1])
                client.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_UPGRADE_RESPONSE, payload))
            elif opcode == shb_slb.OP_SEND_COMPLETE:
                client.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_VERIFY_RESULT, b"\x01"))
        elif uuid == shb_slb.CHAR_WRITE_NORSP:
            frames.append(raw)
            n = raw[3]
            chunk = raw[4:4 + n]
            pending["frames"] += 1
            pending["received"].extend(chunk)
            if pending["frames"] == burst_size:
                offset = len(pending["received"])
                client.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_DATA_CHECK, b"\x00" + struct.pack("<I", offset)))
                pending["frames"] = 0

    client = FakeClient(on_write=handler, mtu_size=23)
    ok = asyncio.run(shb_slb.run_slb_upgrade(client, fw, timeout=1.0))
    assert ok
    assert b"".join(f[4:4 + f[3]] for f in frames) == data
    assert len(frames) == 4
    assert all(len(f) <= 23 - 3 for f in frames)
    # Frame header packet info for a 4-packet burst: high nibble 3.
    assert all((f[2] >> 4) == 3 for f in frames)


def test_slb_upgrade_resend_and_reject_and_secure(tmp_path):
    # Reject
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x01" * 32)

    def reject(uuid, raw, response):
        if uuid == shb_slb.CHAR_WRITE_RSP:
            if raw[1] == shb_slb.OP_REQUEST_FW_VERSION:
                client.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_RESPONSE_FW_VERSION, b"\x01\x02"))
            elif raw[1] == shb_slb.OP_UPGRADE_REQUEST:
                client.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_UPGRADE_RESPONSE, b"\x00"))

    client = FakeClient(on_write=reject, mtu_size=23)
    assert asyncio.run(shb_slb.run_slb_upgrade(client, fw, timeout=1.0)) is False

    # Secure filename rejected before any BLE write.
    secure = tmp_path / "watch_hexe16.bin"
    secure.write_bytes(b"\x01" * 32)
    client2 = FakeClient()
    assert asyncio.run(shb_slb.run_slb_upgrade(client2, secure, timeout=1.0)) is False
    assert client2.writes == []

    # Resend flow
    data = bytes(range(64))
    fw2 = tmp_path / "fw2.bin"
    fw2.write_bytes(data)
    state = {"burst_frames": 0, "resend_done": False, "received": bytearray(), "phase": 0}

    def resend(uuid, raw, response):
        if uuid == shb_slb.CHAR_WRITE_RSP:
            if raw[1] == shb_slb.OP_REQUEST_FW_VERSION:
                client3.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_RESPONSE_FW_VERSION, b"\x01\x02"))
            elif raw[1] == shb_slb.OP_UPGRADE_REQUEST:
                client3.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_UPGRADE_RESPONSE, bytes([1, 0, 0, 0, 0, 3])))
            elif raw[1] == shb_slb.OP_SEND_COMPLETE:
                client3.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_VERIFY_RESULT, b"\x01"))
        elif uuid == shb_slb.CHAR_WRITE_NORSP:
            n = raw[3]
            chunk = raw[4:4 + n]
            state["burst_frames"] += 1
            state["received"].extend(chunk)
            if state["phase"] == 0 and state["burst_frames"] == 4:
                # Pretend only the first 32 bytes stuck.
                state["phase"] = 1
                state["burst_frames"] = 0
                client3.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_DATA_CHECK, b"\x00" + struct.pack("<I", 32)))
            elif state["phase"] == 1 and state["burst_frames"] == 2:  # remaining 32 bytes = 2 chunks
                state["phase"] = 2
                client3.notify(shb_slb.CHAR_NOTIFY, _slb_notify(shb_slb.OP_DATA_CHECK, b"\x00" + struct.pack("<I", 64)))

    client3 = FakeClient(on_write=resend, mtu_size=23)
    assert asyncio.run(shb_slb.run_slb_upgrade(client3, fw2, timeout=1.0)) is True


def test_shb_handover_command():
    client = FakeClient()
    assert asyncio.run(shb_slb.enter_shb_ota_mode(client)) is True
    assert client.writes == [(shb_slb.SHB_CHAR_COMMAND, b"\x01\x02", True)]
    client2 = FakeClient()
    assert asyncio.run(shb_slb.enter_shb_ota_mode(client2, resource=True)) is True
    assert client2.writes == [(shb_slb.SHB_CHAR_COMMAND, b"\x01\x03", True)]


# ── OnMicro ──────────────────────────────────────────────────────────────────

def test_onmicro_handshake_and_unverified_stream(tmp_path):
    data = bytes(range(100))
    zpath = tmp_path / "pkg.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("app_main.bin", data)
        zf.writestr("cfg_x.bin", b"\x20" * 10)
    data_writes = []
    commands = []

    def handler(uuid, raw, response):
        if uuid == omnicro.CHAR_ISP_TX:
            client.notify(omnicro.CHAR_ISP_RX, b"\xAA\xBB")
        elif uuid == omnicro.CHAR_OTA_TX_CMD:
            commands.append(raw)
        elif uuid == omnicro.CHAR_OTA_TX_DATA:
            data_writes.append(raw)
            client.notify(omnicro.CHAR_OTA_RX_DATA, b"\x01")

    client = FakeClient(on_write=handler, mtu_size=247)
    ok = asyncio.run(omnicro.run_onmicro_upgrade(client, zpath, slot="app", pace_ms=0))
    assert ok is False  # unverified by design
    assert commands == [omnicro.build_onmicro_enter_ota()]
    assert b"".join(data_writes) == data
    assert all(len(w) <= 247 - 3 for w in data_writes)

    client2 = FakeClient()
    def handler2(uuid, raw, response):
        if uuid == omnicro.CHAR_ISP_TX:
            client2.notify(omnicro.CHAR_ISP_RX, b"\xAA\xBB")
    client2.on_write = handler2
    ident = asyncio.run(omnicro.identify_omnicro_chip(client2))
    assert ident == "AABB"


# ── UART helpers ─────────────────────────────────────────────────────────────

def test_parse_hex_input():
    assert parse_hex_input("48 65 6c 6c 6f") == b"Hello"
    assert parse_hex_input("48656c6c6f") == b"Hello"
    assert parse_hex_input("0x48,0x65") == b"He"
    import pytest
    with pytest.raises(ValueError):
        parse_hex_input("zz")
