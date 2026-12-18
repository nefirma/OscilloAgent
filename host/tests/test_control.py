import json
import struct
import sys
from pathlib import Path

import pytest

HOST_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOST_DIR))
sys.path.insert(0, str(TESTS_DIR))
import oscilloagent  # noqa: E402
from fake_scope040 import (  # noqa: E402
    FakeScope040, make_ack, make_capture, make_caps, make_status)


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += dt


def run_apply(fake, changes, **kw):
    clock = kw.pop("clock", None) or FakeClock()
    return oscilloagent.apply_settings(
        fake, changes, sleep=clock.sleep, clock=clock, **kw)


# ---------------------------------------------------------------------------
# Parsing strictness

def test_parse_settings_all_fields_and_crc():
    fake = FakeScope040()
    fake.revision = 7
    fake.source = 2
    fake.state = 2
    fake.sequence = 3
    fake.named_mask = 1 << 4
    fake.changed_mask = 1 << 5
    fake.first_capture_id = 0x1234
    fake.scan_error = 2
    fake.recovery_level = 1
    fake.settling_ms = 200
    fake.last_applied_ms = 999
    parsed = fake.settings_raw()
    assert parsed["magic"] == "SCSE"
    assert parsed["revision"] == 7 and parsed["source_name"] == "remote"
    assert parsed["state_name"] == "applied"
    assert parsed["sequence"] == 3 and parsed["named_mask"] == 1 << 4
    assert parsed["changed_mask"] == 1 << 5
    assert parsed["first_capture_id"] == 0x1234
    assert parsed["scan_error_name"] == "stall" and parsed["recovery_level"] == 1
    assert parsed["settling_ms"] == 200 and parsed["last_applied_ms"] == 999
    assert parsed["settings"]["mode"] == "AUTO"
    raw = bytearray(fake._settings_bytes())
    raw[20] ^= 1
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_settings(bytes(raw))
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_settings(fake._settings_bytes()[:-1])
    bad = bytearray(fake._settings_bytes())
    bad[0:4] = b"XXXX"
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_settings(bytes(bad))
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_settings(bytes(bad[:4]) + b"\x02\x00" + bytes(bad[6:]))


def test_parse_caps_and_ack_strict():
    caps_raw = make_caps()
    caps = oscilloagent.parse_caps(caps_raw)
    assert caps["magic"] == "SCPB"
    assert caps["parameter_count"] == 13
    assert caps["settling_ms"] == 200 and caps["transaction_lifetime_ms"] == 3000
    assert caps["feature_transactions"] and caps["feature_arm"] and caps["feature_restart"]
    assert caps["writable_mask"] == 0x3FFE and caps["restart_mask"] == 0x23FE
    assert caps["absolute_max"]["mode"] == 3
    assert caps["absolute_max"]["trigger_position_px"] == 6122
    assert caps["absolute_min"]["ground_position_px"] == 21
    assert caps["absolute_min"]["trigger_position_px"] == 22
    for bad in (caps_raw[:-1], b"XXXX" + caps_raw[4:]):
        with pytest.raises(oscilloagent.ProtocolError):
            oscilloagent.parse_caps(bad)
    bad = bytearray(caps_raw)
    bad[10] ^= 1
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_caps(bytes(bad))

    raw = make_ack(error=0, token=5, param_id=3, value=1234, staged_mask=0x8,
                   sequence=7, revision=9)
    ack = oscilloagent.parse_ack(raw)
    assert ack["error"] == 0 and ack["token"] == 5 and ack["id"] == 3
    assert ack["value"] == 1234 and ack["staged_mask"] == 0x8
    assert ack["sequence"] == 7 and ack["revision"] == 9
    for bad in (raw[:-1], b"B" + raw[1:]):
        with pytest.raises(oscilloagent.ProtocolError):
            oscilloagent.parse_ack(bad)
    bad = bytearray(raw)
    bad[5] ^= 0x80
    with pytest.raises(oscilloagent.ProtocolError):
        oscilloagent.parse_ack(bytes(bad))


