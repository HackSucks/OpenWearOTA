import os
import struct
import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("OPENWEAROTA_TEST_GUI"),
    reason="set OPENWEAROTA_TEST_GUI=1 (with a display/xvfb) to run GUI tests",
)


def test_gui_guided_workflow_state(tmp_path):
    tk = pytest.importorskip("tkinter")
    from openwearota.ble import ScanResult
    from openwearota.config import Config
    from openwearota.gui import OpenWearOTAApp
    from openwearota.session import DeviceReport

    app = OpenWearOTAApp(config=Config(tmp_path / "config.json"), smoke_test=True)
    try:
        res = [
            ScanResult("Watch A", "AA:BB:CC:DD:EE:FF", -50),
            ScanResult("Watch B", "11:22:33:44:55:66", -70),
        ]
        app._on_scan_done(res)
        assert app.addr_var.get() == "AA:BB:CC:DD:EE:FF"
        assert app.device_tree.get_children()
        assert str(app.detect_btn["state"]) == "normal"
        assert str(app.flash_btn["state"]) == "disabled"

        fw = tmp_path / "fw.bin"
        fw.write_bytes(b"\x00\x00\x11\x22\x33\x44" + b"\x00" * 20)
        report = DeviceReport(
            address="AA:BB:CC:DD:EE:FF", name="Watch A", family="telink",
            mode="OTA", chip_id="11223344",
        )
        app.flash_client = object()
        app._apply_report(report)
        app._validate_flash_firmware(fw)
        app._update_all_ui()
        assert app._last_fw_mismatch is None
        assert str(app.flash_btn["state"]) == "normal"
        assert app.step3_badge.cget("text") == "Valid"
        assert app.step4_badge.cget("text") == "Ready"

        # Wrong Telink version bytes flag a prominent model mismatch.
        fw_bad = tmp_path / "fw_bad.bin"
        fw_bad.write_bytes(b"\x00\x00\x99\x88\x77\x66" + b"\x00" * 20)
        app._validate_flash_firmware(fw_bad)
        assert app._last_fw_mismatch and "MODEL MISMATCH" in app._last_fw_mismatch
        assert app.step3_badge.cget("text") == "Model mismatch"

        # App-mode watch stays locked until automatic handover is enabled.
        app.auto_handover_var.set(False)
        rtk = tmp_path / "rtk.bin"
        rtk.write_bytes(
            struct.pack("<HHHHHBB", 0, 0x1234, 0x0102, 0xABCD, 10, 0, 0) + bytes(40)
        )
        app._apply_report(DeviceReport(address="AA", name="Watch", family="realsil", mode="APP"))
        app._validate_flash_firmware(rtk)
        app._update_all_ui()
        assert str(app.flash_btn["state"]) == "disabled"
        assert app.step4_badge.cget("text") == "Handover off"
        app.auto_handover_var.set(True)
        app._update_all_ui()
        assert str(app.flash_btn["state"]) == "normal"

        # Inspector builds a hierarchical tree and firmware tools validate files.
        app._apply_inspect(DeviceReport(
            address="AA", name="Watch", family="telink", mode="OTA", chip_id="11223344",
            gatt=[{
                "uuid": "00010203-0405-0607-0809-0a0b0c0d1912",
                "description": "OTA",
                "characteristics": [{
                    "uuid": "00010203-0405-0607-0809-0a0b0c0d2b12",
                    "properties": ["write", "notify"], "description": "",
                }],
            }],
        ))
        assert len(app.gatt_tree.get_children()) == 1
        app.fwinspect_path_var.set(str(fw))
        app._on_fwtab_inspect()
        assert app.fwtab_info is not None and app.fwtab_info.ok
        assert app.fwtab_badge.cget("text") == "Valid"

        # UART send is disabled until connected; settings persist.
        assert str(app.uart_send_btn["state"]) == "disabled"
        app._on_save_settings()
        assert (tmp_path / "config.json").is_file()
    finally:
        app._on_close()
