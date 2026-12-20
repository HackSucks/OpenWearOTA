from openwearota.aes import aes256_ecb_encrypt, aes256_ecb_encrypt_block
from openwearota.crc import crc16_arc, crc16_xmodem, telink_crc16
from openwearota.drivers.telink import build_telink_end_packet, build_telink_packet


def test_crc_known_vectors():
    # crc16_xmodem defaults to init 0xFFFF (CRC-16/CCITT-FALSE check value).
    assert crc16_xmodem(b"123456789") == 0x29B1
    # Passing init 0 gives classic CRC-16/XMODEM.
    assert crc16_xmodem(b"123456789", 0) == 0x31C3
    assert crc16_arc(b"123456789") == 0xBB3D


def test_telink_packet_crc_is_over_first_18_bytes():
    chunk = bytes(range(16))
    pkt = build_telink_packet(0x1234, chunk)
    assert len(pkt) == 20
    assert pkt[0:2] == bytes([0x34, 0x12])
    assert pkt[2:18] == chunk
    crc = pkt[18] | (pkt[19] << 8)
    assert crc == telink_crc16(pkt[:18])
    end = build_telink_end_packet(7)
    assert len(end) == 20
    assert end[0:2] == bytes([7, 0])
    assert end[2:18] == b"\xff" * 16
    assert (end[18] | (end[19] << 8)) == telink_crc16(end[:18])


def test_telink_packet_truncates_oversized_chunk():
    pkt = build_telink_packet(0, bytes(range(32)))
    assert len(pkt) == 20


def test_aes256_nist_vector():
    key = bytes(range(32))
    pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    ct = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")
    assert aes256_ecb_encrypt_block(key, pt) == ct
    assert aes256_ecb_encrypt(key, pt * 2) == ct * 2


def test_aes_rejects_bad_sizes():
    import pytest
    with pytest.raises(ValueError):
        aes256_ecb_encrypt_block(b"short", b"0" * 16)
    with pytest.raises(ValueError):
        aes256_ecb_encrypt_block(bytes(32), b"short")
    with pytest.raises(ValueError):
        aes256_ecb_encrypt(bytes(32), b"not multiple of 16")