def test_read_settings_caps_none_on_stall():
    fake = FakeScope040(firmware="0.3.1")
    assert oscilloagent.read_settings(fake) is None
    assert oscilloagent.read_caps(fake) is None
    fake2 = FakeScope040(firmware="0.2.0")
    assert oscilloagent.read_settings(fake2) is None
    assert oscilloagent.read_caps(fake2) is None


# ---------------------------------------------------------------------------
# Time base / human settings tables

@pytest.mark.parametrize("index", list(range(22)))
def test_time_base_sample_period_matches_timing_info(index):
    period = oscilloagent.time_base_sample_period_ns(index)
    hb, data = make_capture(0x00010001, values=[0, 0, index, 128, 128, 0, 0, 0, 0,
                                                3072, 0, 0, 0])
    header = oscilloagent.parse_header(hb)
    # timer header uses the same PSC/ARR; bases 0..4 are continuous time in 0.4
    if index <= 4:
        assert period == pytest.approx(1166.6666667, rel=1e-9)
        header_cont = oscilloagent.parse_header(hb)
        header_cont["adc1_cr2"] = 0x2
        header_cont["adc1_smpr2"] = 0  # 1.5 cycles on channel 0
        header_cont["rcc_cfgr"] = (header_cont["rcc_cfgr"] & ~(3 << 14)) | (2 << 14)
        # 14 / 12 MHz = 1166.667 ns
        assert oscilloagent.timing_info(header_cont)["sample_period_ns"] == pytest.approx(period, rel=1e-6)
    assert oscilloagent.timing_info(header)["sample_period_ns"] == pytest.approx(period, rel=1e-9)
    full = oscilloagent.time_base_full_buffer_s(index)
    assert full == pytest.approx(period * 3072 / 1e9, rel=1e-9)
    human = oscilloagent.settings_to_human([0, 0, index, 128, 128, 0, 0, 0, 0, 3072, 0, 0, 0])
    assert human["sample_period_ns"] == pytest.approx(period, rel=1e-9)
    assert human["full_buffer_s"] == pytest.approx(full, rel=1e-9)
    assert human["time_base_index"] == index
    assert human["time_base_label"] == oscilloagent.TIME_BASE_LABELS[index]


def test_human_settings_labels_and_derived_trigger_level():
    values = [3, 10, 12, 100, 120, 5, 1, 1, 1, 3100, 15, 4, 0]
    human = oscilloagent.settings_to_human(values)
    assert human["mode"] == "SCAN"
    assert human["run"] == "HOLD"
    assert human["time_base_label"] == "10ms/Div"
    assert human["voltage_range_index"] == 10 and human["voltage_range_label"] == "0.2V/Div"
    assert human["probe"] == "x10"
    assert human["trigger_slope"] == "falling"
    assert human["ground_position_px"] == 100
    assert human["trigger_level_px"] == 120
    # 0.2V/Div x10 range index 10 has 8000 uV/px
    assert human["trigger_level_v"] == pytest.approx((120 - 100) * 8000 / 1e6)
    assert human["trigger_sensitivity_px"] == 5
    assert human["trigger_position_px"] == 28
    assert human["output_frequency"] == "10Hz"
    assert human["measure_display"] == "Vpp"
    assert oscilloagent.settings_to_human([4, 0, 0, 128, 128, 0, 0, 0, 0, 3072, 0, 0, 0])["mode"] == "FIT"
    assert oscilloagent.OUTPUT_FREQUENCY_LABELS == [
        "1MHz", "500kHz", "200kHz", "100kHz", "50kHz", "20kHz", "10kHz", "5kHz",
        "2kHz", "1kHz", "500Hz", "200Hz", "100Hz", "50Hz", "20Hz", "10Hz"]


# ---------------------------------------------------------------------------
# apply_settings: every parameter, labels, read-back, coupling

