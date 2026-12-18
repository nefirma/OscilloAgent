import errno
import fcntl
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oscilloagent  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_usb_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(oscilloagent, "default_lock_path",
                        lambda: tmp_path / ".oscilloagent-test.lock")





# ---------------------------------------------------------------------------
# Independent synthetic capture builders (struct.pack, no parser helpers)

def crc32_of(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def rcc_cfgr(sw=2, pllsrc=1, pllxtpre=0, pllmul=7, hpre=0, ppre2=0, adcpre=2):
    v = sw & 3
    v |= (hpre & 0xF) << 4
    v |= (ppre2 & 7) << 11
    v |= (adcpre & 3) << 14
    v |= (pllsrc & 1) << 16
    v |= (pllxtpre & 1) << 17
    v |= (pllmul & 0xF) << 18
    return v


def make_info(fw="0.2", readonly=0):
    data = bytearray(64)
    data[0:4] = b"SCLP"
    struct.pack_into("<HH", data, 4, 1, 64)
    fb = fw.encode("ascii")[:16]
    data[8:8 + len(fb)] = fb
    struct.pack_into("<II", data, 24, 0x11111111, 0x22222222)
    struct.pack_into("<HHHH", data, 32, 128, 3072, 1024, 6)
    data[40] = readonly
    return bytes(data)


def make_status(capture_state=1, scan_mode=2, sync_mode=3, run_hold=0,
                capture_id=0x10001, dma_errors=0, scan_stalls=0):
    data = bytearray(32)
    data[0:4] = b"SCST"
    struct.pack_into("<HB", data, 4, 1, capture_state)
    data[7] = scan_mode
    struct.pack_into("<I", data, 8, capture_id)
    data[12] = run_hold
    data[13] = sync_mode
    struct.pack_into("<HHH", data, 16, 100, 500, 20)
    data[22] = 0
    data[23] = 1
    struct.pack_into("<HH", data, 24, dma_errors, scan_stalls)
    return bytes(data)


DIAG_DEFAULTS = {
    "magic": b"SCFD",
    "protocol_version": 1,
    "size": 128,
    "episodes": 3,
    "episodes_closed_level1": 11,
    "episodes_closed_level2": 12,
    "episodes_closed_level3": 13,
    "episodes_reached_level3": 14,
    "starts_level3": 15,
    "dma_errors": 16,
    "scan_stalls": 17,
    "open_level": 2,
    "record_valid": 1,
    "fault_kind": 2,
    "outcome": 3,
    "capture_id": 0x01020304,
    "uptime_ms": 0x02030405,
    "time_base_index": 5,
    "previous_time_base_index": 6,
    "scan_mode": 7,
    "place": 4,
    "since_set_base_ms": 0x03040506,
    "scan_samples": 0x04050607,
    "scan_period_cycles": 1000,
    "adc1_sr_first": 0x1002,
    "adc1_sr_second": 0x2002,
    "adc1_cr1": 0x11111111,
    "adc1_cr2": 0x12121212,
    "adc1_sqr3": 0x13131313,
    "dma_isr": 0x14141414,
    "dma_ccr1": 0x15151515,
    "dma_cndtr_first": 301,
    "dma_cndtr_second": 302,
    "dma_cpar1": 0x16161616,
    "dma_cmar1": 0x17171717,
    "rcc_cfgr": 0x18181818,
    "rcc_apb2enr": 0x19191919,
    "rcc_ahbenr": 401,
    "rcc_apb2rstr_low": 402,
    "tim1_cr1": 501,
    "tim1_sr": 502,
    "tim1_psc": 503,
    "tim1_arr": 504,
    "tim1_ccr1": 505,
    "tim1_cnt_first": 506,
    "tim1_cnt_second": 507,
    "tim1_ccer": 508,
    "tim1_ccmr1": 509,
    "tim1_bdtr": 510,
    "read_gap_cycles": 2500,
    "adc_calibration_timeouts": 601,
}


def make_diag(fix_crc=True, **overrides):
    f = dict(DIAG_DEFAULTS)
    f.update(overrides)
    data = bytearray(128)
    data[0:4] = f["magic"]
    struct.pack_into("<HH", data, 4, f["protocol_version"], f["size"])
    struct.pack_into("<8H", data, 8, f["episodes"], f["episodes_closed_level1"],
                     f["episodes_closed_level2"], f["episodes_closed_level3"],
                     f["episodes_reached_level3"], f["starts_level3"],
                     f["dma_errors"], f["scan_stalls"])
    struct.pack_into("<4B", data, 24, f["open_level"], f["record_valid"],
                     f["fault_kind"], f["outcome"])
    struct.pack_into("<II", data, 28, f["capture_id"], f["uptime_ms"])
    struct.pack_into("<4B", data, 36, f["time_base_index"],
                     f["previous_time_base_index"], f["scan_mode"], f["place"])
    struct.pack_into("<III", data, 40, f["since_set_base_ms"],
                     f["scan_samples"], f["scan_period_cycles"])
    struct.pack_into("<HH", data, 52, f["adc1_sr_first"], f["adc1_sr_second"])
    struct.pack_into("<5I", data, 56, f["adc1_cr1"], f["adc1_cr2"],
                     f["adc1_sqr3"], f["dma_isr"], f["dma_ccr1"])
    struct.pack_into("<HH", data, 76, f["dma_cndtr_first"], f["dma_cndtr_second"])
    struct.pack_into("<4I", data, 80, f["dma_cpar1"], f["dma_cmar1"],
                     f["rcc_cfgr"], f["rcc_apb2enr"])
    struct.pack_into("<HH", data, 96, f["rcc_ahbenr"], f["rcc_apb2rstr_low"])
    struct.pack_into("<10H", data, 100, f["tim1_cr1"], f["tim1_sr"],
                     f["tim1_psc"], f["tim1_arr"], f["tim1_ccr1"],
                     f["tim1_cnt_first"], f["tim1_cnt_second"], f["tim1_ccer"],
                     f["tim1_ccmr1"], f["tim1_bdtr"])
    struct.pack_into("<HH", data, 120, f["read_gap_cycles"],
                     f["adc_calibration_timeouts"])
    if f["record_valid"] == 0:
        data[26:124] = bytes(98)
    if fix_crc:
        struct.pack_into("<I", data, 124, crc32_of(bytes(data[:124])))
    return bytes(data)


HEADER_DEFAULTS = {
    "magic": b"SCAP",
    "protocol_version": 1,
    "header_size": 128,
    "capture_id": 0x00010001,
    "data_crc32": 0,
    "buffer_size": 3072,
    "valid_samples": 3072,
    "first_index": 0,
    "trigger_index": 100,
    "segment_size": 1024,
    "significant_bits": 12,
    "trigger_kind": 1,
    "flags": 1 << 1,
    "rcc_cfgr": rcc_cfgr(),
    "tim1_psc": 11,
    "tim1_arr": 6,
    "tim1_ccr1": 0,
    "tim1_cr1": 0,
    "adc1_cr1": 110,
    "adc1_cr2": 0,
    "adc1_smpr1": 0,
    "adc1_smpr2": 0,
    "adc1_sqr1": 0,
    "adc1_sqr3": 0,
    "range_switches": 0,
    "tim2_ccr4": 0,
    "tim2_arr": 0,
    "v0": 128,
    "vt": 0,
    "vs": 0,
    "km": 2956,
    "y_posm": 0,
    "y_posn": 0,
    "offset_calibration": 100,
    "range_calibration": 100,
    "time_base_index": 0,
    "voltage_range_index": 0,
    "attenuator": 0,
    "sync_mode": 0,
    "trigger_slope": 0,
    "calibration_source": 0,
    "microvolts_per_pixel": 400,
    "nanoseconds_per_pixel": 1000,
    "trigger_threshold1": 3000,
    "trigger_threshold2": 1000,
    "dma_ccr1": 0,
    "dma_cndtr": 0,
    "usb_requests": 0,
    "trigger_position_menu": 3072,
    "run_hold": 0,
    "reserved_119": 0,
    "reserved_120": 0,
    "clock_check": 0,
    "clock_excess": 0,
}


def make_header(fix_crc=True, **overrides):
    f = dict(HEADER_DEFAULTS)
    f.update(overrides)
    data = bytearray(128)
    data[0:4] = f["magic"]
    struct.pack_into("<HH", data, 4, f["protocol_version"], f["header_size"])
    struct.pack_into("<II", data, 8, f["capture_id"], f["data_crc32"])
    struct.pack_into("<HHHHH", data, 16, f["buffer_size"], f["valid_samples"],
                     f["first_index"], f["trigger_index"], f["segment_size"])
    struct.pack_into("<BB", data, 26, f["significant_bits"], f["trigger_kind"])
    struct.pack_into("<II", data, 28, f["flags"], f["rcc_cfgr"])
    struct.pack_into("<HHHH", data, 36, f["tim1_psc"], f["tim1_arr"],
                     f["tim1_ccr1"], f["tim1_cr1"])
    struct.pack_into("<IIIIII", data, 44, f["adc1_cr1"], f["adc1_cr2"],
                     f["adc1_smpr1"], f["adc1_smpr2"], f["adc1_sqr1"], f["adc1_sqr3"])
    struct.pack_into("<HHHHHHHH", data, 68, f["range_switches"], f["tim2_ccr4"],
                     f["tim2_arr"], f["v0"], f["vt"], f["vs"], f["km"], f["y_posm"])
    struct.pack_into("<h", data, 84, f["y_posn"])
    struct.pack_into("<HH", data, 86, f["offset_calibration"], f["range_calibration"])
    struct.pack_into("<6B", data, 90, f["time_base_index"], f["voltage_range_index"],
                     f["attenuator"], f["sync_mode"], f["trigger_slope"],
                     f["calibration_source"])
    struct.pack_into("<II", data, 96, f["microvolts_per_pixel"], f["nanoseconds_per_pixel"])
    struct.pack_into("<hh", data, 104, f["trigger_threshold1"], f["trigger_threshold2"])
    struct.pack_into("<I", data, 108, f["dma_ccr1"])
    struct.pack_into("<HHH", data, 112, f["dma_cndtr"], f["usb_requests"],
                     f["trigger_position_menu"])
    cc = overrides.get("clock_check", overrides.get("reserved_119", f["reserved_119"]))
    ce = overrides.get("clock_excess", overrides.get("reserved_120", f["reserved_120"]))
    struct.pack_into("<BB", data, 118, f["run_hold"], cc)
    struct.pack_into("<i", data, 120, ce)
    if fix_crc:
        struct.pack_into("<I", data, 124, crc32_of(bytes(data[:124])))
    return bytes(data)


def make_data(samples=None, valid=3072, first_index=0, fill=2048, raw_override=None):
    if raw_override is not None:
        return raw_override
    if samples is None:
        samples = [((i * 7) % 4000) for i in range(valid)]
    buf = [fill] * 3072
    for i, v in enumerate(samples):
        buf[(first_index + i) % 3072] = v
    return struct.pack("<3072H", *buf)


def make_capture(valid=3072, first_index=0, trigger_index=100, samples=None,
                 data=None, raw_override=None, **header_overrides):
    if data is None:
        data = make_data(samples=samples, valid=valid, first_index=first_index,
                         raw_override=raw_override)
    h = dict(valid_samples=valid, first_index=first_index,
             trigger_index=trigger_index, data_crc32=crc32_of(data))
    h.update(header_overrides)
    header_bytes = make_header(**h)
    return header_bytes, data, header_bytes + data


class FakeTransport:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []
        self.closed = False

    def control_in(self, request, value=0, index=0, length=0, timeout_ms=2000):
        self.calls.append((request, value, index, length))
        return self.responder(request, value, index, length)

    def close(self):
        self.closed = True


def good_responder(header_bytes, data, status_bytes=None):
    id16 = struct.unpack_from("<I", header_bytes, 8)[0] & 0xFFFF

    def responder(req, value, index, length):
        if req == 0x53:
            if value == 0 and index == 0:
                return header_bytes
            if value == id16 and index == 0:
                return header_bytes
            if value == id16 and 1 <= index <= 6:
                return data[(index - 1) * 1024:index * 1024]
        if req == 0x52:
            return status_bytes if status_bytes is not None else make_status()
        raise AssertionError(f"unexpected request {req:#x} {value} {index} {length}")
    return responder


# ---------------------------------------------------------------------------
# Transport constants and discovery

def test_ioctl_struct_layout():
    assert ctypes_sizeof_voidp() in (4, 8)
    if ctypes_sizeof_voidp() == 8:
        assert oscilloagent.USBDEVFS_CONTROL == 0xC0185500
        assert 24 == oscilloagent.ctypes.sizeof(oscilloagent._UsbdevfsCtrlTransfer)
    else:
        assert 16 == oscilloagent.ctypes.sizeof(oscilloagent._UsbdevfsCtrlTransfer)


def ctypes_sizeof_voidp():
    return oscilloagent.ctypes.sizeof(oscilloagent.ctypes.c_void_p)


def test_sysfs_discovery(tmp_path):
    root = tmp_path / "sys"
    devroot = tmp_path / "dev"
    good = root / "1-2"
    good.mkdir(parents=True)
    (good / "idVendor").write_text("0483\n")
    (good / "idProduct").write_text("5720\n")
    (good / "product").write_text("STM32 Mass Storage\n")
    (good / "busnum").write_text("1\n")
    (good / "devnum").write_text("4\n")
    other = root / "1-3"
    other.mkdir()
    (other / "idVendor").write_text("1234\n")
    (other / "idProduct").write_text("5678\n")
    (other / "product").write_text("STM32 Mass Storage\n")
    (other / "busnum").write_text("1\n")
    (other / "devnum").write_text("5\n")
    found = oscilloagent.UsbfsTransport.discover(str(root), str(devroot))
    assert found == [(1, 4, "STM32 Mass Storage", os.path.join(str(devroot), "001", "004"))]


def test_no_permission_message(tmp_path, monkeypatch):
    monkeypatch.setattr(oscilloagent.UsbfsTransport, "discover",
                        classmethod(lambda cls, **kw: [
                            (1, 2, "STM32 Mass Storage", "/dev/bus/usb/001/002")]))

    def deny(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(oscilloagent.os, "open", deny)
    with pytest.raises(oscilloagent.AccessDenied) as ei:
        oscilloagent.connect_device()
    assert "70-oscilloagent.rules" in str(ei.value)
    assert "udev" in str(ei.value)
    assert ei.value.exit_code == 2


# ---------------------------------------------------------------------------
# Parsing strictness

def test_parse_info_status_strict():
    info = oscilloagent.parse_info(make_info("0.3", readonly=1))
    assert info["magic"] == "SCLP"
    assert info["firmware_version"] == "0.3"
    assert info["readonly_config"] is True
    assert info["buffer_size"] == 3072 and info["block_count"] == 6
    st = oscilloagent.parse_status(make_status(capture_state=2, scan_mode=0,
                                           sync_mode=1, run_hold=1))
    assert st["capture_state_name"] == "ready"
    assert st["sync_mode_name"] == "NORM"
    assert st["run_hold_name"] == "hold"
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_info(b"SCLP" + b"\0" * 60)
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_status(b"SCST" + b"\0" * 28)
    st2 = oscilloagent.parse_status(make_status(dma_errors=5, scan_stalls=2))
    assert st2["dma_errors"] == 5
    assert st2["scan_stalls"] == 2


@pytest.mark.parametrize("overrides", [
    {"magic": b"XCAP"},
    {"protocol_version": 2},
    {"header_size": 64},
    {"buffer_size": 1024},
    {"segment_size": 512},
    {"significant_bits": 10},
    {"valid_samples": 3073},
    {"first_index": 3072},
    {"trigger_index": 3072},
    {"dma_cndtr": 1},
    {"capture_id": 0x00010000},
])
def test_header_implausible_fields_rejected(overrides):
    hb = make_header(**overrides)
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_header(hb)


def test_header_crc_rejected():
    hb = bytearray(make_header())
    hb[120] ^= 1
    with pytest.raises(oscilloagent.ProtocolError) as ei:
        oscilloagent.parse_header(bytes(hb))
    assert "CRC" in str(ei.value)


# ---------------------------------------------------------------------------
# Capture read and retries

@pytest.mark.parametrize("first_index", [0, 1024, 2048])
def test_good_capture_order_and_gaps(first_index):
    samples = [((i * 13 + 17) % 4000) for i in range(3072)]
    hb, data, _ = make_capture(first_index=first_index, samples=samples)
    tr = FakeTransport(good_responder(hb, data))
    cap = oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    assert cap.header_bytes == hb and cap.data_bytes == data
    analyses, adc, phys, _volts = oscilloagent.analyze_capture(cap.header, cap.data_bytes)
    assert adc == samples
    assert phys[0] == first_index
    assert phys == [(first_index + i) % 3072 for i in range(3072)]
    assert analyses["continuity"]["verified"] is False
    assert analyses["continuity"]["architecture"] == "software_rearm"
    assert analyses["continuity"]["possible_gaps_after_index"] == [1023, 2047]
    assert analyses["continuity"]["lost_samples"] is None
    assert analyses["continuity"]["clock_check"]["status"] == "not_measured"


def test_partial_capture_2048_valid():
    samples = [1000 + (i % 500) for i in range(2048)]
    hb, data, _ = make_capture(valid=2048, first_index=0, samples=samples,
                               flags=(1 << 4) | (1 << 1))
    tr = FakeTransport(good_responder(hb, data))
    cap = oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    analyses, adc, phys, _ = oscilloagent.analyze_capture(cap.header, cap.data_bytes)
    assert len(adc) == 2048 and adc == samples
    assert analyses["samples"]["valid_count"] == 2048
    assert analyses["continuity"]["possible_gaps_after_index"] == [1023]
    assert "fewer_valid_samples" in analyses["flags"]


def test_not_ready_then_ready():
    hb, data, _ = make_capture()
    base = good_responder(hb, data)
    state = {"stalls": 2}

    def responder(req, value, index, length):
        if req == 0x53 and value == 0 and index == 0 and state["stalls"] > 0:
            state["stalls"] -= 1
            raise oscilloagent.Stall()
        return base(req, value, index, length)
    sleeps = []
    t = {"now": 0.0}
    tr = FakeTransport(responder)
    cap = oscilloagent.read_capture(tr, timeout=2.0, sleep=lambda s: (sleeps.append(s), t.__setitem__("now", t["now"] + s)), clock=lambda: t["now"])
    assert cap.data_bytes == data
    assert sleeps == [0.25, 0.25]


def test_not_ready_timeout_exit3_with_advice(capsys, monkeypatch, tmp_path):
    def responder(req, value, index, length):
        if req == 0x53:
            raise oscilloagent.Stall()
        if req == 0x52:
            return make_status(capture_state=1, scan_mode=2, sync_mode=3, run_hold=0)
        raise AssertionError

    sleeps = []
    t = {"now": 0.0}
    tr = FakeTransport(responder)
    with pytest.raises(oscilloagent.NotReady) as ei:
        oscilloagent.read_capture(
            tr, timeout=1.0,
            sleep=lambda s: (sleeps.append(s), t.__setitem__("now", t["now"] + s)),
            clock=lambda: t["now"])
    msg = str(ei.value)
    assert "SCAN" in msg and "HOLD" in msg
    assert ei.value.exit_code == 3
    assert len(sleeps) >= 4

    # Exit code via CLI, timeout 0 avoids sleeping.
    monkeypatch.setattr(oscilloagent, "connect_device",
                        lambda **kw: (FakeTransport(responder), oscilloagent.parse_info(make_info())))
    rc = oscilloagent.main(["capture", "--out", str(tmp_path), "--name", "x",
                        "--timeout", "0"])
    assert rc == 3
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "HOLD" in err and "\n" in err


def test_not_ready_message_reports_dma_error_counters_growth():
    counters = {"calls": 0}

    def responder(req, value, index, length):
        if req == 0x53:
            raise oscilloagent.Stall()
        if req == 0x52:
            counters["calls"] += 1
            return make_status(capture_state=1, scan_mode=2, sync_mode=3,
                               dma_errors=counters["calls"], scan_stalls=2)
        raise AssertionError

    t = {"now": 0.0}

    def sleep(dt):
        t["now"] += dt

    tr = FakeTransport(responder)
    with pytest.raises(oscilloagent.NotReady) as ei:
        oscilloagent.read_capture(tr, timeout=0.5, sleep=sleep, clock=lambda: t["now"])
    msg = str(ei.value)
    assert "DMA errors" in msg and "scan stalls" in msg
    assert "grew during the wait" in msg
    assert "diag" in msg
    # Nonzero counters without growth are also named.
    tr2 = FakeTransport(lambda req, value, index, length: (
        make_status(capture_state=1, scan_mode=2, sync_mode=3,
                    dma_errors=4, scan_stalls=3)
        if req == 0x52 else (_ for _ in ()).throw(oscilloagent.Stall())))
    with pytest.raises(oscilloagent.NotReady) as ei2:
        oscilloagent.read_capture(tr2, timeout=0.0, sleep=lambda s: None,
                              clock=lambda: 0.0)
    assert "DMA errors 4" in str(ei2.value) and "scan stalls 3" in str(ei2.value)
    assert "diag" in str(ei2.value)


def test_capture_changes_between_blocks_stall_then_retry():
    hb1, data1, _ = make_capture(capture_id=0x00010001)
    hb2, data2, _ = make_capture(capture_id=0x00020002)
    base1 = good_responder(hb1, data1)
    base2 = good_responder(hb2, data2)
    state = {"attempt": 0}

    def responder(req, value, index, length):
        if req == 0x53 and value == 0 and index == 0:
            state["attempt"] += 1
            return hb1 if state["attempt"] == 1 else hb2
        if state["attempt"] == 1:
            if req == 0x53 and index == 3 and value == 1:
                raise oscilloagent.Stall()
            return base1(req, value, index, length)
        return base2(req, value, index, length)

    tr = FakeTransport(responder)
    cap = oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    assert cap.header["capture_id"] == 0x00020002
    assert cap.data_bytes == data2


def test_capture_header_id_changes_at_end_then_retry():
    hb1, data1, _ = make_capture(capture_id=0x00010001)
    hb2, data2, _ = make_capture(capture_id=0x00020002)
    base1 = good_responder(hb1, data1)
    base2 = good_responder(hb2, data2)
    state = {"attempt": 0, "end_header_done": False}

    def responder(req, value, index, length):
        if req == 0x53 and value == 0 and index == 0:
            state["attempt"] += 1
            state["end_header_done"] = False
            return hb1 if state["attempt"] == 1 else hb2
        if state["attempt"] == 1:
            if req == 0x53 and value == 1 and index == 0:
                return hb2  # wrong capture ID in final header
            return base1(req, value, index, length)
        return base2(req, value, index, length)

    tr = FakeTransport(responder)
    cap = oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    assert cap.header["capture_id"] == 0x00020002
    assert cap.data_bytes == data2


def test_bit_error_recovered_second_attempt():
    hb, data, _ = make_capture()
    bad = bytearray(data)
    bad[100] ^= 0x01
    bad = bytes(bad)
    base = good_responder(hb, data)
    state = {"attempt": 0}

    def responder(req, value, index, length):
        if req == 0x53 and value == 0 and index == 0:
            state["attempt"] += 1
            return hb
        if state["attempt"] == 1 and req == 0x53 and value == 1 and 1 <= index <= 6:
            return bad[(index - 1) * 1024:index * 1024]
        return base(req, value, index, length)

    tr = FakeTransport(responder)
    cap = oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    assert cap.data_bytes == data
    assert state["attempt"] == 2


def test_permanent_bit_error_exit4_no_file(capsys, monkeypatch, tmp_path):
    hb, data, _ = make_capture()
    bad = bytearray(data)
    bad[50] ^= 0x80
    bad = bytes(bad)

    def responder(req, value, index, length):
        if req == 0x53:
            if value == 0 and index == 0:
                return hb
            if value == 1 and index == 0:
                return hb
            if value == 1 and 1 <= index <= 6:
                return bad[(index - 1) * 1024:index * 1024]
        raise AssertionError

    tr = FakeTransport(responder)
    with pytest.raises(oscilloagent.IntegrityError) as ei:
        oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    txt = str(ei.value)
    assert "3 attempts" in txt and txt.count("CRC mismatch") == 3
    assert ei.value.exit_code == 4

    monkeypatch.setattr(oscilloagent, "connect_device",
                        lambda **kw: (FakeTransport(responder), oscilloagent.parse_info(make_info())))
    out = tmp_path / "out"
    rc = oscilloagent.main(["capture", "--out", str(out), "--name", "bad", "--no-png"])
    assert rc == 4
    assert list(out.glob("*")) == []


def test_short_block_all_attempts():
    hb, data, _ = make_capture()
    base = good_responder(hb, data)

    def responder(req, value, index, length):
        if req == 0x53 and value == 1 and index == 2:
            return data[1024:1024 + 512]
        return base(req, value, index, length)

    tr = FakeTransport(responder)
    with pytest.raises(oscilloagent.IntegrityError) as ei:
        oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    assert "short data block 2" in str(ei.value)


def test_device_unplugged_in_middle():
    hb, data, _ = make_capture()
    base = good_responder(hb, data)

    def responder(req, value, index, length):
        if req == 0x53 and value == 1 and index == 3:
            raise oscilloagent.TransportError("USB device disconnected during control transfer")
        return base(req, value, index, length)

    tr = FakeTransport(responder)
    with pytest.raises(oscilloagent.TransportError) as ei:
        oscilloagent.read_capture(tr, timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    assert ei.value.exit_code == 4
    # Transport failure is not retried.
    assert sum(1 for c in tr.calls if c[2] == 3) == 1


# ---------------------------------------------------------------------------
# Device selection

def _patch_transport_probe(monkeypatch, behavior):
    candidates = [
        (1, 2, "STM32 Mass Storage", "/dev/bus/usb/001/002"),
        (1, 3, "STM32 Mass Storage", "/dev/bus/usb/001/003"),
    ]
    monkeypatch.setattr(oscilloagent.UsbfsTransport, "discover",
                        classmethod(lambda cls, **kw: candidates))
    monkeypatch.setattr(oscilloagent.UsbfsTransport, "open", lambda self: self)
    monkeypatch.setattr(oscilloagent.UsbfsTransport, "close", lambda self: None)

    def fake_control(self, request, value=0, index=0, length=0, timeout_ms=2000):
        return behavior(self.bus, self.dev, request)
    monkeypatch.setattr(oscilloagent.UsbfsTransport, "control_in", fake_control)


def test_foreign_device_stalls_info(monkeypatch):
    def behavior(bus, dev, req):
        raise oscilloagent.Stall()
    _patch_transport_probe(monkeypatch, behavior)
    with pytest.raises(oscilloagent.DeviceError) as ei:
        oscilloagent.connect_device()
    assert "not OscilloAgent or firmware before 0.2" in str(ei.value)
    assert ei.value.exit_code == 2


def test_two_oscilloagent_devices_need_device_option(monkeypatch):
    info = make_info()

    def behavior(bus, dev, req):
        return info
    _patch_transport_probe(monkeypatch, behavior)
    with pytest.raises(oscilloagent.UsageError) as ei:
        oscilloagent.connect_device()
    assert "--device BUS:DEV" in str(ei.value)
    assert "1:2" in str(ei.value) and "1:3" in str(ei.value)
    tr, parsed = oscilloagent.connect_device(device_spec="1:3")
    assert parsed["magic"] == "SCLP"
    assert tr.bus == 1 and tr.dev == 3


def test_two_devices_one_foreign_selects_good(monkeypatch):
    info = make_info()

    def behavior(bus, dev, req):
        if dev == 2:
            raise oscilloagent.Stall()
        return info
    _patch_transport_probe(monkeypatch, behavior)
    tr, parsed = oscilloagent.connect_device()
    assert tr.dev == 3
    assert parsed["firmware_version"] == "0.2"


def test_device_spec_not_found(monkeypatch):
    _patch_transport_probe(monkeypatch, lambda b, d, r: make_info())
    with pytest.raises(oscilloagent.DeviceError):
        oscilloagent.connect_device(device_spec="9:9")


# ---------------------------------------------------------------------------
# Timing and ADC interpretation

def test_timing_psc11_arr6_and_adc_18mhz():
    header = oscilloagent.parse_header(make_header(
        tim1_psc=11, tim1_arr=6, rcc_cfgr=rcc_cfgr(adcpre=1)))
    t = oscilloagent.timing_info(header)
    assert t["assumption"] == "8 MHz crystal"
    assert t["f_tim1_hz"] == pytest.approx(72e6)
    assert t["sample_period_ns"] == pytest.approx(1166.6666667, rel=1e-6)
    assert t["sample_rate_hz"] == pytest.approx(857142.857, rel=1e-6)
    assert t["adc_clock_hz"] == pytest.approx(18e6)
    assert t["conversion_time_ns"] == pytest.approx(777.7777778, rel=1e-6)
    assert t["adc_clock_above_14MHz"] is True
    # sample period 1166.7 ns is longer than conversion 777.8 ns -> False
    assert t["timer_faster_than_adc"] is False
    assert t["reason"] is None

    hb, data, _ = make_capture(trigger_index=100,
                               rcc_cfgr=rcc_cfgr(adcpre=1))
    cap = oscilloagent.read_capture(FakeTransport(good_responder(hb, data)),
                                timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    analyses, *_ = oscilloagent.analyze_capture(cap.header, cap.data_bytes)
    assert any("14 MHz" in w for w in analyses["warnings"])
    assert not any("real sample rate is lower" in w for w in analyses["warnings"])


def test_timing_timer_triggers_faster_than_conversion():
    # PSC 0 / ARR 0: 13.9 ns sample period, ADC 1.5 + 12.5 = 14 cycles at 12 MHz
    hb, data, _ = make_capture(rcc_cfgr=rcc_cfgr(adcpre=2), tim1_psc=0,
                               tim1_arr=0, trigger_index=100)
    cap = oscilloagent.read_capture(FakeTransport(good_responder(hb, data)),
                                timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    t = oscilloagent.timing_info(cap.header)
    assert t["timer_faster_than_adc"] is True
    analyses, *_ = oscilloagent.analyze_capture(cap.header, cap.data_bytes)
    assert any(
        "faster than the ADC conversion" in w
        and "real sample rate is lower than nominal" in w
        for w in analyses["warnings"])


def test_timing_ppre2_and_pllxtpre_and_channel_smp():
    # PPRE2=/2 -> PCLK2=36MHz, timer clock x2 = 72MHz; PLLXTPRE=/2 -> 4MHz*9=36MHz? use pllmul=7
    header = oscilloagent.parse_header(make_header(
        tim1_psc=0, tim1_arr=0, rcc_cfgr=rcc_cfgr(ppre2=4, adcpre=0)))
    t = oscilloagent.timing_info(header)
    assert t["f_tim1_hz"] == pytest.approx(72e6)
    assert t["adc_clock_hz"] == pytest.approx(36e6 / 2)  # PCLK2/hpre /2
    # channel 11 uses SMPR1 slot 1; code 3 = 28.5 cycles + 12.5 = 41
    rcc = rcc_cfgr(ppre2=0, adcpre=2)
    header2 = oscilloagent.parse_header(make_header(
        rcc_cfgr=rcc, adc1_sqr3=11, adc1_smpr1=(3 << 3)))
    t2 = oscilloagent.timing_info(header2)
    assert t2["adc_clock_hz"] == pytest.approx(12e6)
    assert t2["conversion_time_ns"] == pytest.approx(41.0 / 12e6 * 1e9)


def test_adc_sample_time_smpr2_below_10_smpr1_above_10():
    rcc = rcc_cfgr(ppre2=0, adcpre=2)  # ADC clock 12 MHz
    # Channel 5: SMPR2 slot 5 = code 3 (28.5 cycles); SMPR1 slot 5 = code 0 (1.5)
    header = oscilloagent.parse_header(make_header(
        rcc_cfgr=rcc, adc1_sqr3=5,
        adc1_smpr1=(0 << (5 * 3)),
        adc1_smpr2=(3 << (5 * 3))))
    t = oscilloagent.timing_info(header)
    assert t["conversion_time_ns"] == pytest.approx((28.5 + 12.5) / 12e6 * 1e9)

    # Channel 12: SMPR1 slot 2 = code 6 (71.5 cycles);
    # SMPR2 slot 2 = code 1 (7.5) must not be used.
    header2 = oscilloagent.parse_header(make_header(
        rcc_cfgr=rcc, adc1_sqr3=12,
        adc1_smpr1=(6 << ((12 - 10) * 3)),
        adc1_smpr2=(1 << (2 * 3))))
    t2 = oscilloagent.timing_info(header2)
    assert t2["conversion_time_ns"] == pytest.approx((71.5 + 12.5) / 12e6 * 1e9)


@pytest.mark.parametrize("cfgr", [
    rcc_cfgr(sw=0),
    rcc_cfgr(sw=1),
    rcc_cfgr(pllsrc=0),
])
def test_unknown_clock_source_gives_null_with_reason(cfgr):
    header = oscilloagent.parse_header(make_header(rcc_cfgr=cfgr))
    t = oscilloagent.timing_info(header)
    assert t["adc_mode"] == "timer"
    assert t["f_tim1_hz"] is None
    assert t["sample_period_ns"] is None
    assert t["sample_rate_hz"] is None
    assert t["adc_clock_hz"] is None
    assert t["conversion_time_ns"] is None
    assert t["adc_clock_above_14MHz"] is None
    assert t["timer_faster_than_adc"] is None
    assert t["reason"]


@pytest.mark.parametrize("time_base_index", [0, 9])
def test_adc_mode_timer_uses_tim1_period(time_base_index):
    rcc = rcc_cfgr(adcpre=2)  # ADC clock 12 MHz
    header = oscilloagent.parse_header(make_header(
        time_base_index=time_base_index, adc1_cr2=0, rcc_cfgr=rcc,
        tim1_psc=9, tim1_arr=9))
    t = oscilloagent.timing_info(header)
    assert t["adc_mode"] == "timer"
    assert t["f_tim1_hz"] == pytest.approx(72e6)
    assert t["sample_period_ns"] == pytest.approx(100 / 72e6 * 1e9)
    assert t["sample_rate_hz"] == pytest.approx(72e6 / 100)
    assert t["timer_faster_than_adc"] is False


def test_adc_mode_continuous_uses_conversion_time_not_tim1():
    rcc = rcc_cfgr(adcpre=2)  # ADC clock 12 MHz
    header = oscilloagent.parse_header(make_header(
        adc1_cr2=0x2, rcc_cfgr=rcc, tim1_psc=9, tim1_arr=9))
    t = oscilloagent.timing_info(header)
    assert t["adc_mode"] == "continuous"
    assert t["adc_clock_hz"] == pytest.approx(12e6)
    assert t["conversion_time_ns"] == pytest.approx(14 / 12e6 * 1e9)
    assert t["sample_period_ns"] == pytest.approx(1166.6666667, rel=1e-6)
    assert t["sample_rate_hz"] == pytest.approx(12e6 / 14, rel=1e-6)
    assert abs(t["sample_period_ns"] - 100 / 72e6 * 1e9) > 100
    assert t["timer_faster_than_adc"] is False
    assert t["adc_clock_above_14MHz"] is False


def test_possible_gaps_helper():
    phys = list(range(3072))
    assert oscilloagent.possible_gaps({"flags": 0}, phys) == []
    header = oscilloagent.parse_header(make_header())
    assert oscilloagent.possible_gaps(header, phys) == [1023, 2047]
    assert oscilloagent.possible_gaps(header, phys[:1024]) == []


def test_0_3_0_continuous_777_no_gaps_and_order(tmp_path):
    samples = [((i * 13 + 17) % 4000) for i in range(3072)]
    hb, data, raw = make_capture(
        first_index=777, samples=samples, flags=0, adc1_cr2=0x2,
        rcc_cfgr=rcc_cfgr(adcpre=2), time_base_index=0)
    header = oscilloagent.parse_header(hb)
    t = oscilloagent.timing_info(header)
    assert t["adc_mode"] == "continuous"
    assert t["adc_clock_hz"] == pytest.approx(12e6)
    assert t["sample_period_ns"] == pytest.approx(14 / 12e6 * 1e9, rel=1e-6)
    assert t["sample_rate_hz"] == pytest.approx(12e6 / 14, rel=1e-6)
    assert t["timer_faster_than_adc"] is False
    analyses, adc, phys, _ = oscilloagent.analyze_capture(header, data)
    assert adc == samples
    assert phys[0] == 777
    assert phys == [(777 + i) % 3072 for i in range(3072)]
    cont = analyses["continuity"]
    assert cont["verified"] is False
    assert cont["architecture"] == "circular_dma"
    assert cont["possible_gaps_after_index"] == []
    assert cont["lost_samples"] is None
    assert cont["clock_check"]["status"] == "not_measured"
    assert cont["clock_check"]["period_cycles"] == 84
    assert cont["clock_check"]["resolution_samples"] is None
    assert cont["clock_check"]["scope"] == (
        "whole scan since its start, including samples overwritten before the trigger")
    assert "not measured" in cont["text"]
    assert "consecutive" not in cont["text"]
    assert not any("Continuity" in w or "gap" in w.lower()
                   for w in analyses["warnings"])

    p = tmp_path / "v3.bin"
    p.write_bytes(raw)
    rc = oscilloagent.main(["convert", str(p), "--no-png"])
    assert rc == 0
    doc = json.loads((tmp_path / "v3.json").read_text())
    assert doc["timing"]["adc_mode"] == "continuous"
    assert doc["continuity"]["verified"] is False
    assert doc["continuity"]["architecture"] == "circular_dma"
    assert doc["continuity"]["possible_gaps_after_index"] == []
    assert doc["continuity"]["lost_samples"] is None
    assert doc["raw_header"]["clock_check"] == 0
    assert doc["raw_header"]["clock_excess"] == 0
    assert "reserved_119" in doc["raw_header"]
    assert "reserved_120" in doc["raw_header"]
    assert not any("Continuity" in w or "gap" in w.lower()
                   for w in doc["warnings"])
    lines = (tmp_path / "v3.csv").read_text().splitlines()
    assert "# sample_period_ns: 1166.666666667" in lines
    rows = [ln for ln in lines if ln and not ln.startswith("#")][1:]
    assert len(rows) == 3072
    assert [int(r.split(",")[1]) for r in rows] == [(777 + i) % 3072 for i in range(3072)]


def test_0_3_0_partial_2000_valid_flag_0x10_first_index_0():
    samples = [((i * 3 + 100) % 4000) for i in range(2000)]
    hb, data, _ = make_capture(
        valid=2000, first_index=0, trigger_index=50, samples=samples, flags=0x10)
    header = oscilloagent.parse_header(hb)
    analyses, adc, phys, _ = oscilloagent.analyze_capture(header, data)
    assert adc == samples
    assert len(adc) == 2000
    assert analyses["samples"]["valid_count"] == 2000
    assert analyses["samples"]["first_index"] == 0
    assert analyses["continuity"]["verified"] is False
    assert analyses["continuity"]["architecture"] == "circular_dma"
    assert analyses["continuity"]["possible_gaps_after_index"] == []
    assert analyses["continuity"]["lost_samples"] is None
    assert "fewer_valid_samples" in analyses["flags"]
    assert "continuity_unknown" not in analyses["flags"]
    assert any("Only 2000 of 3072 samples are valid" in w
               for w in analyses["warnings"])
    assert not any("Continuity" in w or "gap" in w.lower()
                   for w in analyses["warnings"])


def test_0_3_0_short_capture_first_index_1():
    samples = [((i * 5 + 7) % 4000) for i in range(100)]
    hb, data, _ = make_capture(
        valid=100, first_index=1, trigger_index=10, samples=samples,
        flags=1 << 4)
    header = oscilloagent.parse_header(hb)
    assert header["first_index"] == 1
    analyses, adc, phys, _ = oscilloagent.analyze_capture(header, data)
    assert adc == samples
    assert phys[0] == 1
    assert analyses["samples"]["first_index"] == 1
    assert analyses["continuity"]["architecture"] == "circular_dma"
    assert analyses["continuity"]["verified"] is False


def test_clock_check_fine_coarse_texts_and_warnings():
    # Fine (code 1), P = 84 CPU cycles in the default timer mode.
    def cc_header(**kw):
        return oscilloagent.parse_header(make_header(flags=0, **kw))

    h = cc_header(clock_check=1, clock_excess=0)
    cc = oscilloagent.clock_check_info(h)
    assert cc["status"] == "consistent"
    assert cc["missing_samples"] == 0
    assert cc["resolution_samples"] == 0
    assert cc["excess_cycles"] == 0
    assert cc["period_cycles"] == 84
    hb, data, _ = make_capture(flags=0, clock_check=1, clock_excess=0)
    analyses, *_ = oscilloagent.analyze_capture(oscilloagent.parse_header(hb), data)
    text = analyses["continuity"]["text"]
    assert "sample count agrees with the CPU clock" in text
    assert "not yet confirmed on hardware" in text
    assert not any("unreliable" in w for w in analyses["warnings"])

    h = cc_header(clock_check=1, clock_excess=3 * 84 + 10)
    cc = oscilloagent.clock_check_info(h)
    assert cc["status"] == "loss_detected"
    assert cc["missing_samples"] == 3
    hb, data, _ = make_capture(flags=0, clock_check=1, clock_excess=3 * 84 + 10)
    analyses, *_ = oscilloagent.analyze_capture(oscilloagent.parse_header(hb), data)
    warn = [w for w in analyses["warnings"] if "unreliable" in w]
    assert len(warn) == 1 and "3 missing samples" in warn[0]

    h = cc_header(clock_check=1, clock_excess=-1 * 84)
    cc = oscilloagent.clock_check_info(h)
    assert cc["status"] == "inconsistent"
    assert cc["missing_samples"] is None
    hb, data, _ = make_capture(flags=0, clock_check=1, clock_excess=-84)
    analyses, *_ = oscilloagent.analyze_capture(oscilloagent.parse_header(hb), data)
    warn = [w for w in analyses["warnings"] if "unreliable" in w]
    assert len(warn) == 1 and "-84" in warn[0]

    h = cc_header(clock_check=1, clock_excess=84)  # 0.4*P tolerance boundary? m=1
    assert oscilloagent.clock_check_info(h)["status"] == "loss_detected"
    h = cc_header(clock_check=1, clock_excess=40)
    assert oscilloagent.clock_check_info(h)["status"] == "inconsistent"
    h = cc_header(clock_check=1, clock_excess=-10)
    assert oscilloagent.clock_check_info(h)["status"] == "consistent"

    # Coarse (code 2): default P=84 is not >2880, but the algorithm follows
    # the mode in the header.
    h = cc_header(clock_check=2, clock_excess=-2 * 84)
    cc = oscilloagent.clock_check_info(h)
    assert cc["status"] == "consistent" and cc["missing_samples"] is None
    assert cc["resolution_samples"] == 2
    assert oscilloagent.clock_check_info(
        cc_header(clock_check=2, clock_excess=84))["status"] == "consistent"
    cc = oscilloagent.clock_check_info(cc_header(clock_check=2, clock_excess=2 * 84 + 1))
    assert cc["status"] == "loss_detected" and cc["missing_samples"] == 2
    assert oscilloagent.clock_check_info(
        cc_header(clock_check=2, clock_excess=-2 * 84 - 1))["status"] == "inconsistent"

    # Unknown clock tree -> not_measured even with a mode and excess.
    h = oscilloagent.parse_header(make_header(
        flags=0, clock_check=1, clock_excess=0, rcc_cfgr=rcc_cfgr(sw=0)))
    cc = oscilloagent.clock_check_info(h)
    assert cc["status"] == "not_measured" and cc["period_cycles"] is None


def test_sample_period_cycles_timer_and_continuous():
    h = oscilloagent.parse_header(make_header(tim1_psc=11, tim1_arr=6))
    assert oscilloagent.sample_period_cycles(h) == 84
    h = oscilloagent.parse_header(make_header(
        tim1_psc=11, tim1_arr=6, rcc_cfgr=rcc_cfgr(ppre2=4), adc1_cr2=0))
    assert oscilloagent.sample_period_cycles(h) == 84 * 1  # APB2/2 doubles TIM1: ticks*1
    h = oscilloagent.parse_header(make_header(
        adc1_cr2=0x2, rcc_cfgr=rcc_cfgr(adcpre=2)))
    assert oscilloagent.sample_period_cycles(h) == 14 * 6


def test_warnings_continuous_requests_and_14mhz_from_registers():
    # CONT=1, 18 MHz ADC clock from RCC: 14 MHz warning still comes from registers.
    hb, data, _ = make_capture(flags=1 << 3, adc1_cr2=0x2,
                               rcc_cfgr=rcc_cfgr(adcpre=1))
    analyses, *_ = oscilloagent.analyze_capture(oscilloagent.parse_header(hb), data)
    assert "usb_requests_during_sampling" in analyses["flags"]
    assert not any("may have added a gap" in w for w in analyses["warnings"])
    assert any("14 MHz" in w for w in analyses["warnings"])
    # Same 0.3.0 mode with 12 MHz (prescaler /6): no 14 MHz warning.
    hb2, data2, _ = make_capture(flags=1 << 3, adc1_cr2=0x2,
                                 rcc_cfgr=rcc_cfgr(adcpre=2))
    analyses2, *_ = oscilloagent.analyze_capture(oscilloagent.parse_header(hb2), data2)
    assert not any("14 MHz" in w for w in analyses2["warnings"])
    # 0.2.0 flag bit 1 set: requests warning is kept.
    hb3, data3, _ = make_capture(flags=(1 << 3) | (1 << 1))
    analyses3, *_ = oscilloagent.analyze_capture(oscilloagent.parse_header(hb3), data3)
    assert any("may have added a gap" in w for w in analyses3["warnings"])


# ---------------------------------------------------------------------------
# Trigger, flags, samples, volts

def _trigger_case(samples_at_99_100, **hdr):
    samples = [2000] * 3072
    samples[99], samples[100] = samples_at_99_100
    return _trigger_from_samples(samples, 100, **hdr)


def _trigger_from_samples(samples, trigger_index, **hdr):
    hb, data, _ = make_capture(samples=samples, trigger_index=trigger_index, **hdr)
    header = oscilloagent.parse_header(hb)
    analyses, adc, phys, volts = oscilloagent.analyze_capture(header, data)
    return analyses["trigger"], analyses, adc, phys, volts


def test_trigger_rising_confirmed_and_unconfirmed():
    trig, *_ = _trigger_case((3500, 500), trigger_kind=1, trigger_slope=0,
                             trigger_threshold1=3000, trigger_threshold2=1000)
    assert trig["kind"] == "edge" and trig["slope"] == "rising"
    assert trig["edge_confirmed_in_data"] is True
    assert trig["index_reliable"] is True
    # Trigger is the second sample after the crossing: previous sample is already < th2.
    trig2, *_ = _trigger_case((500, 500), trigger_kind=1, trigger_slope=0,
                              trigger_threshold1=3000, trigger_threshold2=1000)
    assert trig2["edge_confirmed_in_data"] is False
    assert trig2["index_reliable"] is False


def test_trigger_falling_confirmed_and_unconfirmed():
    trig, *_ = _trigger_case((500, 3500), trigger_kind=1, trigger_slope=1,
                             trigger_threshold1=3000, trigger_threshold2=1000)
    assert trig["slope"] == "falling"
    assert trig["edge_confirmed_in_data"] is True
    # Trigger is the second sample after the crossing: previous sample is already >= th1.
    trig2, *_ = _trigger_case((3500, 3500), trigger_kind=1, trigger_slope=1,
                              trigger_threshold1=3000, trigger_threshold2=1000)
    assert trig2["edge_confirmed_in_data"] is False


def test_trigger_slow_edge_with_samples_in_hysteresis_band():
    th = dict(trigger_kind=1, trigger_threshold1=3000, trigger_threshold2=1000)
    # Rising: several samples inside the band between the arming sample and trigger.
    samples = [2000] * 3072
    samples[95] = 3500
    samples[96:100] = [1200, 2000, 1500, 2900]
    samples[100] = 500
    trig, *_ = _trigger_from_samples(samples, 100, trigger_slope=0, **th)
    assert trig["edge_confirmed_in_data"] is True

    # Falling: same idea, band skipped backwards.
    samples = [2000] * 3072
    samples[95] = 500
    samples[96:100] = [2900, 1500, 2000, 1100]
    samples[100] = 3500
    trig, *_ = _trigger_from_samples(samples, 100, trigger_slope=1, **th)
    assert trig["edge_confirmed_in_data"] is True


def test_trigger_no_arming_sample_gives_null_and_warning():
    th = dict(trigger_kind=1, trigger_threshold1=3000, trigger_threshold2=1000)
    # Rising: everything before the trigger is in the hysteresis band.
    samples = [2000] * 3072
    samples[100] = 500
    trig, analyses, *_ = _trigger_from_samples(samples, 100, trigger_slope=0, **th)
    assert trig["edge_confirmed_in_data"] is None
    assert trig["index_reliable"] is False
    assert any("arming sample is not in the buffer" in w for w in analyses["warnings"])

    # Falling: everything before the trigger is in the hysteresis band.
    samples = [2000] * 3072
    samples[100] = 3500
    trig, analyses, *_ = _trigger_from_samples(samples, 100, trigger_slope=1, **th)
    assert trig["edge_confirmed_in_data"] is None
    assert trig["index_reliable"] is False
    assert any("arming sample is not in the buffer" in w for w in analyses["warnings"])


def test_trigger_forced_null_and_overrun_not_reliable():
    trig, *_ = _trigger_case((3500, 500), trigger_kind=2)
    assert trig["kind"] == "forced_auto"
    assert trig["edge_confirmed_in_data"] is None
    assert trig["index_reliable"] is False
    trig2, analyses, *_ = _trigger_case((3500, 500), trigger_kind=1,
                                        trigger_slope=0, flags=1 << 2)
    assert trig2["edge_confirmed_in_data"] is True
    assert trig2["index_reliable"] is False
    assert "trigger_overwritten" in analyses["flags"]
    assert any("Trigger index is not reliable" in w for w in analyses["warnings"])


def test_volts_formula_three_points_and_inverted_sign():
    header = oscilloagent.parse_header(make_header(
        km=2956, v0=128, offset_calibration=100, range_calibration=100,
        microvolts_per_pixel=400))

    def expected(adc):
        y = 2956 * (2048 - adc) / 4096 + 120 + (100 - 100)
        y += (y - 128) * (100 - 100) / 200
        return (y - 128) * 400 / 1e6
    for adc in (0, 2048, 4095):
        assert oscilloagent.volts_estimate(adc, header) == pytest.approx(expected(adc))
    assert oscilloagent.volts_estimate(3000, header) < oscilloagent.volts_estimate(1000, header)
    # calibration terms applied
    header2 = oscilloagent.parse_header(make_header(
        km=2956, v0=128, offset_calibration=110, range_calibration=120,
        microvolts_per_pixel=400))
    y = 2956 * (2048 - 1000) / 4096 + 120 + 10
    y += (y - 128) * 20 / 200
    assert oscilloagent.volts_estimate(1000, header2) == pytest.approx((y - 128) * 400 / 1e6)


def test_unknown_flag_bit_and_sample_over_4095():
    hb, data, _ = make_capture(flags=1 << 7)
    cap = oscilloagent.read_capture(FakeTransport(good_responder(hb, data)),
                                timeout=1.0, sleep=lambda s: None, clock=lambda: 0.0)
    analyses, *_ = oscilloagent.analyze_capture(cap.header, cap.data_bytes)
    assert analyses["flags"] == []
    assert analyses["unknown_flags"] == [7]
    assert any("Unknown capture flag bits" in w for w in analyses["warnings"])

    bad_samples = [2000] * 3072
    bad_samples[10] = 4096
    hb2, data2, _ = make_capture(samples=bad_samples)
    with pytest.raises(oscilloagent.IntegrityError) as ei:
        oscilloagent.decode_samples(oscilloagent.parse_header(hb2), data2)
    assert "not a 12-bit sample" in str(ei.value)


# ---------------------------------------------------------------------------
# Files: capture/convert, CSV, PNG, overwrite, matplotlib missing

def test_convert_good_truncated_corrupted(tmp_path, capsys):
    hb, data, raw = make_capture(samples=None, trigger_index=100)
    good = tmp_path / "good.bin"
    good.write_bytes(raw)
    rc = oscilloagent.main(["convert", str(good), "--no-png", "--note", "hello"])
    assert rc == 0
    assert (tmp_path / "good.json").exists()
    assert (tmp_path / "good.csv").exists()
    assert not (tmp_path / "good.png").exists()
    doc = json.loads((tmp_path / "good.json").read_text())
    assert doc["format"] == "oscilloagent-capture-1"
    assert doc["note"] == "hello"
    assert doc["firmware"] is None
    assert doc["host_time"]
    assert ("+" in doc["host_time"] or "-" in doc["host_time"][10:] or "Z" in doc["host_time"])
    assert doc["files"]["sha256"] == __import__("hashlib").sha256(raw).hexdigest()
    assert doc["files"]["bin"] == "good.bin"
    rh = doc["raw_header"]
    assert rh["magic"] == "SCAP"
    assert rh["capture_id"] == 0x10001
    assert rh["registers_hex"]["rcc_cfgr"].startswith("0x")
    assert doc["samples"]["valid_count"] == 3072
    assert doc["samples"]["buffer_size"] == 3072
    assert doc["samples"]["first_index"] == 0
    assert "first_index" in doc["samples"]["order"]
    assert doc["timing"]["sample_period_ns"] == pytest.approx(1166.6666667, rel=1e-6)
    assert doc["timing"]["sample_rate_hz"] == pytest.approx(857142.857, rel=1e-6)
    assert doc["trigger"]["kind"] == "edge"
    assert doc["calibration"]["trusted"] is False
    assert doc["continuity"]["verified"] is False
    assert doc["ranges"]["time_base_label"] == "1us/Div"
    assert doc["ranges"]["voltage_range_label"] == "10mV/Div"

    csv_text = (tmp_path / "good.csv").read_text()
    lines = csv_text.splitlines()
    assert lines[0].startswith("# file:")
    assert "# time is nominal" in lines
    assert "# volts are an uncalibrated estimate" in lines
    assert "index,physical_index,segment,time_us,adc,volts_est" in lines
    row_trigger = next(ln for ln in lines if ln.startswith("100,"))
    assert row_trigger.split(",")[3] == "0.000000000"
    row_next = next(ln for ln in lines if ln.startswith("101,"))
    assert row_next.split(",")[3] == "1.166666667"

    # Convert again must refuse to overwrite.
    rc2 = oscilloagent.main(["convert", str(good), "--no-png"])
    assert rc2 == 1
    assert (tmp_path / "good.json").read_text() == json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    capsys.readouterr()

    # Truncated file: exit 4, no outputs.
    trunc = tmp_path / "trunc.bin"
    trunc.write_bytes(raw[:-100])
    rc3 = oscilloagent.main(["convert", str(trunc), "--no-png"])
    assert rc3 == 4
    assert not (tmp_path / "trunc.json").exists()
    assert not (tmp_path / "trunc.csv").exists()

    # Corrupted data byte (CRC mismatch): exit 4, no outputs.
    corrupt_bytes = bytearray(raw)
    corrupt_bytes[128 + 10] ^= 0x01
    corrupt = tmp_path / "corrupt.bin"
    corrupt.write_bytes(bytes(corrupt_bytes))
    rc4 = oscilloagent.main(["convert", str(corrupt), "--no-png"])
    assert rc4 == 4
    assert not (tmp_path / "corrupt.json").exists()
    assert "error: " in capsys.readouterr().err


def test_unknown_rate_csv_has_empty_time(tmp_path):
    hb, data, raw = make_capture(rcc_cfgr=rcc_cfgr(sw=0))
    p = tmp_path / "slow.bin"
    p.write_bytes(raw)
    rc = oscilloagent.main(["convert", str(p), "--no-png"])
    assert rc == 0
    doc = json.loads((tmp_path / "slow.json").read_text())
    assert doc["timing"]["sample_period_ns"] is None
    assert doc["timing"]["reason"]
    lines = (tmp_path / "slow.csv").read_text().splitlines()
    assert "# sample_period_ns: unknown" in lines
    row0 = next(ln for ln in lines if ln.startswith("0,"))
    fields = row0.split(",")
    assert fields[3] == ""
    assert fields[4].isdigit()


def test_capture_success_writes_bin_json_csv_and_png(tmp_path, monkeypatch, capsys):
    hb, data, raw = make_capture(capture_id=0x00010005)
    tr = FakeTransport(good_responder(hb, data))
    info = oscilloagent.parse_info(make_info("0.2"))
    monkeypatch.setattr(oscilloagent, "connect_device", lambda **kw: (tr, info))
    out = tmp_path / "caps"
    rc = oscilloagent.main(["capture", "--out", str(out), "--name", "mycap",
                        "--note", "test note"])
    assert rc == 0
    assert (out / "mycap.bin").read_bytes() == raw
    assert len((out / "mycap.bin").read_bytes()) == 128 + 6144
    doc = json.loads((out / "mycap.json").read_text())
    assert doc["firmware"]["firmware_version"] == "0.2"
    assert doc["files"]["sha256"]
    assert (out / "mycap.csv").exists()
    png = (out / "mycap.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 1000


def _render_png_figure(tmp_path, monkeypatch, **header_overrides):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    real_close = plt.close
    plt.close("all")
    samples = [1000 + (i * 7) % 2000 for i in range(3072)]
    hb, data, _raw = make_capture(samples=samples, **header_overrides)
    header = oscilloagent.parse_header(hb)
    analyses, adc, phys, volts = oscilloagent.analyze_capture(header, data)
    figs = []
    monkeypatch.setattr(oscilloagent, "_import_pyplot", lambda: plt)
    monkeypatch.setattr(plt, "close", lambda fig=None: figs.append(fig))
    try:
        oscilloagent.save_png(str(tmp_path / "out.png"), header, analyses,
                          adc, phys, volts, header["trigger_index"])
    finally:
        monkeypatch.setattr(plt, "close", real_close)
    assert len(figs) == 1
    fig = figs[0]
    fig.canvas.draw()
    return fig, header, adc


@pytest.mark.parametrize("overrides", [
    dict(km=2956, offset_calibration=100, range_calibration=100,
         microvolts_per_pixel=400),
    dict(km=2956, offset_calibration=110, range_calibration=120,
         microvolts_per_pixel=400),
])
def test_png_right_axis_is_same_trace_in_adc_counts(tmp_path, monkeypatch, overrides):
    fig, header, adc = _render_png_figure(tmp_path, monkeypatch, **overrides)
    left = [ax for ax in fig.axes if "volts_est" in ax.get_ylabel()]
    right = [ax for ax in fig.axes if "ADC counts" in ax.get_ylabel()]
    assert len(left) == 2 and len(right) == 2
    trigger = header["trigger_index"]
    ranges = [(0, len(adc) - 1), (max(0, trigger - 150), min(len(adc) - 1, trigger + 150))]
    for ax, ax2, (lo, hi) in zip(left, right, ranges):
        traces = [ln for ln in ax.lines if len(ln.get_xdata()) > 1
                  and len(set(ln.get_xdata())) > 1]
        assert len(traces) == 1
        assert len(ax2.lines) == 0
        trace = traces[0]
        assert trace.get_drawstyle() == "steps-post"
        xs = trace.get_xdata()
        ys = trace.get_ydata()
        for i in range(lo, hi + 1, 7):
            px = ax.transData.transform((xs[i - lo], ys[i - lo]))
            right_value = ax2.transData.inverted().transform((px[0], px[1]))[1]
            assert right_value == pytest.approx(adc[i], abs=0.5)
        labels = [t.get_text() for t in ax.get_legend().get_texts()]
        assert "trigger" in labels
    full_labels = [t.get_text() for t in left[0].get_legend().get_texts()]
    assert "possible gap" in full_labels
    assert left[1].lines[0].get_marker() not in (None, "None", "")
    assert left[0].lines[0].get_marker() in (None, "None", "")


def test_png_constant_scale_omits_right_axis(tmp_path, monkeypatch):
    fig, _header, _adc = _render_png_figure(tmp_path, monkeypatch, km=0)
    assert len(fig.axes) == 2
    assert all("ADC counts" not in ax.get_ylabel() for ax in fig.axes)


def test_existing_file_not_overwritten(tmp_path, monkeypatch):
    hb, data, raw = make_capture()
    monkeypatch.setattr(oscilloagent, "connect_device",
                        lambda **kw: (FakeTransport(good_responder(hb, data)),
                                      oscilloagent.parse_info(make_info())))
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.json").write_text("original")
    rc = oscilloagent.main(["capture", "--out", str(out), "--name", "keep", "--no-png"])
    assert rc == 1
    assert (out / "keep.json").read_text() == "original"
    assert not (out / "keep.bin").exists()
    assert not (out / "keep.csv").exists()


def test_matplotlib_missing_keeps_rest_exit0(tmp_path, monkeypatch, capsys):
    hb, data, raw = make_capture()
    p = tmp_path / "mpl.bin"
    p.write_bytes(raw)

    def fail():
        raise ImportError("No module named 'matplotlib'")
    monkeypatch.setattr(oscilloagent, "_import_pyplot", fail)
    rc = oscilloagent.main(["convert", str(p)])
    assert rc == 0
    assert (tmp_path / "mpl.json").exists()
    assert (tmp_path / "mpl.csv").exists()
    assert not (tmp_path / "mpl.png").exists()
    err = capsys.readouterr().err
    assert "matplotlib" in err


def test_output_file_permissions_follow_umask(tmp_path):
    hb, data, raw = make_capture()
    p = tmp_path / "perm.bin"
    p.write_bytes(raw)
    old_umask = os.umask(0o022)
    try:
        rc = oscilloagent.main(["convert", str(p), "--no-png"])
    finally:
        os.umask(old_umask)
    assert rc == 0
    expected = 0o666 & ~0o022
    assert (tmp_path / "perm.json").stat().st_mode & 0o777 == expected
    assert (tmp_path / "perm.csv").stat().st_mode & 0o777 == expected


def test_status_advice_norm_sing_trigger_search_before_hold():
    def responder(req, value, index, length):
        assert req == 0x52
        return make_status(capture_state=1, scan_mode=2, sync_mode=1, run_hold=1)

    advice = oscilloagent._status_advice(FakeTransport(responder))
    assert "NORM" in advice and "trigger" in advice.lower()
    assert "press RUN" not in advice


# ---------------------------------------------------------------------------
# USB lock shared by CLI and MCP

def test_cli_lock_blocked_by_held_lock(tmp_path, monkeypatch, capsys):
    lock_path = tmp_path / ".oscilloagent-test.lock"
    monkeypatch.setattr(oscilloagent, "USB_LOCK_TIMEOUT", 0.1)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def must_not_connect(**kw):
            raise AssertionError("connect_device must not be called while locked")

        monkeypatch.setattr(oscilloagent, "connect_device", must_not_connect)
        rc = oscilloagent.main(["info"])
        err = capsys.readouterr().err
        assert rc == 5
        assert "busy" in err.lower() and "lock" in err.lower()
        assert str(lock_path) in err
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_cli_help_documents_lock_and_exit_code():
    text = oscilloagent.build_parser().format_help()
    assert "lock" in text.lower()
    assert "10 s" in text
    assert "exit code 5" in text
    capture_help = ""
    parser = oscilloagent.build_parser()
    for action in parser._actions:
        if action.dest == "command":
            capture_help = action.choices["capture"].format_help()
    assert "exit code 5" in capture_help


def test_usb_lock_released_after_exception(tmp_path, monkeypatch):
    lock_path = tmp_path / "lock"
    monkeypatch.setattr(oscilloagent, "default_lock_path", lambda: lock_path)
    with pytest.raises(RuntimeError):
        with oscilloagent.usb_lock(path=lock_path, timeout=0.1):
            raise RuntimeError("boom")
    with oscilloagent.usb_lock(path=lock_path, timeout=0.1):
        pass
    # Also after an exception inside a CLI USB command.
    def boom_connect(**kw):
        raise RuntimeError("device failure")
    old = oscilloagent.connect_device
    oscilloagent.connect_device = boom_connect
    try:
        assert oscilloagent.main(["info"]) == 1
    finally:
        oscilloagent.connect_device = old
    with oscilloagent.usb_lock(path=lock_path, timeout=0.1):
        pass


def test_usb_lock_two_processes(tmp_path):
    lock_path = tmp_path / "lock"
    holder = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import oscilloagent\n"
        "with oscilloagent.usb_lock(path=sys.argv[2], timeout=1):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    host_dir = str(Path(__file__).resolve().parents[1])
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", holder, host_dir, str(lock_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)
    try:
        assert proc.stdout.readline().strip() == "locked", proc.stderr.read()
        with pytest.raises(oscilloagent.Busy) as ei:
            with oscilloagent.usb_lock(path=lock_path, timeout=0.1):
                pass
        assert ei.value.exit_code == 5
        proc.stdin.close()
        proc.wait(timeout=5)
        with oscilloagent.usb_lock(path=lock_path, timeout=0.1):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# ---------------------------------------------------------------------------
# DIAG (firmware 0.3.1 recovery diagnostics)

def test_parse_diag_every_field_offset():
    raw = make_diag()
    parsed = oscilloagent.parse_diag(raw)
    expected = dict(DIAG_DEFAULTS)
    expected["magic"] = "SCFD"
    expected["protocol_version"] = 1
    expected["size"] = 128
    expected["crc32"] = struct.unpack_from("<I", raw, 124)[0]
    expected["fault_kind_name"] = "stall"
    expected["outcome_name"] = "closed_level_3"
    expected["place_name"] = "DMA interrupt"
    expected["finding"] = "undetermined"
    for key, value in expected.items():
        assert parsed[key] == value, key
    assert len(parsed) == len(expected)


def test_parse_diag_rejects_bad_length_magic_size_version_crc():
    raw = make_diag()
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_diag(raw[:-1])
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_diag(make_diag(magic=b"XXXX"))
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_diag(make_diag(size=64))
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_diag(make_diag(protocol_version=2))
    bad = bytearray(raw)
    bad[10] ^= 0xFF
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_diag(bytes(bad))


def test_parse_diag_outcome_and_place_names():
    assert oscilloagent.parse_diag(make_diag(outcome=0, open_level=3))["outcome_name"] == "open"
    for code, name in ((1, "closed_level_1"), (2, "closed_level_2"),
                       (3, "closed_level_3")):
        assert oscilloagent.parse_diag(make_diag(outcome=code))["outcome_name"] == name
    for code, name in ((1, "ADC_Start wait"), (2, "Scan_Check"),
                       (3, "stop (Scan_Tick)"), (4, "DMA interrupt")):
        assert oscilloagent.parse_diag(make_diag(place=code))["place_name"] == name


def test_parse_diag_findings():
    dma = oscilloagent.parse_diag(make_diag(
        adc1_sr_first=0x0022, adc1_sr_second=0x0023,
        dma_cndtr_first=3072, dma_cndtr_second=3072))
    assert dma["finding"] == "dma_not_fetching"
    adc = oscilloagent.parse_diag(make_diag(
        adc1_sr_first=0x0001, adc1_sr_second=0x0020,
        dma_cndtr_first=100, dma_cndtr_second=100,
        scan_period_cycles=1000, read_gap_cycles=2000))
    assert adc["finding"] == "adc_not_converting"
    # a stall has already waited for more than two periods: any gap will do
    slow = oscilloagent.parse_diag(make_diag(
        adc1_sr_first=0, adc1_sr_second=0, dma_cndtr_first=10, dma_cndtr_second=10,
        scan_period_cycles=72000, read_gap_cycles=300, fault_kind=2))
    assert slow["finding"] == "adc_not_converting"
    cases = [
        # CNDTR changed: neither unit can be blamed.
        dict(adc1_sr_first=0x0002, adc1_sr_second=0x0002,
             dma_cndtr_first=10, dma_cndtr_second=9),
        # EOC clear but the read gap is shorter than two scan periods.
        dict(adc1_sr_first=0, adc1_sr_second=0,
             dma_cndtr_first=10, dma_cndtr_second=10,
             scan_period_cycles=1000, read_gap_cycles=1999, fault_kind=1),
        # EOC set in only one read.
        dict(adc1_sr_first=0x0002, adc1_sr_second=0x0000,
             dma_cndtr_first=10, dma_cndtr_second=10),
    ]
    for overrides in cases:
        assert oscilloagent.parse_diag(make_diag(**overrides))["finding"] == "undetermined"


def test_parse_diag_calibration_failure():
    d = oscilloagent.parse_diag(make_diag(
        fault_kind=3, place=5, adc1_sr_first=2, adc1_sr_second=2,
        dma_cndtr_first=0, dma_cndtr_second=0))
    assert d["fault_kind_name"] == "adc_calibration_failed"
    assert d["place_name"] == "ADC1 calibration"
    assert d["finding"] == "adc_calibration_failed"
    # the counter is live: it counts also without a record
    raw = bytearray(make_diag(record_valid=0, outcome=0, open_level=0, fault_kind=0, place=0))
    struct.pack_into("<H", raw, 122, 7)
    struct.pack_into("<I", raw, 124, oscilloagent.crc32(bytes(raw[:124])))
    d = oscilloagent.parse_diag(bytes(raw))
    assert d["record_valid"] == 0 and d["adc_calibration_timeouts"] == 7


def test_parse_diag_record_not_valid_and_open_episode():
    raw = make_diag(record_valid=0, outcome=0, open_level=0, fault_kind=0, place=0)
    assert raw[26:124] == bytes(98)
    d = oscilloagent.parse_diag(raw)
    assert d["record_valid"] == 0 and d["finding"] == "undetermined"
    assert d["outcome"] == 0 and d["outcome_name"] == "open"
    assert d["fault_kind"] == 0 and d["fault_kind_name"] == "none"
    assert d["capture_id"] == 0 and d["read_gap_cycles"] == 0
    open_ep = oscilloagent.parse_diag(make_diag(
        record_valid=1, outcome=0, open_level=3, fault_kind=2, place=1,
        adc1_sr_first=0, adc1_sr_second=0,
        dma_cndtr_first=7, dma_cndtr_second=7))
    assert open_ep["outcome_name"] == "open" and open_ep["open_level"] == 3
    assert open_ep["place_name"] == "ADC_Start wait"
    assert open_ep["finding"] == "adc_not_converting"


def test_read_diag_refusal_and_valid_read():
    raw0 = make_diag(episodes=1)
    raw1 = make_diag(episodes=2, outcome=0)

    def responder(req, value, index, length):
        if req == 0x54 and value == 0 and index == 0 and length == 128:
            return raw0
        if req == 0x54 and value == 0 and index == 1 and length == 128:
            return raw1
        raise AssertionError((req, value, index, length))

    tr = FakeTransport(responder)
    assert oscilloagent.read_diag(tr, 0)["episodes"] == 1
    assert oscilloagent.read_diag(tr, 1)["outcome_name"] == "open"
    assert tr.calls == [(0x54, 0, 0, 128), (0x54, 0, 1, 128)]

    refused = FakeTransport(lambda req, value, index, length: (_ for _ in ()).throw(oscilloagent.Stall()))
    assert oscilloagent.read_diag(refused, 0) is None
    assert oscilloagent.read_diag(refused, 1) is None
    assert refused.calls == [(0x54, 0, 0, 128), (0x54, 0, 1, 128)]
    with pytest.raises(oscilloagent.UsageError):
        oscilloagent.read_diag(tr, 2)


def _diag_responder(raw0, raw1):
    def responder(req, value, index, length):
        if req == 0x54:
            return raw0 if index == 0 else raw1
        raise AssertionError((req, value, index, length))
    return responder


def test_cli_diag_json_and_human(tmp_path, monkeypatch, capsys):
    raw0 = make_diag(episodes=1, outcome=3)
    raw1 = make_diag(episodes=2, outcome=0)
    info = oscilloagent.parse_info(make_info("0.3.1"))
    monkeypatch.setattr(oscilloagent, "connect_device",
                        lambda **kw: (FakeTransport(_diag_responder(raw0, raw1)), info))
    assert oscilloagent.main(["diag", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["firmware_version"] == "0.3.1"
    assert doc["supported"] is True
    assert doc["first"] == oscilloagent.parse_diag(raw0)
    assert doc["latest"] == oscilloagent.parse_diag(raw1)
    assert oscilloagent.main(["diag"]) == 0
    out = capsys.readouterr().out
    assert "first episode since power-on:" in out
    assert "latest episode:" in out
    assert "finding: undetermined" in out
    assert "outcome_name: open" in out


def test_cli_diag_unsupported_firmware(monkeypatch, capsys):
    info = oscilloagent.parse_info(make_info("0.3.0"))

    def stall(req, value, index, length):
        raise oscilloagent.Stall()

    monkeypatch.setattr(oscilloagent, "connect_device",
                        lambda **kw: (FakeTransport(stall), info))
    assert oscilloagent.main(["diag"]) == 0
    assert "not supported by firmware 0.3.0" in capsys.readouterr().out
    assert oscilloagent.main(["diag", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc == {"firmware_version": "0.3.0", "supported": False,
                   "first": None, "latest": None}


def test_cli_diag_uses_usb_lock(monkeypatch, capsys):
    info = oscilloagent.parse_info(make_info("0.3.1"))
    called = []

    def connect(**kw):
        called.append(True)
        raise AssertionError("connect_device must not run while the lock is held")

    monkeypatch.setattr(oscilloagent, "connect_device", connect)
    monkeypatch.setattr(oscilloagent, "USB_LOCK_TIMEOUT", 0.0)
    with oscilloagent.usb_lock(timeout=0.1):
        rc = oscilloagent.main(["diag"])
    assert rc == 5
    assert called == []
    assert "busy" in capsys.readouterr().err
