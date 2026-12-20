# Changelog

## 0.2.1 — Intuitive GUI redesign

### Changed
- Rebuilt the GUI around a guided four-step **Flash Watch** workflow:
  1. Find your watch (scan, device list, inline timeout/filter)
  2. Connect & identify (chipset, mode, model ID, SDK hint, support badge)
  3. Choose firmware (offline validation, model-match warnings, prebuilt picker)
  4. Flash (handover option, progress bar, readiness hint, result banner)
- Added a left navigation sidebar (Flash Watch, UART Terminal, Device Inspector,
  Firmware Tools, Settings), a Quick Guide dialog and a collapsible Activity Log
  that auto-opens on errors and stays out of the way otherwise.
- Reactive UI: buttons enable/disable automatically based on scan/connection/
  firmware validity/busy state, with clear step badges (Waiting, Identified,
  Valid, Ready, Locked, Handover needed, etc.) and a Flash button that unlocks
  only when the watch and firmware are both ready.
- Device pickers on the UART Terminal and Device Inspector pages are populated
  from scans and accept friendly "Name — address" entries or raw addresses.
- UART Terminal: connection status badge, Connect/Disconnect state, transcript
  with TX/RX colours, disabled Send until connected, Ctrl-C quick button, live
  hex-mode toggle, and advanced UUID options collapsed behind a checkbox.
- Device Inspector: hierarchical GATT tree (services → characteristics), UUID
  filter, Copy Selected UUID, status badge and summary card.
- Firmware Tools: friendly family hints, formatted inspection report, status
  badge, prebuilt picker and "Use in Flash Watch →" hand-off.
- Settings: human-readable labels/descriptions, proper checkboxes/comboboxes,
  saved status message, Reset Defaults, Run Diagnostics with pass/warn/fail
  badge, plus dark/light palette selection (applied on restart).
- Styled scrollbars/checkbuttons to match the theme; light theme palette added.

## 0.2.0 — UI, GUI, platform & protocol overhaul
## 0.2.0 — UI, GUI, platform & protocol overhaul

### Added
- Tkinter desktop GUI (`openwearota gui`, `openwearota-gui`) with Flash, UART,
  GATT Inspector, Firmware Inspector and Settings tabs + activity log.
- New terminal UI: styled banner/headers/tables, progress bars, prompts,
  interactive menu, `--plain`/`--no-color`/`--color`/`--no-banner`.
- New commands: `detect`, `gatt`, `info`, `doctor`, `config`, `gui`, `menu`;
  `scan` now supports `--timeout`, `--name`, `--min-rssi`, `--json`.
- Offline firmware pre-flight (`openwearota info`, automatic before flash) for
  raw `.bin`, Intel HEX (`.hex`/`.hex4`/`.hex16`) and OnMicro `.zip` packages.
- App-mode handover + reconnect flow for SHB/SLB (`0102`/`0103`) and Realsil
  (`0x01` + rescan for DFU device / `BeeTgt`).
- Realsil AES-256-ECB START_DFU metadata support using the SDK default key
  (pure-Python implementation, no extra dependency), with
  `--realsil-plaintext` fallback; >100 KiB big-image skip workaround is now
  implemented (`--no-big-image-skip` to disable).
- OnMicro ZIP slot parsing (`app`/`cfg`/`patch`/`user`), ISP chip-info query,
  OTA handshake and clearly-labelled unverified streaming.
- JieLi RCSP stream reassembly across fragmented notifications, proper MTU
  chunk sizing (`MTU - 15`), resend/progress guards, safe exit on failure, and
  `GetTargetInfo` name parsing.
- Beken async control-frame handling during streaming (resend + block-size
  change with ACK), corrected payload offsets, reboot cleanup.
- SLB offset parsing fix, resend/stall guards, per-burst packet counts, pacing
  option, version reply parsing, secure-firmware pre-check.
- PhyPlus dedicated family detection/routing, progress reporting, response
  matching/timeout handling.
- Telink mid-transfer status handling, end-of-flash status loop (distinguishes
  Started/Busy from Success/Rebooting), progress callback, cleanup.
- UART bridge refactor (`UartBridge` class), hex input mode, `--command` +
  `--listen` scripting mode, `--force`, connection cleanup.
- Persistent JSON settings (`config show/get/set/reset`) and `OPENWEAROTA_CONFIG*`,
  `OPENWEAROTA_PREBUILTS` environment overrides.
- `doctor` diagnostics for Linux/BlueZ, macOS/CoreBluetooth, Windows/WinRT,
  WSL/Termux/container, rfkill, Tkinter, bleak, display and config.
- Unit test suite (51 tests) using fake BLE clients; all drivers, framing,
  CRC/AES, Intel HEX, firmware inspection, detection, config, UI and CLI tested.
- GitHub Actions CI/publish workflow, CHANGELOG, MANIFEST.in, .gitignore.

### Fixed
- `openwearota flash` passed `(family, chip_id)` tuple to the driver dispatcher
  (direct CLI flashing was broken).
- `FAMILY_NAMES`/`SDK_NOTES` lacked `phyplus`; SHB OTA (all three FF02/03/04
  characteristics) now routes to the PhyPlus driver as documented.
- Version mismatch between `pyproject.toml`, `__init__.py` and `--version`;
  version is now single-sourced from `openwearota.__version__`.
- Realsil `CONNECTION_PARAMETER_UPDATE` command was truncated to 9 bytes from
  an 11-byte pack, cutting off the supervision timeout field; now 9 bytes.
- Realsil control-point query was sent twice and used private `asyncio.Queue`
  internals; refactored to return the notification directly.
- Realsil flashing auto-detects DFU mode instead of always trying phase-1
  handover and returning failure.
- Beken resend/block-size payload offsets now follow payload bytes 4..7/4..5
  (with legacy fallback); version bank byte parsing fixed; notifications are
  drained during streaming instead of only `get_nowait()` immediately after a
  write.
- JieLi `CMD_OTA_SEND_BLOCK` chunk size exceeded ATT MTU (now `MTU - 15`
  including RCSP framing); reboot/exit no longer fails waiting for a reply from
  a rebooting device; parser no longer uses `assert`.
- SLB data-check offset was unpacked from raw[1] (inside the header/opcode)
  instead of the payload; fixed with fallback.
- Telink treated any status `< 16` (including "Started") as success; now only
  Success/Rebooting succeed.
- OnMicro `run_onmicro_upgrade` now honours `firmware_path` and package slots
  instead of ignoring the firmware argument.
- Removed stale committed `dist/` and `egg-info/`, added `.gitignore`.
- Prebuilt firmware lookup no longer depends on the current directory only;
  checks cwd, user data directory, package directory and env override.
- Commands that don't need BLE (`info`, `doctor`, `config`, `gui`) no longer
  fail when `bleak` is missing.

## 0.0.1a2 and earlier
- Initial alpha release with SHB/SLB, Telink, PhyPlus, JieLi, Beken, OnMicro
  and RealSil protocol implementations and terminal menu.