def test_every_parameter_label_to_index_ack_and_readback():
    fake = FakeScope040()
    # mode, time base, slope, sensitivity, position, output, measure
    r = run_apply(fake, {"mode": "NORM", "time_base": "10ms/Div",
                         "trigger_slope": "falling",
                         "trigger_sensitivity_px": 10,
                         "trigger_position_px": 25,
                         "output_frequency": "10Hz",
                         "measure_display": "Vpp"})
    assert r["applied"] is True
    assert fake.values[0] == 1 and fake.values[2] == 12 and fake.values[6] == 1
    assert fake.values[5] == 10 and fake.values[9] == 3097
    assert fake.values[10] == 15 and fake.values[11] == 4
    assert r["settings"]["mode"] == "NORM"
    assert r["settings"]["time_base_label"] == "10ms/Div"
    assert r["settings"]["trigger_position_px"] == 25
    assert r["settings"]["output_frequency"] == "10Hz"
    assert r["settings"]["measure_display"] == "Vpp"
    assert r["requested"]["time_base"] == "10ms/Div"
    # several settings = one commit
    assert len(fake.calls_for(0x58)) == 1
    assert len(fake.calls_for(0x57)) >= 1 + 7

    # probe x10 + duplicate voltage label resolved with resulting probe
    r2 = run_apply(fake, {"probe": "x10", "voltage_range": "1V/Div"})
    assert fake.values[7] == 1 and fake.values[1] == 12  # x10 1V/Div
    assert r2["settings"]["probe"] == "x10"
    assert r2["settings"]["voltage_range_label"] == "1V/Div"
    assert "voltage_range" not in r2["changed_by_device"]
    fake3 = FakeScope040()
    r3 = run_apply(fake3, {"voltage_range": "1V/Div"})
    assert fake3.values[1] == 6  # x1 1V/Div
    assert r3["settings"]["voltage_range_index"] == 6

    # probe alone moves range as the key does and reports coupling
    fake4 = FakeScope040()
    r4 = run_apply(fake4, {"probe": "x10"})
    assert fake4.values[1] == 10 and fake4.values[7] == 1
    assert "voltage_range" in r4["changed_by_device"]

    # run HOLD and ground position coupling moves VT
    fake5 = FakeScope040(values=[0, 0, 0, 100, 100, 0, 0, 0, 0, 3072, 0, 0, 0])
    r5 = run_apply(fake5, {"run": "HOLD", "ground_position_px": 150})
    assert fake5.values[8] == 1 and fake5.values[3] == 150
    assert fake5.values[4] == 150  # VT moved with V0
    assert "trigger_level_px" in r5["changed_by_device"]
    assert r5["settings"]["run"] == "HOLD"

    # trigger level px and volts
    fake6 = FakeScope040(values=[0, 0, 0, 100, 100, 0, 0, 0, 0, 3072, 0, 0, 0])
    r6 = run_apply(fake6, {"trigger_level_px": 130})
    assert fake6.values[4] == 130 and r6["settings"]["trigger_level_px"] == 130
    fake7 = FakeScope040(values=[0, 0, 0, 100, 100, 0, 0, 0, 0, 3072, 0, 0, 0])
    # range index 0: 400 uV/px; 0.01 V = 25 px -> VT 125
    r7 = run_apply(fake7, {"trigger_level_v": 0.010})
    assert fake7.values[4] == 125
    assert r7["requested"]["trigger_level_v"] == pytest.approx(0.010)
    assert r7["settings"]["trigger_level_px"] == 125
    # resulting range (x10, 0.2V/Div -> 8000 uV/px) used for volts
    fake8 = FakeScope040()
    r8 = run_apply(fake8, {"probe": "x10", "trigger_level_v": 0.080})
    assert fake8.values[4] == 128 + 10
    assert "trigger_level_v" not in r8["overridden_on_device"]


