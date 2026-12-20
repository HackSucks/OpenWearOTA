from openwearota.detect import (
    FAMILY_NAMES,
    SDK_NOTES,
    SERVICE_BEKEN,
    SERVICE_JIELI,
    SERVICE_ONMICRO_ISP,
    SERVICE_ONMICRO_OTA,
    SERVICE_REALSIL_DFU,
    SERVICE_REALSIL_OTA_NEW,
    SERVICE_REALSIL_OTA_OLD,
    SERVICE_SHB,
    SERVICE_SLB,
    SERVICE_TELINK_OTA,
    SHB_UUIDS,
    SLB_UUIDS,
    detect_chip_family,
    detect_shb_slb_mode,
    resolve_device,
)


def test_family_tables_cover_all_drivers():
    expected = {"shb_slb", "telink", "phyplus", "jieli", "beken", "onmicro", "realsil"}
    assert set(FAMILY_NAMES) == expected
    assert set(SDK_NOTES) == expected


def test_detect_each_service_fingerprint():
    assert detect_chip_family({SERVICE_REALSIL_DFU}) == "realsil"
    assert detect_chip_family({SERVICE_REALSIL_OTA_NEW}) == "realsil"
    assert detect_chip_family({SERVICE_REALSIL_OTA_OLD}) == "realsil"
    assert detect_chip_family({SERVICE_TELINK_OTA}) == "telink"
    assert detect_chip_family({SERVICE_JIELI}) == "jieli"
    assert detect_chip_family({SERVICE_BEKEN}) == "beken"
    assert detect_chip_family({SERVICE_ONMICRO_OTA}) == "onmicro"
    assert detect_chip_family({SERVICE_ONMICRO_ISP}) == "onmicro"
    assert detect_chip_family({SERVICE_SHB}) == "shb_slb"
    assert detect_chip_family({SERVICE_SLB}) == "shb_slb"
    assert detect_chip_family({"00000000-0000-0000-0000-000000000000"}) is None
    # Telink service wins over the shared d0ff version/OTA-reset service.
    assert detect_chip_family({SERVICE_TELINK_OTA, SERVICE_REALSIL_OTA_NEW}) == "telink"


def test_shb_slb_modes():
    assert detect_shb_slb_mode(set(SLB_UUIDS.values())) == "SLB_UPGRADE"
    assert detect_shb_slb_mode({SLB_UUIDS["fed7"]}) == "SLB_UPGRADE"
    assert detect_shb_slb_mode({SHB_UUIDS["ff03"]}) == "SHB_APP"
    assert detect_shb_slb_mode({SHB_UUIDS["ff02"], SHB_UUIDS["ff03"]}) == "SHB_APP"
    assert detect_shb_slb_mode(set(SHB_UUIDS.values())) == "SHB_OTA"
    assert detect_shb_slb_mode(set()) == "UNKNOWN"
    assert detect_shb_slb_mode({SHB_UUIDS["ff02"]}) == "UNKNOWN"


def test_resolve_routes_shb_ota_to_phyplus():
    family, mode = resolve_device({SERVICE_SHB}, set(SHB_UUIDS.values()))
    assert family == "phyplus"
    assert mode == "OTA"
    family, mode = resolve_device({SERVICE_SHB}, {SHB_UUIDS["ff03"]})
    assert family == "shb_slb" and mode == "SHB_APP"
    family, mode = resolve_device({SERVICE_SLB}, set(SLB_UUIDS.values()))
    assert family == "shb_slb" and mode == "SLB_UPGRADE"


def test_resolve_realsil_and_onmicro_modes():
    assert resolve_device({SERVICE_REALSIL_DFU}, set()) == ("realsil", "DFU")
    assert resolve_device({SERVICE_REALSIL_OTA_NEW}, set()) == ("realsil", "APP")
    assert resolve_device({SERVICE_ONMICRO_OTA}, set()) == ("onmicro", "OTA")
    assert resolve_device({SERVICE_ONMICRO_ISP}, set()) == ("onmicro", "ISP")
