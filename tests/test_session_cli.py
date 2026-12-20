import asyncio
import struct

from openwearota import cli
from openwearota.detect import SHB_UUIDS, SERVICE_SHB, SERVICE_TELINK_OTA
from openwearota.session import DeviceReport, detect_device, flash_device
from openwearota.drivers.telink import CHAR_VERSION
from fake_ble import FakeChar, FakeClient, FakeService


def test_detect_device_telink_identifies():
    services = [
        FakeService(SERVICE_TELINK_OTA, [FakeChar("00010203-0405-0607-0809-0a0b0c0d2b12")]),
    ]
    client = FakeClient(services, read_values={CHAR_VERSION: bytes([0, 0, 0x11, 0x22, 0x33, 0x44])})
    report = asyncio.run(detect_device(client, address="AA", name="Watch"))
    assert report.family == "telink"
    assert report.mode == "OTA"
    assert report.chip_id == "11223344"


def test_detect_device_shb_ota_routes_phyplus():
    chars = [FakeChar(u) for u in SHB_UUIDS.values()]
    services = [FakeService(SERVICE_SHB, chars)]
    client = FakeClient(services)
    report = asyncio.run(detect_device(client, address="AA"))
    assert report.family == "phyplus"
    assert report.mode == "OTA"


def test_session_flash_realsil_dispatch(tmp_path):
    body = bytes(range(40))
    header = struct.pack("<HHHHHBB", 0, 0x1234, 0x0102, 0xABCD, len(body) // 4, 0, 0)
    fw = tmp_path / "rtk.bin"
    fw.write_bytes(header + body)
    from openwearota.drivers import realsil
    services = [FakeService(realsil.DFU_SERVICE_UUID, [
        FakeChar(realsil.DFU_CONTROL_PT_UUID, ["write", "notify"]),
        FakeChar(realsil.DFU_DATA_UUID, ["write"]),
    ])]

    def handler(uuid, data, response):
        if uuid != realsil.DFU_CONTROL_PT_UUID:
            return
        op = data[0]
        if op == realsil.OP_CONNECTION_PARAMETER_UPDATE:
            client.notify(uuid, bytes([0x10, op, 0x01]))
        elif op == realsil.OP_REPORT_RECEIVED_IMAGE_INFO:
            client.notify(uuid, bytes([0x10, op, 0x01]) + struct.pack("<HI", 1, 0))
        elif op in (realsil.OP_START_DFU, realsil.OP_VALIDATE_FW_IMAGE):
            client.notify(uuid, bytes([0x10, op, 0x01]))

    client = FakeClient(services, on_write=handler)
    report = asyncio.run(detect_device(client, address="AA"))
    assert report.family == "realsil" and report.mode == "DFU"
    ok = asyncio.run(flash_device(
        client, report, fw, limit_function=True, log=lambda _m: None,
    ))
    assert ok


def test_cli_flash_uses_report_not_tuple(tmp_path, monkeypatch, capsys):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x00\x00\x11\x22\x33\x44" + b"\x00" * 10)
    client = FakeClient()
    report = DeviceReport(address="AA:BB:CC:DD:EE:FF", name="Watch", family="telink", mode="OTA")
    monkeypatch.setenv("OPENWEAROTA_CONFIG_DIR", str(tmp_path / "cfg"))

    async def fake_connect(*args, **kwargs):
        return client

    async def fake_detect(*args, **kwargs):
        return report

    called = {}

    async def fake_flash(c, r, path, **kwargs):
        called["client"] = c
        called["report"] = r
        called["path"] = path
        called["kwargs"] = kwargs
        return True

    monkeypatch.setattr(cli.ble, "connect_device", fake_connect)
    monkeypatch.setattr(cli, "detect_device", fake_detect)
    monkeypatch.setattr(cli, "flash_device", fake_flash)
    rc = cli.main(["flash", "AA:BB:CC:DD:EE:FF", str(fw), "-y", "--no-banner", "--plain"])
    assert rc == 0
    assert called["report"] is report
    assert called["client"] is client
    assert called["path"] == fw


def test_cli_dry_run_never_flashes(tmp_path, monkeypatch, capsys):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x00\x00\x11\x22\x33\x44" + b"\x00" * 10)
    client = FakeClient()
    report = DeviceReport(address="AA", name="Watch", family="telink", mode="OTA")
    monkeypatch.setenv("OPENWEAROTA_CONFIG_DIR", str(tmp_path / "cfg"))

    async def fake_connect(*args, **kwargs):
        return client

    async def fake_detect(*args, **kwargs):
        return report

    async def should_not_flash(*args, **kwargs):
        raise AssertionError("flash_device must not run in dry-run mode")

    monkeypatch.setattr(cli.ble, "connect_device", fake_connect)
    monkeypatch.setattr(cli, "detect_device", fake_detect)
    monkeypatch.setattr(cli, "flash_device", should_not_flash)
    rc = cli.main(["flash", "AA", str(fw), "--dry-run", "--no-banner", "--plain"])
    assert rc == 0
    assert "Dry run complete" in capsys.readouterr().out