def test_trigger_level_v_range_and_conflict_and_never_commit():
    fake = FakeScope040(values=[0, 0, 0, 100, 100, 0, 0, 0, 0, 3072, 0, 0, 0])
    with pytest.raises(oscilloagent.UsageError) as ei:
        run_apply(fake, {"trigger_level_v": 10.0})
    msg = str(ei.value)
    assert "allowed interval" in msg and "V" in msg
    with pytest.raises(oscilloagent.UsageError):
        run_apply(fake, {"trigger_level_px": 120, "trigger_level_v": 0.001})
    # wrong types / out of range / unknown name / action conflict never COMMIT
    for bad in ({"mode": "FIT"}, {"mode": 99}, {"time_base": "7us/Div"},
                {"trigger_sensitivity_px": 99}, {"ground_position_px": 20},
                {"voltage_range": "100V/Div"}, {"probe": "x5"},
                {"measure_display": "Nope"}, {"output_frequency": "1Hz"},
                {"trigger_position_px": 4000}, {"ground_position_px": True},
                {"ground_position_px": "abc"}, {"not_a_setting": 1}):
        with pytest.raises(oscilloagent.UsageError):
            run_apply(fake, bad)
    assert len(fake.calls_for(0x58)) == 0
    assert len(fake.calls_for(0x57)) == 0


# ---------------------------------------------------------------------------
# every error code 1..8

def test_every_error_code_1_to_8():
    # code 1: bad token in STAGE ack
    fake = FakeScope040()
    def hook1(req, value, index, length):
        if req == 0x57 and (index & 0xFF) != 0:
            return make_ack(error=1, token=9, param_id=index & 0xFF)
        return None
    fake.hook = hook1
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"mode": "NORM"})
    assert ei.value.code == 1 and "token" in str(ei.value)

    # code 3: unknown id ack
    fake = FakeScope040()
    def hook3(req, value, index, length):
        if req == 0x57 and (index & 0xFF) != 0:
            return make_ack(error=3, token=1, param_id=99)
        return None
    fake.hook = hook3
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"mode": "NORM"})
    assert ei.value.code == 3 and "unknown id" in str(ei.value)

    # code 4: value out of absolute range on device (direct STAGE protocol)
    fake = FakeScope040()
    ack = oscilloagent.parse_ack(fake.control_in(0x57, 0, 0, 16))  # BEGIN
    tok = ack["token"]
    ack4 = oscilloagent.parse_ack(fake.control_in(0x57, 500, tok << 8 | 4, 16))
    assert ack4["error"] == 4 and ack4["id"] == 4
    # and via apply_settings when device reports it
    fake = FakeScope040()
    def hook4(req, value, index, length):
        if req == 0x57 and (index & 0xFF) == 4:
            return make_ack(error=4, token=1, param_id=4)
        return None
    fake.hook = hook4
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"ground_position_px": 120})
    assert ei.value.code == 4 and "absolute range" in str(ei.value)

    # code 5: staged mask mismatch (direct COMMIT)
    fake = FakeScope040()
    ack = oscilloagent.parse_ack(fake.control_in(0x57, 0, 0, 16))
    tok = ack["token"]
    fake.control_in(0x57, 1, tok << 8 | 1, 16)
    ack5 = oscilloagent.parse_ack(fake.control_in(0x58, 0, tok << 8, 16))
    assert ack5["error"] == 5
    # via apply_settings hook on COMMIT ack error 5
    fake = FakeScope040()
    def hook5(req, value, index, length):
        if req == 0x58:
            return make_ack(error=5)
        return None
    fake.hook = hook5
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"mode": "NORM"})
    assert ei.value.code == 5 and "mask" in str(ei.value)

    # code 6: revision conflict reported by 0x55 state 3
    fake = FakeScope040()
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"mode": "NORM"}, expected_revision=99)
    assert ei.value.code == 6 and "revision" in str(ei.value)
    assert fake.values[0] == 0  # rejected changes nothing

    # code 7: AUTO with time base >= 15 (parameter mode id 1)
    fake = FakeScope040()
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"mode": "AUTO", "time_base": "100ms/Div"})
    assert ei.value.code == 7 and ei.value.parameter == "mode"
    assert "not allowed" in str(ei.value)
    # action arm with mode NORM -> error 7 id 13 action
    fake = FakeScope040()
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"mode": "NORM"}, action=1)
    assert ei.value.code == 7 and ei.value.parameter == "action"
    # range outside the resulting probe interval -> error 7 id 2 (raw protocol)
    fake_b = FakeScope040()
    ack_b = oscilloagent.parse_ack(fake_b.control_in(0x57, 0, 0, 16))
    tok_b = ack_b["token"]
    fake_b.control_in(0x57, 12, tok_b << 8 | 2, 16)  # range 12 needs x10
    fake_b.control_in(0x57, 0, tok_b << 8 | 8, 16)   # probe x1
    ack_b = oscilloagent.parse_ack(fake_b.control_in(0x58, (1 << 2) | (1 << 8),
                                                 tok_b << 8, 16))
    assert ack_b["error"] == 0
    oscilloagent.parse_settings(fake_b.control_in(0x55, 0, 0, 64))
    st_b = oscilloagent.parse_settings(fake_b.control_in(0x55, 0, 0, 64))
    assert st_b["state"] == 3 and st_b["error"] == 7
    assert st_b["error_parameter"] == 2
    assert st_b["error_parameter_name"] == "voltage_range"

    # code 8: FIT active and mode not named
    fake = FakeScope040(values=[4, 0, 0, 128, 128, 0, 0, 0, 0, 3072, 0, 0, 0])
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(fake, {"measure_display": "Freq"})
    assert ei.value.code == 8 and "FIT" in str(ei.value)
    r = run_apply(fake, {"mode": "AUTO", "measure_display": "Freq"})
    assert r["applied"] is True and fake.values[0] == 0


