"""Driver registry metadata for supported watch chip families."""
from __future__ import annotations

DRIVER_INFO = {
    "shb_slb": {
        "module": "shb_slb",
        "status": "implemented",
        "formats": [".bin", ".hex"],
        "phases": ["SLB flat-bin OTA", "SHB app-mode handover"],
    },
    "telink": {
        "module": "telink",
        "status": "implemented",
        "formats": [".bin", ".hex"],
        "phases": ["single characteristic OTA"],
    },
    "phyplus": {
        "module": "phyplus",
        "status": "implemented",
        "formats": [".bin", ".hex"],
        "phases": ["SDK 3.x single-partition OTA"],
    },
    "jieli": {
        "module": "jieli",
        "status": "implemented",
        "formats": [".bin", ".hex"],
        "phases": ["RCSP update mode", "resumable blocks"],
    },
    "beken": {
        "module": "beken",
        "status": "implemented",
        "formats": [".bin", ".hex"],
        "phases": ["block streaming", "async resend/block-size control"],
    },
    "onmicro": {
        "module": "omnicro",
        "status": "partial",
        "formats": [".bin", ".zip"],
        "phases": ["ISP chip info", "OTA handshake", "unverified streaming"],
    },
    "realsil": {
        "module": "realsil",
        "status": "implemented",
        "formats": [".bin"],
        "phases": ["app-mode handover", "DFU control point transfer"],
    },
}
