# OpenWearOTA

OpenWearOTA re-purposes "e-waste" smartwatches into flashable microcontroller
boards. It talks to the watch over BLE using the same OTA protocol the watch's
own companion app would use, and pushes your own firmware instead of the OEM
image.

It is a from-scratch reimplementation of those OTA protocols, built by
reverse-engineering the FitPro app, and using a bit of vendor SDK code — not a
fork of anything. See [DOCUMENTATION.md](DOCUMENTATION.md) for exactly how each
protocol was recovered and what's confirmed vs. best-effort.

## What's new in 0.2.1

- **Intuitive guided GUI** (`openwearota gui` / `openwearota-gui`) built on
  tkinter: a four-step Flash Watch workflow with numbered cards, reactive
  buttons/badges, sidebar navigation, shared device pickers, Quick Guide,
  collapsible activity log, UART transcript, hierarchical GATT inspector,
  offline firmware tools, friendly settings and dark/light themes.

## What's new in 0.2.0

- **Graphical GUI mode** (`openwearota gui` / `openwearota-gui`) built on
  tkinter: scan/detect/flash, UART terminal, GATT inspector, offline firmware
  inspector and settings in a dark themed desktop window.
- **Overhauled terminal UI** with styled panels/tables, progress bars, clearer
  prompts, interactive menu, JSON output for scripting and a `doctor` command.
- **More firmware/format support**: raw `.bin`, Intel HEX (`.hex`/`.hex4`/
  `.hex16`), and OnMicro multi-slot `.zip` packages, plus offline pre-flight
  validation before connecting.
- **More platform/OS support**: explicit Linux/BlueZ, macOS/CoreBluetooth and
  Windows/WinRT handling, address-format hints, WSL/Termux/container detection,
  Windows ANSI support and platform diagnostics.
- **App-mode handover assistance** for SHB/SLB watches and Realsil RTL876x
  devices (send the enter-OTA command, rescan and reconnect to the OTA/DFU
  device automatically, e.g. `BeeTgt` or an incremented MAC).
- **Protocol fixes and hardening** across every driver — see
  [CHANGELOG.md](CHANGELOG.md) for the full list.

## Is my watch eligible?

If your watch pairs to an app called **FitPro** (or one of its same-APK,
different-splash-screen clones — DaFit, WearFit, VeryFit, etc.) and you found
it by scanning a QR code in the box rather than searching an app store, it's
almost certainly one of the chip families below.

## Supported chip families

| Family | Real silicon | Status |
|---|---|---|
| SHB/SLB ("3rd-gen" generic Chinese OTA) | YiChip-Ali-BLE (SLB side, unconfirmed) | ✅ SLB flashing + SHB app-mode handover |
| PhyPlus | PHY6222 / PHY6252 / PHY62xx | ✅ SDK 3.x single-partition flashing |
| Telink | TLSR8232 / TLSR8253 / TLSR82xx | ✅ Flashing implemented |
| JieLi (RCSP) | AC695N / AC696x | ✅ Flashing implemented (resumable) |
| Beken | BK3431 / BK3432 / BK3266 | ✅ Flashing implemented |
| OnMicro | OM6620 family | ⚠️ Detect + package slots + unverified streaming |
| RealSil (RTK) | RTL876x | ✅ DFU flashing (+ app-mode handover, AES default key) |

Detection works for all seven; if your watch isn't on this list at all,
OpenWearOTA falls back to dumping every GATT service/characteristic UUID it
found (`openwearota detect --gatt <addr>` or the Inspector tab) so the chip can
still be identified manually.

## Supported platforms

- **Linux** — BlueZ (native; not WSL/Termux for BLE)
- **macOS** — CoreBluetooth (device addresses are UUIDs; grant Bluetooth permission)
- **Windows** — WinRT (`AA:BB:CC:DD:EE:FF` addresses)
- **Python** 3.10–3.14
- `python3-tk` is only needed for GUI mode; the CLI works in headless sessions.

Run `openwearota doctor` to check Python, `bleak`, Tkinter, Bluetooth adapter /
rfkill / BlueZ availability and display setup.

## Install

```bash
pip install openwearota
```

To upgrade an existing install:

```bash
pip install --upgrade openwearota
```

Development extras:

```bash
pip install "openwearota[dev]"
```

## Usage

### Interactive terminal menu

```bash
openwearota
```

It scans, detects the chipset, walks you through firmware selection (including
prebuilt images discovered in `prebuilts/`), validates the image, warns about
mismatches, and flashes with a live progress bar.

### Graphical mode

```bash
openwearota gui
# or
openwearota-gui
```

The window is organised around a guided **Flash Watch** page with four numbered
steps (Find → Connect & Identify → Choose Firmware → Flash). Buttons unlock as
each step becomes valid, the Flash button only turns on when the watch and
firmware are both ready, and status badges explain what is missing. A sidebar
switches between **Flash Watch**, **UART Terminal**, **Device Inspector**,
**Firmware Tools** and **Settings**; **Quick Guide** explains the workflow and
the collapsible **Activity Log** auto-opens when an error occurs. Works on
Linux/macOS/Windows desktops with dark or light themes.

### Scripting / direct commands