def test_code_2_pending_retry_and_timeout():
    fake = FakeScope040()
    attempts = {"n": 0}
    real_handle = fake.control_in
    def hook(req, value, index, length):
        if req == 0x57 and (index & 0xFF) == 0:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                return make_ack(error=2)
        return None
    fake.hook = hook
    r = run_apply(fake, {"mode": "NORM"})
    assert r["applied"] and attempts["n"] == 3

    fake2 = FakeScope040()
    def hook2(req, value, index, length):
        if req == 0x57 and (index & 0xFF) == 0:
            return make_ack(error=2)
        return None
    fake2.hook = hook2
    clock = FakeClock()
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        oscilloagent.apply_settings(fake2, {"mode": "NORM"}, timeout=0.2,
                                sleep=clock.sleep, clock=clock)
    assert ei.value.code == 2 and "pending" in str(ei.value)
    assert len(clock.sleeps) >= 2 and all(s == pytest.approx(0.05) for s in clock.sleeps)


def test_lost_or_damaged_commit_ack_decided_by_0x55():
    fake = FakeScope040()
    fake.corrupt_commit_ack = 1
    r = run_apply(fake, {"mode": "NORM"})
    assert r["applied"] is True and fake.values[0] == 1
    assert len(fake.calls_for(0x58)) == 1  # never a second commit

    fake2 = FakeScope040()
    fake2.stall_commit_ack = True
    r2 = run_apply(fake2, {"mode": "NORM"})
    assert r2["applied"] is True and fake2.values[0] == 1
    assert len(fake2.calls_for(0x58)) == 1


