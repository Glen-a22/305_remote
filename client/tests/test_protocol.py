"""协议层测试：文档第 12 节测试向量、边界与鉴权失败。"""

from __future__ import annotations

import struct

import pytest

from rdhost import protocol as P

KEY = P.parse_key("rd-dev-key-change-me")


def test_control_vector_byte_exact():
    pkt = P.build_control(KEY, 1, 100,
                          P.Frame(42, 0x186A0, -1234, 500,
                                  P.FLAG_DEADMAN | P.FLAG_ARM_REQ, 1))
    assert pkt.hex() == (
        "52440101010000006400000053fdf4b6287d4cd4"
        "2a000000a08601002efbf40121000100"
        "2a000000a08601002efbf40121000100")
    assert len(pkt) == P.CONTROL_PACKET_SIZE


def test_telemetry_parse_known_vector():
    raw = bytes.fromhex(
        "52440102010000000700000000b2c5612f2f943c"
        "a0860100f4012efb570200001900000003001e29")
    tel = P.parse_telemetry(raw, KEY, 1)
    assert (tel.t_ms, tel.speed_mmps, tel.steer_cdeg) == (0x186A0, 500, -1234)
    assert (tel.battery, tel.state, tel.fault_bits) == (87, 2, 0)
    assert (tel.can_age_ms, tel.rtt_ms, tel.loss_permille) == (25, 0, 3)
    assert (tel.fps, tel.cpu_pct) == (30, 41)
    assert tel.state_name == "REMOTE"
    assert tel.speed_mps == pytest.approx(0.5)
    assert tel.steer_deg == pytest.approx(-12.34)


def test_probe_vector():
    pkt = P.build_probe(KEY, 1, 5, 5, 0x186A0)
    assert pkt.hex() == "5244010301000000050000007fd7261835520b9605000000a0860100"
    assert len(pkt) == P.PROBE_PACKET_SIZE


def test_probe_ack_roundtrip():
    head = struct.pack("<2sBBII", P.MAGIC, P.VERSION, P.TYPE_PROBE_ACK, 1, 9)
    payload = struct.pack("<III", 5, 1234, 1300)
    import hmac
    tag = hmac.new(KEY, head + payload, "sha256").digest()[:8]
    ack = P.parse_probe_ack(head + tag + payload, KEY, 1)
    assert (ack.probe_seq, ack.t1_ms, ack.t2_ms) == (5, 1234, 1300)


def test_control_roundtrip_picks_newest_frame():
    old = P.Frame(7, 100, 100, 200, P.FLAG_DEADMAN, 1)
    new = P.Frame(8, 120, -300, 400, P.FLAG_DEADMAN | P.FLAG_ARM_REQ, 1)
    pkt = P.build_control(KEY, 1, 11, new, old)
    parsed = P.parse_control(pkt, KEY, 1)
    assert parsed.seq == 11
    assert parsed.newest.frame_seq == 8
    assert parsed.newest.steer_cdeg == -300
    assert parsed.newest.speed_mmps == 400
    assert parsed.newest.flags == P.FLAG_DEADMAN | P.FLAG_ARM_REQ
    assert parsed.newest.mode == 1


def test_tampered_packet_rejected():
    pkt = bytearray(P.build_control(KEY, 1, 1, P.Frame(1, 0, 0, 0, 0, 0)))
    pkt[30] ^= 0xFF
    with pytest.raises(P.ProtocolError):
        P.parse_control(bytes(pkt), KEY, 1)


def test_wrong_session_and_key_rejected():
    pkt = P.build_control(KEY, 2, 1, P.Frame(1, 0, 0, 0, 0, 0))
    with pytest.raises(P.ProtocolError):
        P.parse_control(pkt, KEY, 1)
    with pytest.raises(P.ProtocolError):
        P.parse_control(pkt, P.parse_key("other-key"), 2)


def test_magic_version_and_length():
    with pytest.raises(P.ProtocolError):
        P.parse_header(b"XX" + b"\x01" + b"\x01" + b"\x00" * 16)
    with pytest.raises(P.ProtocolError):
        P.parse_header(b"RD" + b"\x09" + b"\x01" + b"\x00" * 16)
    with pytest.raises(P.ProtocolError):
        P.parse_header(b"RD\x01")
    with pytest.raises(P.ProtocolError):
        P.parse_control(b"RD" + b"\x01" + b"\x01" + b"\x00" * 10, KEY)


def test_key_parsing():
    hex_key = "00112233445566778899aabbccddeeff" * 2
    assert P.parse_key(hex_key) == bytes.fromhex(hex_key)
    assert P.parse_key("rd-dev-key-change-me") == b"rd-dev-key-change-me"
    assert P.parse_key("中文密钥") == "中文密钥".encode()
    with pytest.raises(P.ProtocolError):
        P.parse_key("   ")


def test_frame_field_clamping():
    f = P.Frame(1, 0, 40000, -40000, 0xFFFF, 300)
    data = f.pack()
    got = P.Frame.unpack(data)
    assert got.steer_cdeg == 32767
    assert got.speed_mmps == -32768
    assert got.mode == 44  # 300 & 0xFF


def test_telemetry_tolerates_future_extra_bytes():
    head = struct.pack("<2sBBII", P.MAGIC, P.VERSION, P.TYPE_TELEMETRY, 1, 3)
    rec = struct.pack("<IhhBBHHHHBB", 1, 2, 3, 50, 0, 0, 10, 0, 0, 30, 40) + b"\xaa\xbb\xcc\xdd"
    import hmac
    tag = hmac.new(KEY, head + rec, "sha256").digest()[:8]
    tel = P.parse_telemetry(head + tag + rec, KEY, 1)
    assert tel.speed_mmps == 2 and tel.battery == 50


def test_flags_and_faults_text():
    assert P.flags_text(P.FLAG_DEADMAN | P.FLAG_ARM_REQ) == "DEADMAN|ARM_REQ"
    assert P.flags_text(0) == "0"
    assert P.fault_names(0b10001) == ["CAN_TIMEOUT", "CTRL_LOST"]
    assert "底盘失联" in P.fault_texts(1 << 0)


def test_wrap_delta():
    assert P.wrap_delta_u32(5, 3) == 2
    assert P.wrap_delta_u32(0, 0xFFFFFFFF) == 1


def test_selftest_all_pass():
    assert all(ok for _, ok, _ in P.selftest())
