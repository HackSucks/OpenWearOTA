import io

import pytest

from openwearota.config import Config, DEFAULTS
from openwearota.firmware import inspect_firmware
from openwearota.session import DeviceReport, list_prebuilts
from openwearota.ui import Console, ProgressDisplay


def test_config_roundtrip_and_coercion(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config(path)
    assert cfg.get("scan_timeout") == DEFAULTS["scan_timeout"]
    assert cfg.set("scan_timeout", "3.5") == 3.5
    assert cfg.set("flash_confirm", "no") is False
    assert cfg.set("mtu", "247") == 247
    cfg.save()
    cfg2 = Config(path)
    assert cfg2.get("scan_timeout") == 3.5
    assert cfg2.get("flash_confirm") is False
    assert cfg2.get("mtu") == 247
    with pytest.raises(KeyError):
        cfg.set("nope", 1)
    with pytest.raises(ValueError):
        cfg.set("flash_confirm", "maybe")
    cfg2.reset()
    assert cfg2.get("scan_timeout") == DEFAULTS["scan_timeout"]


def test_config_corrupt_file_uses_defaults(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{not json")
    cfg = Config(path)
    assert cfg.get("mtu") == DEFAULTS["mtu"]


def test_console_color_modes():
    out = io.StringIO()
    plain = Console(color="never", stream=out)
    assert plain.color is False
    assert plain.red("x") == "x"
    out2 = io.StringIO()
    colored = Console(color="always", stream=out2)
    assert colored.color is True
    assert "\033[" in colored.green("ok")
    plain.header("Test")
    plain.table(["A", "B"], [["1", "22"]])
    text = out.getvalue()
    assert "Test" in text
    assert "22" in text


def test_console_kv_and_prompts(monkeypatch):
    out = io.StringIO()
    con = Console(color="never", stream=out)
    con.kv([("A", 1), ("Longer", "x")])
    assert "Longer" in out.getvalue()
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    assert con.confirm("ok?", default=True) is True
    assert con.confirm("ok?", default=False) is False
    answers = iter(["99", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert con.pick(["a", "b"], allow_back=False) == 1


def test_progress_display_non_interactive():
    out = io.StringIO()
    con = Console(color="never", stream=out)
    prog = ProgressDisplay(con, label="Test")
    prog(0, 100)
    prog(50, 100)
    prog(100, 100)
    prog.finish()
    text = out.getvalue()
    assert "50%" in text and "100%" in text


def test_device_report_json_shape():
    r = DeviceReport(address="AA", name="Watch", family="telink", mode="OTA",
                     service_uuids={"b", "a"}, char_uuids={"c"})
    assert r.family_name.startswith("Telink")
    assert r.short_family == "Telink"


def test_list_prebuilts_env(tmp_path, monkeypatch):
    root = tmp_path / "prebuilts"
    (root / "telink").mkdir(parents=True)
    (root / "shb_slb").mkdir()
    telink_fw = root / "telink" / "fw.bin"
    telink_fw.write_bytes(b"\x00" * 8)
    slb_fw = root / "shb_slb" / "fw.bin"
    slb_fw.write_bytes(b"\x01" * 8)
    (root / "readme.txt").write_text("no")
    monkeypatch.setenv("OPENWEAROTA_PREBUILTS", str(root))
    monkeypatch.chdir(tmp_path)
    found = list_prebuilts("telink")
    assert found == [telink_fw]
    all_found = list_prebuilts(None)
    assert telink_fw in all_found and slb_fw in all_found


def test_cli_info_and_config(tmp_path, monkeypatch, capsys):
    from openwearota.cli import main
    monkeypatch.setenv("OPENWEAROTA_CONFIG_DIR", str(tmp_path / "cfg"))
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x00\x00\x11\x22\x33\x44" + b"\x00" * 10)
    assert main(["info", str(fw), "--family", "telink", "--json", "--no-banner"]) == 0
    data = capsys.readouterr().out
    assert "11223344" in data
    assert main(["config", "set", "mtu", "247"]) == 0
    capsys.readouterr()
    assert main(["config", "get", "mtu"]) == 0
    assert capsys.readouterr().out.strip() == "247"