def test_corrupted_0x55_poll_and_timeout():
    fake = FakeScope040()
    fake.corrupt_settings_reads = 1
    # first read is the initial current-settings read; make it the post-commit one
    fake.corrupt_settings_reads = 0
    counts = {"n": 0}
    def hook(req, value, index, length):
        if req == 0x55:
            counts["n"] += 1
            if counts["n"] == 2:  # first poll after commit is corrupted
                return b"\x00" * 64
        return None
    fake.hook = hook
    clock = FakeClock()
    r = oscilloagent.apply_settings(fake, {"mode": "NORM"}, sleep=clock.sleep, clock=clock)
    assert r["applied"] is True and fake.values[0] == 1
    assert 0.05 in clock.sleeps

    fake2 = FakeScope040()
    counts2 = {"n": 0}
    def hook2(req, value, index, length):
        if req == 0x55 and counts2["n"] >= 1:
            counts2["n"] += 1
            return b"\x00" * 64
        if req == 0x55:
            counts2["n"] += 1
        return None
    fake2.hook = hook2
    clock2 = FakeClock()
    with pytest.raises(oscilloagent.SettingsStateUnknown) as ei:
        oscilloagent.apply_settings(fake2, {"mode": "NORM"}, timeout=0.2,
                                sleep=clock2.sleep, clock=clock2)
    assert "may or may not have been applied" in str(ei.value)
    assert "scope_get_settings" in str(ei.value)


def test_device_unplugged_in_middle_settings():
    fake = FakeScope040()
    state = {"n": 0}
    def hook(req, value, index, length):
        if req == 0x58:
            state["n"] += 1
            raise oscilloagent.TransportError("USB device disconnected during control transfer")
        return None
    fake.hook = hook
    with pytest.raises(oscilloagent.SettingsStateUnknown) as ei:
        run_apply(fake, {"mode": "NORM"})
    assert "may or may not have been applied" in str(ei.value)
    assert state["n"] == 1


def test_key_changes_value_between_commit_and_readback():
    fake = FakeScope040()
    def hook(req, value, index, length):
        if req == 0x55 and fake.state == 1:
            fake._apply_pending()
            fake.press_key(11, 2)  # key changes output frequency after apply
        return None
    fake.hook = hook
    r = run_apply(fake, {"output_frequency": "1kHz"})
    assert r["applied"] is True
    assert r["settings"]["output_frequency"] == "200kHz"
    assert r["overridden_on_device"] == ["output_frequency"]
    assert r["revision"] == 3  # txn + key


def test_firmware_031_and_020_stall():
    for fw in ("0.3.1", "0.2.0"):
        fake = FakeScope040(firmware=fw)
        assert oscilloagent.read_settings(fake) is None
        assert oscilloagent.read_caps(fake) is None
        with pytest.raises(oscilloagent.UnsupportedFirmware):
            run_apply(fake, {"mode": "NORM"})


def test_adc_fault_text_with_recovery_level():
    fake = FakeScope040()
    fake.scan_error = 2
    fake.recovery_level = 3
    r = run_apply(fake, {"mode": "NORM"})
    assert r["adc_fault"] is not None
    assert "stall" in r["adc_fault"] and "recovery level 3" in r["adc_fault"]
    fake2 = FakeScope040()
    assert run_apply(fake2, {"mode": "NORM"})["adc_fault"] is None


def test_action_arm_and_restart():
    fake = FakeScope040()
    quick = FakeScope040()
    r = run_apply(fake, {}, action=1)
    assert r["applied"] is True
    assert fake.values[0] == 2 and fake.values[8] == 0  # SING + RUN
    assert fake.first_capture_id == fake.capture_id + 1
    assert r["first_capture_id"] == fake.first_capture_id
    assert r["requested"]["action"] == "arm"
    # restart action leaves run RUN, keeps SING
    r2 = run_apply(fake, {}, action=2)
    assert r2["applied"] and fake.values[8] == 0
    with pytest.raises(oscilloagent.SettingsRejected) as ei:
        run_apply(quick, {"run": "HOLD"}, action=1)
    assert ei.value.code == 7 and ei.value.parameter == "action"


def test_transaction_without_changes_keeps_first_capture_id():
    fake = FakeScope040()
    fake.first_capture_id = 42
    r = run_apply(fake, {"mode": "AUTO"})
    assert r["applied"] is True
    assert fake.first_capture_id == 42
    assert r["first_capture_id"] == 42