```bash
openwearota scan
openwearota scan --timeout 5 --name watch --json
openwearota detect AA:BB:CC:DD:EE:FF --gatt
openwearota flash AA:BB:CC:DD:EE:FF firmware.bin -y
openwearota flash AA:BB:CC:DD:EE:FF firmware.hex --dry-run
openwearota flash AA:BB:CC:DD:EE:FF rtk.bin --enter-ota
openwearota uart  AA:BB:CC:DD:EE:FF          # BLE-serial bridge for custom/MicroPython firmware
openwearota uart  AA:BB:CC:DD:EE:FF --command "help()" --listen 2
openwearota info  firmware.bin --family telink
openwearota gatt  AA:BB:CC:DD:EE:FF
openwearota doctor
openwearota config show
openwearota config set telink_pace_ms 12
```

Useful `flash` flags:

| Flag | Meaning |
|---|---|
| `-y, --yes` | skip confirmation (required in non-interactive scripts) |
| `--dry-run` | connect, detect, validate firmware; write nothing |
| `--enter-ota` | allow app-mode handover + reconnect (SHB/SLB or Realsil) |
| `--limit-function` | Realsil: device is already in DFU mode |
| `--realsil-plaintext` | Realsil: send plaintext START_DFU metadata |
| `--no-big-image-skip` | Realsil: disable the >100 KiB skip workaround |
| `--flash-addr` / `--run-addr` | PhyPlus addresses (default `0x11000000`) |
| `--onmicro-slot {app,cfg,patch,user}` | slot to send from an OnMicro `.zip` |
| `--pace-ms` | override inter-packet pacing |
| `--log-file` | append the flash log to a file |

All commands accept `--no-color`, `--plain`, `--no-banner` and `-v/--verbose`
(before or after the subcommand).

### Firmware formats

- `.bin` — raw firmware image (all families)
- Intel HEX `.hex` / `.hex4` / `.hex16` — flattened for OTA, with a warning if
  the load address is non-zero
- `.zip` — OnMicro FitPro packages with `app_*.bin`, `cfg_*.bin`,
  `patch_*.bin`, `user_*.bin` slots

`openwearota info <file>` shows parsed headers, Telink version bytes, SLB
resource addresses, Realsil header fields, OnMicro slots and family warnings.

### Settings

Persistent JSON config lives at:

- Linux: `~/.config/openwearota/config.json` (or `$XDG_CONFIG_HOME`)
- macOS: `~/Library/Application Support/OpenWearOTA/config.json`
- Windows: `%APPDATA%\OpenWearOTA\config.json`

Settings include `scan_timeout`, `connect_timeout`, `mtu`, `telink_pace_ms`,
`flash_confirm`, `verify_firmware`, `color`, `gui_theme`, `log_file`,
`uart_pace_s` and `uart_hex`.

## Progress

Even once tagged as a real release, treat flashing as **Alpha/Beta quality**:
the SHB/SLB, PhyPlus, Telink, JieLi, Beken, and RealSil flows have each flashed
real hardware, but OnMicro is not yet trustworthy for anything but detection
and package inspection (see the table above).

> NOTE: If you are developing custom firmware for your watch, you MUST implement UART over BLE as according to `uart.py`, otherwise you will have no way to communicate with the watch unless you solder to SWD-like pads and UART Tx/Rx. if you also do not implement the same OTA functionality (check documentation and driver files if starting from scratch), you will only have one single flash forever until you do same SWD-like and UART soldering.

> **⚠️ You can brick your watch with this tool.** OpenWearOTA will tell you
> the detected chipset before writing anything, but it cannot verify that the
> firmware *file* you point it at was actually built for that chipset — that's
> on you. Compile against the SDK matching your watch's specific chip, and
> don't interrupt power or the BLE connection mid-flash.

## Troubleshooting

- **`bleak` not installed / no adapter found**: `pip install bleak`, check
  `openwearota doctor`; on Linux ensure `bluetoothd` is running and
  `rfkill list` does not show Bluetooth blocked.
- **Watch in app mode (SHB_APP / Realsil APP)**: re-run with `--enter-ota`
  (CLI) or keep "Automatically perform app-mode handover and reconnect"
  enabled (GUI). Wait a few seconds for the watch to re-advertise; Realsil DFU
  devices often advertise as `BeeTgt` or with the last MAC octet incremented.
- **macOS addresses look like UUIDs**: that is normal CoreBluetooth behaviour.
- **GUI won't start on Linux**: install `python3-tk`; ensure a DISPLAY or
  Wayland session exists, otherwise use the terminal menu.
- **Telink status 19**: some firmware enforces monotonic version numbers; use
  a higher version.
- **Telink status 18**: charge the watch first.
- **OnMicro**: flashing is intentionally reported as unverified until the full
  ACK/retry handshake is captured from a real FitPro session.

## Development

```bash
pip install -e ".[dev]"
pytest
xvfb-run -a openwearota gui --smoke-test   # optional headless GUI check
python -m build
```

The protocol test suite uses fake BLE clients, so it runs without a watch or
Bluetooth adapter.

## Contributing

The most useful contributions right now are the ones DOCUMENTATION.md asks
for directly: confirmation of OnMicro's full block-transfer/ACK handshake, and
a packet capture of a real SHB-mode OTA in progress — DOCUMENTATION.md §1.8
and §1.8b document two different opcode-numbering schemes for the same GATT
fingerprint (likely two PhyPlus SDK generations), and it's not yet confirmed
which one any specific watch in the wild actually speaks. If you extend the
protocol reference, keep its standard — cite what you actually observed
(decompiled code path, vendor SDK source path, or a packet capture), and mark
anything inferred as best-effort rather than presenting a guess as fact.

You can fork and mess around with this project as much as you please.

## License

GPLv3 — see [LICENSE](LICENSE)
