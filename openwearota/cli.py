#!/usr/bin/env python3
"""Command-line and interactive terminal front-end for OpenWearOTA."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Optional

from . import __version__
from . import ble
from .config import DEFAULTS, Config
from .detect import FAMILY_NAMES, FAMILY_SHORT, SDK_NOTES, display_family
from .firmware import (
    FirmwareError,
    describe_firmware,
    inspect_firmware,
    parse_intel_hex,
)
from .platform_support import run_doctor
from .reporter import Reporter
from .session import (
    DeviceReport,
    detect_device,
    flash_device,
    handover_and_reconnect,
    list_prebuilts,
)
from .ui import Console, ProgressDisplay


# ── helpers ──────────────────────────────────────────────────────────────────

def _repo_report(ui: Console, report: DeviceReport, address: str, name: str,
                 *, show_gatt: bool = False) -> None:
    ui.header("Device report")
    rows = [
        ("Address", address or report.address or "?"),
        ("Name", name or report.name or "(unknown)"),
        ("Chipset", ui.bold(report.family_name)),
    ]
    if report.mode:
        rows.append(("Mode", report.mode))
    if report.chip_id:
        rows.append(("Model ID", ui.bold(report.chip_id)))
    if report.family in SDK_NOTES:
        rows.append(("SDK", ui.dim(SDK_NOTES[report.family])))
    ui.kv(rows)
    for note in report.notes:
        ui.warn(note)
    if show_gatt or report.family is None:
        ui.line()
        ui.print("  " + ui.bold("GATT services:"))
        ui.gatt_dump(report.gatt)


def _without_sets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _without_sets(v) for k, v in obj.items() if k != "gatt"}
    if isinstance(obj, (list, tuple)):
        return [_without_sets(v) for v in obj]
    if isinstance(obj, set):
        return sorted(obj)
    return obj


def _report_json(report: DeviceReport) -> dict:
    return {
        "address": report.address,
        "name": report.name,
        "family": report.family,
        "family_name": report.family_name,
        "mode": report.mode,
        "chip_id": report.chip_id,
        "services": sorted(report.service_uuids),
        "characteristics": sorted(report.char_uuids),
        "notes": report.notes,
        "gatt": report.gatt,
    }


def _make_logger(ui: Console, log_file: str = ""):
    handle = None
    if log_file:
        try:
            path = Path(log_file).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a", encoding="utf-8")
        except OSError as exc:
            ui.warn(f"Could not open log file {log_file}: {exc}")
    def log(message: str) -> None:
        ui.print("  " + str(message))
        if handle is not None:
            try:
                handle.write(str(message) + "\n")
                handle.flush()
            except OSError:
                pass
    return log, handle


def _print_firmware_info(ui: Console, info, *, show_errors: bool = True) -> None:
    ui.kv(describe_firmware(info))
    for warning in info.warnings:
        ui.warn(warning)
    if show_errors:
        for error in info.errors:
            ui.error(error)


async def _scan_ui(ui: Console, timeout: float, name_filter: Optional[str] = None,
                   min_rssi: Optional[int] = None) -> list[ble.ScanResult]:
    ui.line()
    ui.info(f"Scanning for {timeout:g} seconds — keep the watch close by…")
    try:
        found = await ble.scan_devices(timeout=timeout, name_filter=name_filter, min_rssi=min_rssi)
    except Exception as exc:
        ui.error(f"Scan failed: {exc}")
        return []
    if not found:
        ui.warn("No BLE devices found.")
        return []
    rows = []
    for i, dev in enumerate(found, 1):
        bar = "▓" * max(1, min(5, (dev.rssi + 100) // 10))
        rows.append([i, dev.label, dev.address, f"{bar} {dev.rssi} dBm"])
    ui.table(["#", "Name", "Address", "Signal"], rows, title="Discovered devices")
    return found


async def _pick_watch(ui: Console, timeout: float) -> Optional[ble.ScanResult]:
    found = await _scan_ui(ui, timeout)
    if not found:
        return None
    labels = [f"{d.label:<28}  {ui.dim(d.address)}  {ui.dim(str(d.rssi) + ' dBm')}" for d in found]
    idx = ui.pick(labels, title="Select your watch")
    if idx is None:
        return None
    return found[idx]


def _confirm_flash_text(ui: Console) -> bool:
    ui.line()
    ui.rule()
    ui.print("  " + ui.yellow("Are you sure you want to flash this firmware?"))
    ui.print("  " + ui.dim("If compiled for the wrong chipset, your watch may be bricked."))
    ui.rule()
    ui.line()
    return ui.prompt("Type YES to proceed, anything else to cancel", "cancel") == "YES"


def _parse_int(value: str) -> int:
    try:
        return int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {value}") from exc


# ── CLI commands ─────────────────────────────────────────────────────────────

async def cmd_scan(args, ui: Console, cfg: Config) -> int:
    timeout = args.timeout if args.timeout is not None else float(cfg.get("scan_timeout"))
    try:
        found = await ble.scan_devices(
            timeout=timeout, name_filter=args.name, min_rssi=args.min_rssi
        )
    except Exception as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            ui.error(f"Scan failed: {exc}")
        return 1
    if args.json:
        print(json.dumps([{"name": d.name, "address": d.address, "rssi": d.rssi} for d in found], indent=2))
        return 0
    ui.header("BLE Device Scan")
    if not found:
        ui.warn("No devices found.")
        return 0
    rows = [[i, d.label, d.address, f"{d.rssi} dBm"] for i, d in enumerate(found, 1)]
    ui.table(["#", "Name", "Address", "RSSI"], rows)
    ui.line()
    return 0


async def _connect_and_detect(args, ui: Console, cfg: Config):
    mtu = getattr(args, "mtu", None) or int(cfg.get("mtu"))
    timeout = getattr(args, "timeout", None) or float(cfg.get("connect_timeout"))
    log_fn = lambda m: ui.dim("  " + str(m))
    client = await ble.connect_device(args.address, timeout=timeout, mtu=mtu, log=log_fn)
    report = await detect_device(client, address=args.address, log=log_fn)
    return client, report


async def cmd_detect(args, ui: Console, cfg: Config) -> int:
    try:
        client, report = await _connect_and_detect(args, ui, cfg)
    except Exception as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            ui.error(f"Connection failed: {exc}")
        return 1
    try:
        if args.json:
            print(json.dumps(_report_json(report), indent=2))
        else:
            _repo_report(ui, report, args.address, "", show_gatt=args.gatt)
    finally:
        await ble.safe_disconnect(client)
    return 0 if report.family else 2


async def cmd_gatt(args, ui: Console, cfg: Config) -> int:
    try:
        client, report = await _connect_and_detect(args, ui, cfg)
    except Exception as exc:
        ui.error(f"Connection failed: {exc}")
        return 1
    try:
        if args.json:
            print(json.dumps(report.gatt, indent=2))
        else:
            ui.header("GATT database")
            ui.gatt_dump(report.gatt)
    finally:
        await ble.safe_disconnect(client)
    return 0


async def cmd_flash(args, ui: Console, cfg: Config) -> int:
    fw_path = Path(args.firmware).expanduser()
    if not fw_path.exists():
        ui.error(f"Firmware not found: {fw_path}")
        return 1
    info = inspect_firmware(fw_path)
    if info.errors:
        ui.header("Firmware pre-flight check")
        _print_firmware_info(ui, info)
        ui.error("Firmware failed pre-flight validation; not connecting.")
        return 1

    if args.json:
        # JSON mode is best-effort: emit structured progress/result lines.
        pass
    else:
        ui.brick_warning()

    try:
        client, report = await _connect_and_detect(args, ui, cfg)
    except Exception as exc:
        ui.error(f"Connection failed: {exc}")
        return 1

    log_file = args.log_file or str(cfg.get("log_file") or "")
    if args.json:
        def log_fn(message: str) -> None:
            if log_file:
                try:
                    with open(Path(log_file).expanduser(), "a", encoding="utf-8") as fh:
                        fh.write(str(message) + "\n")
                except OSError:
                    pass
        log_handle = None
    else:
        log_fn, log_handle = _make_logger(ui, log_file)
    progress = None
    try:
        if not args.json:
            _repo_report(ui, report, args.address, "", show_gatt=args.gatt)
        if report.family is None:
            ui.error("Could not identify a supported chip family; refusing to flash.")
            return 2

        # Re-inspect with the detected family for family-specific warnings.
        info = inspect_firmware(fw_path, report.family)
        if args.no_verify:
            info.warnings.clear()
        if not args.json:
            ui.header("Firmware pre-flight")
            _print_firmware_info(ui, info)
        if info.errors:
            ui.error("Firmware failed pre-flight validation; not flashing.")
            return 1

        # App-mode handover for SHB/SLB and Realsil.
        needs_handover = (
            (report.family == "shb_slb" and report.mode == "SHB_APP")
            or (report.family == "realsil" and report.mode == "APP")
        )
        if needs_handover and not args.no_handover:
            do_handover = args.enter_ota
            if not do_handover and not args.json and sys.stdin.isatty():
                do_handover = ui.confirm(
                    "Watch is in normal (app) mode. Perform handover, reconnect and continue?",
                    default=True,
                )
            elif not do_handover and args.yes and not sys.stdin.isatty():
                do_handover = True
            if not do_handover:
                ui.error(
                    "Watch is in app mode and needs a handover to enter OTA/DFU mode. "
                    "Re-run with --enter-ota."
                )
                return 2
            ui.info("Performing app-mode handover…")
            new_client, new_report = await handover_and_reconnect(
                client, report,
                resource=bool(getattr(args, "resource", False)),
                scan_timeout=min(10.0, float(cfg.get("scan_timeout"))),
                connect_timeout=float(cfg.get("connect_timeout")),
                mtu=int(cfg.get("mtu")),
                log=log_fn,
            )
            client = new_client
            if new_client is None or new_report is None:
                ui.error("Handover did not produce a reachable OTA-mode device.")
                return 1
            report = new_report
            if not args.json:
                _repo_report(ui, report, report.address, report.name, show_gatt=args.gatt)
            info = inspect_firmware(fw_path, report.family)
            if info.errors:
                _print_firmware_info(ui, info)
                return 1
        elif needs_handover and args.no_handover:
            ui.error("Watch requires handover but --no-handover was given.")
            return 2

        if args.dry_run:
            ui.header("Dry run")
            ui.kv([
                ("Device", f"{report.name or '?'} ({report.address or args.address})"),
                ("Chipset", report.family_name),
                ("Mode", report.mode or "?"),
                ("Firmware", str(fw_path)),
                ("Family checks", "passed"),
            ])
            ui.info("Dry run complete — nothing was written to the watch.")
            return 0

        if not args.yes and not args.json:
            if not _confirm_flash_text(ui):
                ui.print("  " + ui.dim("Cancelled — no changes made."))
                return 0

        flash_addr = args.flash_addr if args.flash_addr is not None else 0x11000000
        run_addr = args.run_addr
        pace = args.pace_ms
        realsil_key = None
        if report.family == "realsil":
            from .drivers.realsil import DEFAULT_AES_KEY
            realsil_key = DEFAULT_AES_KEY

        progress = None if args.json else ProgressDisplay(ui, label=report.short_family)
        if not args.json:
            ui.header("Flashing firmware")
        ok = await flash_device(
            client,
            report,
            fw_path,
            verbose=args.verbose,
            progress=progress,
            log=log_fn,
            flash_addr=flash_addr,
            run_addr=run_addr,
            limit_function=True if (args.limit_function or (report.family == "realsil" and report.mode == "DFU")) else None,
            onmicro_slot=args.onmicro_slot,
            realsil_encrypt=not args.realsil_plaintext,
            realsil_aes_key=realsil_key,
            realsil_big_image_skip=not args.no_big_image_skip,
            pace_ms=pace,
            telink_pace_ms=int(cfg.get("telink_pace_ms")),
        )
        if progress is not None:
            progress.finish()
        if not args.json:
            ui.line()
            if ok:
                ui.success("OTA complete! Your watch should reboot with the new firmware.")
            else:
                ui.error("OTA did not complete successfully. The watch should keep its old firmware.")
        if args.json:
            print(json.dumps({"success": bool(ok), "family": report.family, "address": report.address}))
        return 0 if ok else 1
    finally:
        if progress is not None:
            progress.finish()
        await ble.safe_disconnect(client)
        if log_handle is not None:
            log_handle.close()


async def cmd_uart(args, ui: Console, cfg: Config) -> int:
    from .uart import (
        NUS_RX, NUS_SERVICE, NUS_TX, UartBridge, detect_uart_service,
        parse_hex_input, run_uart_bridge,
    )
    mtu = getattr(args, "mtu", None) or int(cfg.get("mtu"))
    try:
        client = await ble.connect_device(
            args.address, timeout=float(cfg.get("connect_timeout")), mtu=mtu,
            log=lambda m: ui.dim("  " + str(m)),
        )
    except Exception as exc:
        ui.error(f"Connection failed: {exc}")
        return 1
    try:
        svc = args.service_uuid or NUS_SERVICE
        tx = args.tx_uuid or NUS_TX
        rx = args.rx_uuid or NUS_RX
        services = ble.service_uuids(client)
        if svc == NUS_SERVICE and not detect_uart_service(services):
            if not args.force:
                ui.error("Nordic UART Service (or OnMicro ISP) not found. Use --service-uuid/--tx-uuid/--rx-uuid or --force.")
                ui.gatt_dump(ble.gatt_tree(client))
                return 1
            ui.warn("UART service not advertised; trying requested UUIDs anyway (--force).")
        pace = args.pace if args.pace is not None else float(cfg.get("uart_pace_s"))
        hex_mode = bool(args.hex or cfg.get("uart_hex")) and not args.text
        log_fn, log_handle = _make_logger(ui, args.log_file or str(cfg.get("log_file") or ""))
        try:
            if args.command is not None:
                payload = parse_hex_input(args.command) if hex_mode else (args.command + "\n").encode()
                received: list[bytes] = []
                bridge = UartBridge(
                    client, service_uuid=svc, tx_uuid=tx, rx_uuid=rx, pace_s=pace,
                    on_data=received.append, log=log_fn,
                )
                await bridge.start()
                try:
                    await bridge.send(payload)
                    await asyncio.sleep(args.listen)
                finally:
                    await bridge.close()
                # Emit raw received bytes (text unless hex requested).
                for chunk in received:
                    if hex_mode:
                        sys.stdout.write(chunk.hex(" ") + "\n")
                    else:
                        sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                sys.stdout.flush()
                return 0
            ui.rule()
            ui.info(f"UART bridge open ({'hex' if hex_mode else 'text'} mode). Ctrl-C to close.")
            await run_uart_bridge(
                client, service_uuid=svc, tx_uuid=tx, rx_uuid=rx, pace_s=pace,
                hex_mode=hex_mode, log=log_fn,
            )
            return 0
        finally:
            if log_handle is not None:
                log_handle.close()
    finally:
        await ble.safe_disconnect(client)


def cmd_info(args, ui: Console) -> int:
    info = inspect_firmware(Path(args.firmware).expanduser(), args.family)
    if args.json:
        print(json.dumps({
            "path": str(info.path),
            "size": info.size,
            "kind": info.kind,
            "base_address": info.base_address,
            "metadata": info.metadata,
            "warnings": info.warnings,
            "errors": info.errors,
            "ok": info.ok,
        }, indent=2, default=str))
    else:
        ui.header("Firmware inspector")
        _print_firmware_info(ui, info)
        pre = list_prebuilts(args.family) if args.family else []
        if pre:
            ui.line()
            ui.print("  " + ui.bold("Firmware files found in prebuilt dirs:"))
            for p in pre[:20]:
                ui.print(f"    {ui.cyan('•')} {p}")
    return 0 if info.ok else 1


def cmd_doctor(args, ui: Console) -> int:
    checks = run_doctor()
    if args.json:
        print(json.dumps([
            {"name": c.name, "status": c.status, "detail": c.detail, "hint": c.hint}
            for c in checks
        ], indent=2))
    else:
        ui.header("Environment diagnostics")
        rows = []
        for c in checks:
            color = {"ok": ui.green, "warn": ui.yellow, "fail": ui.red}.get(c.status, ui.cyan)
            rows.append([color(c.symbol), c.name, c.detail])
        ui.table(["", "Check", "Detail"], rows)
        hints = [c for c in checks if c.hint and c.status in ("warn", "fail")]
        if hints:
            ui.line()
            for c in hints:
                ui.warn(f"{c.name}: {c.hint}")
    return 1 if any(c.status == "fail" for c in checks) else 0


def cmd_config(args, ui: Console, cfg: Config) -> int:
    action = args.action or "show"
    if action == "show":
        ui.header("Settings")
        ui.kv([(k, f"{cfg.get(k)!r}") for k in DEFAULTS])
        ui.print(f"  {ui.cyan('Config file')}  {cfg.path}")
        return 0
    if action == "get":
        if not args.key:
            ui.error("Usage: openwearota config get <key>")
            return 2
        try:
            print(cfg.get(args.key))
        except KeyError:
            ui.error(f"Unknown setting: {args.key}")
            return 2
        return 0
    if action == "set":
        if not args.key or args.value is None:
            ui.error("Usage: openwearota config set <key> <value>")
            return 2
        try:
            value = cfg.set(args.key, args.value)
        except (KeyError, ValueError) as exc:
            ui.error(str(exc))
            return 2
        cfg.save()
        ui.success(f"{args.key} = {value!r} (saved to {cfg.path})")
        return 0
    if action == "reset":
        cfg.reset()
        cfg.save()
        ui.success("Settings reset to defaults.")
        return 0
    ui.error(f"Unknown config action: {action}")
    return 2


# ── interactive menu ─────────────────────────────────────────────────────────

async def _interactive_flash(ui: Console, cfg: Config) -> None:
    ui.brick_warning()
    dev = await _pick_watch(ui, float(cfg.get("scan_timeout")))
    if dev is None:
        return
    ui.line()
    ui.success(f"Selected: {dev.label}  {ui.dim(dev.address)}")
    ui.header("Connecting and detecting chipset")
    try:
        client = await ble.connect_device(
            dev.address, timeout=float(cfg.get("connect_timeout")),
            mtu=int(cfg.get("mtu")), log=lambda m: ui.dim("  " + str(m)),
        )
    except Exception as exc:
        ui.error(f"Connection failed: {exc}")
        return
    new_client = None
    log_fn, log_handle = _make_logger(ui, str(cfg.get("log_file") or ""))
    progress = None
    try:
        report = await detect_device(client, address=dev.address, name=dev.label, log=log_fn)
        _repo_report(ui, report, dev.address, dev.label)
        if report.family is None:
            return

        if (report.family == "shb_slb" and report.mode == "SHB_APP") or (
            report.family == "realsil" and report.mode == "APP"
        ):
            if not ui.confirm(
                "Watch is in normal (app) mode. Perform handover, reconnect and continue?",
                default=True,
            ):
                return
            new_client, new_report = await handover_and_reconnect(
                client, report,
                scan_timeout=float(cfg.get("scan_timeout")),
                connect_timeout=float(cfg.get("connect_timeout")),
                mtu=int(cfg.get("mtu")), log=log_fn,
            )
            client = new_client
            if new_client is None or new_report is None:
                ui.error("Handover did not find the OTA-mode device.")
                return
            report = new_report
            _repo_report(ui, report, report.address, report.name)

        ui.header("Select firmware file")
        prebuilts = list_prebuilts(report.family)
        fw_path: Optional[Path] = None
        if prebuilts:
            idx = ui.pick(
                [p.name for p in prebuilts],
                title="Prebuilt images found for this chipset (or 0 for custom path)",
            )
            if idx is not None:
                fw_path = prebuilts[idx]
        if fw_path is None:
            while True:
                raw = ui.prompt("Path to firmware file (.bin / .hex / .zip)")
                if not raw:
                    return
                candidate = Path(raw).expanduser()
                if candidate.is_file():
                    fw_path = candidate
                    break
                ui.error(f"File not found: {candidate}")
                if not ui.confirm("Try again?", default=True):
                    return

        info = inspect_firmware(fw_path, report.family)
        ui.line()
        _print_firmware_info(ui, info)
        if info.errors:
            ui.error("Firmware failed validation; aborting.")
            return
        if not _confirm_flash_text(ui):
            ui.print("  " + ui.dim("Cancelled — no changes made."))
            return

        progress = None if args.json else ProgressDisplay(ui, label=report.short_family)
        if not args.json:
            ui.header("Flashing firmware")
        ok = await flash_device(
            client, report, fw_path,
            verbose=False, progress=progress, log=log_fn,
            limit_function=True if (args.limit_function or (report.family == "realsil" and report.mode == "DFU")) else None,
            realsil_encrypt=True,
            telink_pace_ms=int(cfg.get("telink_pace_ms")),
        )
        progress.finish()
        ui.line()
        if ok:
            ui.success("OTA complete! Your watch should reboot with the new firmware.")
        else:
            ui.error("OTA did not complete. Your watch should be unchanged.")
    finally:
        if progress is not None:
            progress.finish()
        await ble.safe_disconnect(client)
        if log_handle is not None:
            log_handle.close()


async def _interactive_detect(ui: Console, cfg: Config) -> None:
    dev = await _pick_watch(ui, float(cfg.get("scan_timeout")))
    if dev is None:
        return
    try:
        client = await ble.connect_device(
            dev.address, timeout=float(cfg.get("connect_timeout")),
            mtu=int(cfg.get("mtu")), log=lambda m: ui.dim("  " + str(m)),
        )
    except Exception as exc:
        ui.error(f"Connection failed: {exc}")
        return
    try:
        report = await detect_device(client, address=dev.address, name=dev.label)
        _repo_report(ui, report, dev.address, dev.label, show_gatt=True)
    finally:
        await ble.safe_disconnect(client)


async def _interactive_uart(ui: Console, cfg: Config) -> None:
    from .uart import NUS_RX, NUS_SERVICE, NUS_TX, detect_uart_service, run_uart_bridge
    ui.header("BLE-UART Bridge")
    ui.print("  " + ui.dim("Connects to custom/MicroPython firmware over BLE serial (Nordic NUS).\n"))
    dev = await _pick_watch(ui, float(cfg.get("scan_timeout")))
    if dev is None:
        return
    svc = ui.prompt("Service UUID", NUS_SERVICE)
    tx = ui.prompt("TX UUID (app -> device)", NUS_TX)
    rx = ui.prompt("RX UUID (device -> app)", NUS_RX)
    hex_mode = ui.confirm("Send lines as hex bytes?", default=False)
    try:
        client = await ble.connect_device(
            dev.address, timeout=float(cfg.get("connect_timeout")),
            mtu=int(cfg.get("mtu")), log=lambda m: ui.dim("  " + str(m)),
        )
    except Exception as exc:
        ui.error(f"Connection failed: {exc}")
        return
    try:
        if svc == NUS_SERVICE and not detect_uart_service(ble.service_uuids(client)):
            ui.warn("Nordic UART Service not detected. Use custom UUIDs if your firmware differs.")
            ui.gatt_dump(ble.gatt_tree(client))
            ui.prompt("Press Enter to return to menu")
            return
        ui.rule()
        ui.info("UART bridge open. Type below — Ctrl-C to close.")
        await run_uart_bridge(
            client, service_uuid=svc, tx_uuid=tx, rx_uuid=rx,
            pace_s=float(cfg.get("uart_pace_s")), hex_mode=hex_mode,
            log=lambda m: ui.print(ui.dim("  " + str(m))),
        )
    finally:
        await ble.safe_disconnect(client)
    ui.prompt("Press Enter to return to menu")


def _interactive_info(ui: Console) -> None:
    raw = ui.prompt("Path to firmware file (.bin / .hex / .zip)")
    if not raw:
        return
    info = inspect_firmware(Path(raw).expanduser())
    ui.header("Firmware inspector")
    _print_firmware_info(ui, info)


def _interactive_settings(ui: Console, cfg: Config) -> None:
    while True:
        ui.header("Settings")
        keys = list(DEFAULTS.keys())
        ui.kv([(k, f"{cfg.get(k)!r}") for k in keys])
        ui.print(f"  {ui.cyan('Config file')}  {cfg.path}")
        labels = [f"{k} = {cfg.get(k)!r}" for k in keys] + ["Reset defaults"]
        idx = ui.pick(labels, title="Select a setting to change")
        if idx is None:
            return
        if idx == len(keys):
            if ui.confirm("Reset all settings to defaults?", default=False):
                cfg.reset(); cfg.save(); ui.success("Settings reset.")
            continue
        key = keys[idx]
        raw = ui.prompt(f"{key}", str(cfg.get(key)))
        try:
            value = cfg.set(key, raw)
            cfg.save()
            ui.success(f"{key} = {value!r}")
        except (ValueError, KeyError) as exc:
            ui.error(str(exc))


def _interactive_doctor(ui: Console) -> None:
    checks = run_doctor()
    ui.header("Environment diagnostics")
    rows = []
    for c in checks:
        color = {"ok": ui.green, "warn": ui.yellow, "fail": ui.red}.get(c.status, ui.cyan)
        rows.append([color(c.symbol), c.name, c.detail])
    ui.table(["", "Check", "Detail"], rows)
    for c in checks:
        if c.hint and c.status in ("warn", "fail"):
            ui.warn(f"{c.name}: {c.hint}")


def _launch_gui(ui: Console, cfg: Config) -> int:
    try:
        from .gui import launch_gui
    except Exception as exc:
        ui.error(f"GUI unavailable: {exc}")
        return 1
    return launch_gui(config=cfg)


async def interactive_menu(ui: Console, cfg: Config) -> int:
    while True:
        ui.header("Main Menu")
        idx = ui.pick([
            ui.bold("Flash firmware") + ui.dim("     — scan, detect chipset, then OTA flash"),
            ui.bold("Scan devices") + ui.dim("      — list nearby BLE devices"),
            ui.bold("Inspect device") + ui.dim("    — connect, detect chipset, dump GATT"),
            ui.bold("UART bridge") + ui.dim("      — BLE serial REPL for custom firmware"),
            ui.bold("Firmware inspector") + ui.dim(" — parse .bin / .hex / .zip files offline"),
            ui.bold("Diagnostics") + ui.dim("       — check Bluetooth/Python/GUI environment"),
            ui.bold("Settings") + ui.dim("          — edit persistent configuration"),
            ui.bold("Launch GUI") + ui.dim("        — graphical desktop interface"),
            ui.dim("Exit"),
        ], title="What would you like to do?")
        if idx is None or idx == 8:
            print("\n  Goodbye!\n")
            return 0
        try:
            if idx == 0:
                await _interactive_flash(ui, cfg)
            elif idx == 1:
                await _scan_ui(ui, float(cfg.get("scan_timeout")))
            elif idx == 2:
                await _interactive_detect(ui, cfg)
            elif idx == 3:
                await _interactive_uart(ui, cfg)
            elif idx == 4:
                _interactive_info(ui)
            elif idx == 5:
                _interactive_doctor(ui)
            elif idx == 6:
                _interactive_settings(ui, cfg)
            elif idx == 7:
                rc = _launch_gui(ui, cfg)
                if rc not in (0, None):
                    return rc
        except KeyboardInterrupt:
            print()
            continue
        except Exception as exc:
            ui.error(f"{type(exc).__name__}: {exc}")


# ── argument parser / main ───────────────────────────────────────────────────

def _add_common_flags(sp: argparse.ArgumentParser) -> None:
    """Allow global display/log flags after the subcommand as well as before it."""
    sp.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS)
    sp.add_argument("--color", choices=["auto", "always", "never"], default=argparse.SUPPRESS)
    sp.add_argument("--plain", action="store_true", default=argparse.SUPPRESS)
    sp.add_argument("--no-banner", action="store_true", default=argparse.SUPPRESS)
    sp.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="openwearota",
        description="OpenWearOTA — re-purpose e-waste watches via OTA firmware updates. "
                    "Run without a command for the interactive menu, or 'openwearota gui'.",
    )
    p.add_argument("--version", action="version", version=f"OpenWearOTA {__version__}")
    p.add_argument("--no-color", action="store_true", help="disable ANSI colour")
    p.add_argument("--color", choices=["auto", "always", "never"], default=None,
                   help="colour mode (default: auto / config)")
    p.add_argument("--plain", action="store_true", help="plain output (no colour/ANSI progress)")
    p.add_argument("--no-banner", action="store_true", help="suppress the startup banner")
    p.add_argument("-v", "--verbose", action="store_true", help="verbose protocol logging")
    sub = p.add_subparsers(dest="command")

    ps = sub.add_parser("scan", help="scan for BLE devices")
    _add_common_flags(ps)
    ps.add_argument("--timeout", type=float, default=None)
    ps.add_argument("--name", default=None, help="substring filter on name/address")
    ps.add_argument("--min-rssi", type=int, default=None)
    ps.add_argument("--json", action="store_true")

    pd = sub.add_parser("detect", help="connect, detect chipset and identify the watch")
    _add_common_flags(pd)
    pd.add_argument("address")
    pd.add_argument("--timeout", type=float, default=None)
    pd.add_argument("--mtu", type=int, default=None)
    pd.add_argument("--gatt", action="store_true", help="also dump GATT services")
    pd.add_argument("--json", action="store_true")

    pg = sub.add_parser("gatt", help="dump the full GATT database of a connected watch")
    _add_common_flags(pg)
    pg.add_argument("address")
    pg.add_argument("--timeout", type=float, default=None)
    pg.add_argument("--mtu", type=int, default=None)
    pg.add_argument("--json", action="store_true")

    pf = sub.add_parser("flash", help="detect chipset and flash firmware")
    _add_common_flags(pf)
    pf.add_argument("address")
    pf.add_argument("firmware")
    pf.add_argument("-y", "--yes", action="store_true", help="skip confirmation prompt")
    pf.add_argument("--dry-run", action="store_true", help="detect and validate without writing")
    pf.add_argument("--timeout", type=float, default=None)
    pf.add_argument("--mtu", type=int, default=None)
    pf.add_argument("--flash-addr", type=_parse_int, default=None,
                    help="PhyPlus flash address (default 0x11000000)")
    pf.add_argument("--run-addr", type=_parse_int, default=None,
                    help="PhyPlus run address (default = flash-addr)")
    pf.add_argument("--limit-function", action="store_true",
                    help="Realsil: device is already in DFU mode")
    pf.add_argument("--enter-ota", action="store_true",
                    help="allow app-mode handover/reconnect for SHB/SLB or Realsil")
    pf.add_argument("--no-handover", action="store_true", help="never perform app-mode handover")
    pf.add_argument("--resource", action="store_true",
                    help="SHB handover for a .res resource file (0103 instead of 0102)")
    pf.add_argument("--onmicro-slot", default="app", choices=["app", "cfg", "patch", "user"],
                    help="OnMicro ZIP slot to flash (default: app)")
    pf.add_argument("--realsil-plaintext", action="store_true",
                    help="Realsil: send plaintext START_DFU metadata (AES disabled)")
    pf.add_argument("--no-big-image-skip", action="store_true",
                    help="Realsil: disable >100 KiB skip workaround")
    pf.add_argument("--pace-ms", type=int, default=None,
                    help="override inter-packet pacing in milliseconds")
    pf.add_argument("--no-verify", action="store_true",
                    help="skip offline firmware pre-flight warnings (errors still abort)")
    pf.add_argument("--gatt", action="store_true", help="show GATT services")
    pf.add_argument("--log-file", default=None, help="append flash log to this file")
    pf.add_argument("--json", action="store_true", help="machine-readable result line")
    pf.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)

    pu = sub.add_parser("uart", help="BLE-UART bridge (Nordic NUS or custom UUIDs)")
    _add_common_flags(pu)
    pu.add_argument("address")
    pu.add_argument("--service-uuid", default=None)
    pu.add_argument("--tx-uuid", default=None)
    pu.add_argument("--rx-uuid", default=None)
    pu.add_argument("--hex", action="store_true", help="parse input lines as hex bytes")
    pu.add_argument("--text", action="store_true", help="force text mode even if config says hex")
    pu.add_argument("--force", action="store_true", help="try UUIDs even if NUS not advertised")
    pu.add_argument("--pace", type=float, default=None)
    pu.add_argument("--command", default=None,
                    help="send one command, listen briefly, then exit")
    pu.add_argument("--listen", type=float, default=2.0,
                    help="seconds to listen after --command (default 2)")
    pu.add_argument("--mtu", type=int, default=None)
    pu.add_argument("--log-file", default=None)

    pi = sub.add_parser("info", help="inspect a firmware file offline")
    _add_common_flags(pi)
    pi.add_argument("firmware")
    pi.add_argument("--family", default=None, choices=sorted(FAMILY_NAMES.keys()))
    pi.add_argument("--json", action="store_true")

    pdoc = sub.add_parser("doctor", help="check platform/Bluetooth/GUI prerequisites")
    _add_common_flags(pdoc)
    pdoc.add_argument("--json", action="store_true")

    pcfg = sub.add_parser("config", help="show or edit persistent settings")
    _add_common_flags(pcfg)
    pcfg.add_argument("action", nargs="?", default="show",
                      choices=["show", "get", "set", "reset"])
    pcfg.add_argument("key", nargs="?", default=None)
    pcfg.add_argument("value", nargs="?", default=None)

    pgui = sub.add_parser("gui", help="launch the graphical desktop interface")
    _add_common_flags(pgui)
    pgui.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)

    pmenu = sub.add_parser("menu", help="open the interactive terminal menu")
    _add_common_flags(pmenu)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg = Config()

    color_mode = args.color or str(cfg.get("color"))
    if args.no_color:
        color_mode = "never"
    ui = Console(color=color_mode, plain=args.plain)

    show_banner = not args.no_banner
    if args.command in ("detect", "scan", "info", "doctor", "flash") and getattr(args, "json", False):
        show_banner = False
    if args.command in ("config", "gui"):
        show_banner = False
    if args.command in (None, "menu"):
        ui.banner(show_banner)
    elif show_banner:
        ui.banner(True)

    verbose = bool(getattr(args, "verbose", False))
    args.verbose = verbose

    try:
        if args.command in (None, "menu"):
            return asyncio.run(interactive_menu(ui, cfg))
        if args.command == "scan":
            return asyncio.run(cmd_scan(args, ui, cfg))
        if args.command == "detect":
            return asyncio.run(cmd_detect(args, ui, cfg))
        if args.command == "gatt":
            return asyncio.run(cmd_gatt(args, ui, cfg))
        if args.command == "flash":
            args.verbose = bool(args.verbose or verbose)
            return asyncio.run(cmd_flash(args, ui, cfg))
        if args.command == "uart":
            return asyncio.run(cmd_uart(args, ui, cfg))
        if args.command == "info":
            return cmd_info(args, ui)
        if args.command == "doctor":
            return cmd_doctor(args, ui)
        if args.command == "config":
            return cmd_config(args, ui, cfg)
        if args.command == "gui":
            if args.smoke_test:
                from .gui import smoke_test
                return smoke_test(config=cfg)
            return _launch_gui(ui, cfg)
        parser.print_help()
        return 2
    except KeyboardInterrupt:
        ui.print(ui.dim("\n  Interrupted. Goodbye!"))
        return 130
    except RuntimeError as exc:
        ui.error(str(exc))
        return 1
    except Exception as exc:
        if verbose:
            raise
        ui.error(f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