# ---------------------------------------------------------------------------
# read_capture min_capture_id and wrap-around

def test_read_capture_min_capture_id_and_wrap():
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010001)
    clock = FakeClock()
    # equal accepted
    cap = oscilloagent.read_capture(fake, timeout=1.0, sleep=clock.sleep,
                                clock=clock, min_capture_id=0x00010001)
    assert cap.header["capture_id"] == 0x00010001
    # older rejected -> NotReady
    fake2 = FakeScope040()
    fake2.set_ready_capture(capture_id=0x00010001)
    clock2 = FakeClock()
    with pytest.raises(oscilloagent.NotReady) as ei:
        oscilloagent.read_capture(fake2, timeout=0.3, sleep=clock2.sleep,
                              clock=clock2, min_capture_id=0x00010002)
    assert "older than the required" in str(ei.value)
    # modulo 2^32 comparisons
    assert not oscilloagent._capture_id_before(0x00010001, 0xFFFFFFFF)
    assert oscilloagent._capture_id_before(0xFFFFFFFF, 0x00000002)
    assert not oscilloagent._capture_id_before(0x00010001, 0xFFFFFFFF)


def test_waiting_for_a_later_capture_does_not_renew_the_hold():
    """The device keeps a finished capture for 1 s after the last 0x53 request."""
    clock = FakeClock()

    class Held(FakeScope040):
        hold_until = 1.0

        def control_in(self, request, value=0, index=0, length=0, timeout_ms=2000):
            if clock() >= self.hold_until and self.next_id:
                self.set_ready_capture(capture_id=self.next_id)
                self.next_id = None
            if request == oscilloagent.CAPTURE_REQUEST:
                self.hold_until = clock() + 1.0
            return super().control_in(request, value, index, length, timeout_ms)

    fake = Held()
    fake.next_id = None
    fake.set_ready_capture(capture_id=0x00010001)
    fake.next_id = 0x00010002
    cap = oscilloagent.read_capture(fake, timeout=5.0, sleep=clock.sleep,
                                clock=clock, min_capture_id=0x00010002)
    assert cap.header["capture_id"] == 0x00010002
    assert clock() < 1.5


# ---------------------------------------------------------------------------
# CLI

def _patch_cli(monkeypatch, fake):
    monkeypatch.setattr(oscilloagent, "connect_device",
                        lambda **kw: (fake, oscilloagent.parse_info(fake.info)))


def test_cli_settings_limits_set_arm_and_errors(tmp_path, monkeypatch, capsys):
    fake = FakeScope040()
    _patch_cli(monkeypatch, fake)
    assert oscilloagent.main(["settings", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["settings"]["mode"] == "AUTO" and doc["revision"] == 1

    assert oscilloagent.main(["settings"]) == 0
    out = capsys.readouterr().out
    assert "mode: AUTO" in out and "time_base_label:" in out

    assert oscilloagent.main(["limits", "--json"]) == 0
    caps = json.loads(capsys.readouterr().out)
    assert caps["parameter_count"] == 13
    assert oscilloagent.main(["limits"]) == 0
    assert "settling_ms: 200" in capsys.readouterr().out

    assert oscilloagent.main(["set", "mode=NORM", "output_frequency=10Hz", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["applied"] is True and res["settings"]["mode"] == "NORM"
    assert fake.values[0] == 1 and fake.values[10] == 15

    assert oscilloagent.main(["set", "trigger_level_v=0.01"]) == 0
    out = capsys.readouterr().out
    assert "applied: True" in out

    assert oscilloagent.main(["arm", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["settings"]["mode"] == "SING" and res["settings"]["run"] == "RUN"

    # unknown name lists allowed names
    rc = oscilloagent.main(["set", "bogus=1"])
    err = capsys.readouterr().err
    assert rc != 0 and "unknown setting name" in err and "trigger_level_v" in err

    # rejected -> non-zero with reason
    rc = oscilloagent.main(["set", "mode=AUTO", "time_base=100ms/Div"])
    err = capsys.readouterr().err
    assert rc != 0 and "rejected" in err and "not allowed" in err

    # revision conflict
    rc = oscilloagent.main(["set", "mode=NORM", "--expect-revision", "9999"])
    err = capsys.readouterr().err
    assert rc != 0 and "revision" in err and "rejected" in err


def test_cli_capture_min_id_and_unsupported(tmp_path, monkeypatch, capsys):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    _patch_cli(monkeypatch, fake)
    out = tmp_path / "out"
    rc = oscilloagent.main(["capture", "--out", str(out), "--name", "cap",
                        "--no-png", "--min-id", str(0x00010005)])
    assert rc == 0
    assert (out / "cap.bin").exists()
    rc = oscilloagent.main(["capture", "--out", str(out), "--name", "old",
                        "--no-png", "--timeout", "0", "--min-id",
                        str(0x00010006)])
    assert rc == 3

    old = FakeScope040(firmware="0.3.1")
    _patch_cli(monkeypatch, old)
    for args in (["settings"], ["limits"], ["set", "mode=NORM"], ["arm"]):
        rc = oscilloagent.main(args)
        assert rc != 0
        err = capsys.readouterr().err
        assert "remote control not supported by firmware 0.3.1" in err


# ---------------------------------------------------------------------------
# Review findings

def test_level_interval_uses_current_sensitivity_not_slope():
    # VS 40 (id 6), slope falling (id 7): allowed VT is 61..178
    fake = FakeScope040(values=[0, 6, 3, 128, 128, 40, 1, 0, 0, 3072, 0, 0, 0])
    with pytest.raises(oscilloagent.InvalidSetting, match=r"61\.\.178"):
        run_apply(fake, {"trigger_level_px": 50})
    assert not fake.calls_for(0x57) and not fake.calls_for(0x58)
    assert run_apply(fake, {"trigger_level_px": 61})["settings"]["trigger_level_px"] == 61


def _press_before_begin(fake, sid, value, times=1):
    state = {"left": times, "value": value}

    def hook(request, _value, index, _length):
        if request == 0x57 and index == 0 and state["left"]:
            state["left"] -= 1
            fake.press_key(sid, state["value"])
            state["value"] += 1
        return None
    fake.hook = hook


def test_level_in_volts_is_recomputed_after_key_press():
    values = [1, 6, 3, 60, 70, 3, 0, 0, 0, 3072, 0, 0, 0]
    fake = FakeScope040(values=values)
    _press_before_begin(fake, 4, 100)      # ground moves 60 -> 100 in between
    r = run_apply(fake, {"trigger_level_v": 2.0})
    expected = 100 + round(2.0e6 / oscilloagent.V_SCALE[6])
    assert r["settings"]["ground_position_px"] == 100
    assert r["settings"]["trigger_level_px"] == expected
    assert len(fake.calls_for(0x58)) == 2

    fake = FakeScope040(values=values)     # keys never stop: an honest conflict
    _press_before_begin(fake, 4, 100, times=99)
    with pytest.raises(oscilloagent.SettingsRejected) as err:
        run_apply(fake, {"trigger_level_v": 2.0})
    assert err.value.code == 6 and len(fake.calls_for(0x58)) == 3

    fake = FakeScope040(values=values)     # the caller's own revision: no retry
    _press_before_begin(fake, 4, 100)
    with pytest.raises(oscilloagent.SettingsRejected) as err:
        run_apply(fake, {"trigger_level_v": 2.0}, expected_revision=1)
    assert err.value.code == 6 and len(fake.calls_for(0x58)) == 1


def test_every_setting_reads_back_under_its_own_name():
    human = run_apply(FakeScope040(), {"time_base": "50us/Div"})["settings"]
    assert set(oscilloagent.ALLOWED_SETTING_NAMES) <= set(human)
    assert human["time_base"] == "50us/Div"
