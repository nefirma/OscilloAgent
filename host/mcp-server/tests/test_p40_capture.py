"""P4.0 review 1: untrustworthy captures are never new valid measurements."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

MCP_DIR = Path(__file__).resolve().parents[1]
HOST_DIR = MCP_DIR.parent
TESTS_DIR = HOST_DIR / "tests"
sys.path.insert(0, str(MCP_DIR))
sys.path.insert(0, str(HOST_DIR))
sys.path.insert(0, str(TESTS_DIR))
import oscilloagent  # noqa: E402
import oscilloagent_mcp  # noqa: E402
from fake_scope040 import FakeScope040, make_status  # noqa: E402
from mcp import Client  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += dt


def make_scope(tmp_path, fake, control=True, clock=None, sleep=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    info = oscilloagent.parse_info(fake.info)

    def connect(**kwargs):
        return fake, info

    args = dict(connect=connect, origin="test",
                lock_path=tmp_path / "test.lock", control=control)
    if clock is not None:
        args["clock"] = clock
    if sleep is not None:
        args["sleep"] = sleep
    return oscilloagent_mcp.Scope(tmp_path / "store", **args)


def call(scope, tool, args=None):
    async def go():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return await client.call_tool(tool, args or {})
    return asyncio.run(go())


def error_payload(result):
    assert result.is_error, result.content
    text = result.content[0].text
    return json.loads(text[text.index("{"):])


def assert_invalid(result, expected_reason):
    assert not result.is_error, result.content
    ans = result.structured_content
    assert ans["measurement_valid"] is False
    assert ans["acquisition"]["measurement_valid"] is False
    assert ans["acquisition"]["new_measurement"] is False
    assert expected_reason in ans["invalid_reasons"]
    assert ans["invalid_reasons"] == ans["acquisition"]["invalid_reasons"]
    assert ans["acquisition"]["summary"].startswith("NOT A VALID MEASUREMENT: ")
    assert expected_reason in ans["acquisition"]["summary"]
    assert "next_step" in ans
    cid = ans["acquisition"]["device_capture_id"]
    assert f"since_capture_id={(cid + 1) & 0xFFFFFFFF}" in ans["next_step"]
    assert "expected_revision=" in ans["next_step"]
    return ans


# ---------------------------------------------------------------------------
# 2a / 2d: SETTINGS read failures and retry

def test_before_read_stall_twice_settings_unverified_nothing_captured(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"n": 0}

    def hook(req, value, index, length):
        if req == 0x55:
            state["n"] += 1
            if state["n"] <= 2:
                raise oscilloagent.Stall()
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    err = error_payload(call(scope, "scope_capture", {"timeout_s": 5}))
    assert err["code"] == "SETTINGS_UNVERIFIED"
    assert state["n"] == 2  # one retry
    assert fake.calls_for(0x53) == []
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []


def test_before_read_bad_crc_twice_settings_unverified(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    fake.corrupt_settings_reads = 2
    scope = make_scope(tmp_path, fake)
    err = error_payload(call(scope, "scope_capture", {"timeout_s": 5}))
    assert err["code"] == "SETTINGS_UNVERIFIED"
    assert fake.calls_for(0x53) == []


def test_before_read_fails_once_then_works(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"n": 0}

    def hook(req, value, index, length):
        if req == 0x55:
            state["n"] += 1
            if state["n"] == 1:
                raise oscilloagent.Stall()
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"timeout_s": 5})
    assert not res.is_error, res.content
    ans = res.structured_content
    assert ans["measurement_valid"] is True
    assert ans["invalid_reasons"] == []
    assert state["n"] == 3  # before (2 attempts) + after (1)


def test_after_read_fails_twice_settings_unverified_nothing_stored(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"n": 0}

    def hook(req, value, index, length):
        if req == 0x55:
            state["n"] += 1
            if state["n"] >= 2:
                raise oscilloagent.Stall()
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    err = error_payload(call(scope, "scope_capture", {"timeout_s": 5}))
    assert err["code"] == "SETTINGS_UNVERIFIED"
    assert state["n"] == 3  # before + two after attempts
    assert fake.calls_for(0x53) != []  # capture was read before the failure
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []


def test_before_read_transport_error_keeps_usb_code(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)

    def hook(req, value, index, length):
        if req == 0x55:
            raise oscilloagent.TransportError("USB gone")
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    err = error_payload(call(scope, "scope_capture", {"timeout_s": 5}))
    assert err["code"] == "USB_DISCONNECTED_OR_TIMEOUT"


# ---------------------------------------------------------------------------
# 2c: NotReady with ADC fault -> ADC_FAULT

def test_calibration_fault_without_capture_is_adc_fault(tmp_path):
    fake = FakeScope040()
    fake.scan_error = 3
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, clock=clock, sleep=clock.sleep)
    err = error_payload(call(scope, "scope_capture", {
        "since_capture_id": 0x00010001, "timeout_s": 1}))
    assert err["code"] == "ADC_FAULT"
    assert err["scan_error"] == 3 and err["recovery_level"] == 0
    hint = err["hint"].lower()
    assert "scope_diagnostics" in hint and "wait" in hint and "retry" in hint


def test_not_ready_with_recovery_level_is_adc_fault(tmp_path):
    fake = FakeScope040()
    fake.recovery_level = 2
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, clock=clock, sleep=clock.sleep)
    err = error_payload(call(scope, "scope_capture", {
        "since_capture_id": 0x00010001, "timeout_s": 1}))
    assert err["code"] == "ADC_FAULT"
    assert err["scan_error"] == 0 and err["recovery_level"] == 2


# ---------------------------------------------------------------------------
# 2e: reasons

@pytest.mark.parametrize("scan_error", [1, 2, 3])
def test_scan_error_before_capture_invalid(tmp_path, scan_error):
    fake = FakeScope040()
    fake.scan_error = scan_error
    fake.set_ready_capture(capture_id=0x00010005)
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"timeout_s": 5})
    ans = assert_invalid(res, "adc_fault")
    assert ans["acquisition"]["new_adc_cycle"] is False


def test_scan_error_after_capture_invalid(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)

    def hook(req, value, index, length):
        if req == 0x53 and value == (0x00010005 & 0xFFFF) and index == 1:
            fake.scan_error = 2
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    assert_invalid(call(scope, "scope_capture", {"timeout_s": 5}), "adc_fault")


@pytest.mark.parametrize("level", [1, 2, 3])
def test_recovery_level_before_capture_invalid(tmp_path, level):
    fake = FakeScope040()
    fake.recovery_level = level
    fake.set_ready_capture(capture_id=0x00010005)
    scope = make_scope(tmp_path, fake)
    assert_invalid(call(scope, "scope_capture", {"timeout_s": 5}), "adc_recovery")


def test_recovery_level_after_capture_invalid(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)

    def hook(req, value, index, length):
        if req == 0x53 and value == (0x00010005 & 0xFFFF) and index == 1:
            fake.recovery_level = 1
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    assert_invalid(call(scope, "scope_capture", {"timeout_s": 5}), "adc_recovery")


def test_status_stall_counter_growth_marks_adc_recovery(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"status": 0}

    def hook(req, value, index, length):
        if req == 0x52:
            state["status"] += 1
            stalls = 1 if state["status"] >= 2 else 0
            return make_status(
                capture_state=2, scan_mode=0, sync_mode=fake.values[0],
                run_hold=fake.values[8], capture_id=fake.capture_id,
                time_base_index=fake.values[2],
                voltage_range_index=fake.values[1],
                dma_errors=0, scan_stalls=stalls)
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    ans = assert_invalid(call(scope, "scope_capture", {
        "since_capture_id": 0x00010005, "timeout_s": 5}), "adc_recovery")
    assert state["status"] == 2


def test_cycle_any_finished_capture_ignores_counter_growth_without_fault(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"status": 0}

    def hook(req, value, index, length):
        if req == 0x52:
            state["status"] += 1
            return make_status(
                capture_state=2, scan_mode=0, sync_mode=fake.values[0],
                run_hold=fake.values[8], capture_id=fake.capture_id,
                time_base_index=fake.values[2],
                voltage_range_index=fake.values[1],
                dma_errors=0, scan_stalls=1 if state["status"] >= 2 else 0)
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"cycle": "any", "timeout_s": 5})
    assert not res.is_error, res.content
    ans = res.structured_content
    assert ans["measurement_valid"] is True
    assert "adc_recovery" not in ans["invalid_reasons"]


def test_other_client_changes_range_between_set_and_capture_without_expected(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    r = call(scope, "scope_set_settings", {"mode": "SING", "time_base": "5ms/Div"}).structured_content
    fcid = r["first_capture_id"]
    fake.set_ready_capture(capture_id=fcid)
    # another client changes the voltage range
    other = oscilloagent.apply_settings(fake, {"voltage_range": "0.2V/Div"})
    assert other["applied"]
    assert fake.first_capture_id != fcid
    fake.set_ready_capture(capture_id=fake.first_capture_id)
    res = call(scope, "scope_capture", {
        "since_capture_id": fcid, "timeout_s": 5})
    ans = assert_invalid(res, "settings_changed_since_request")
    assert ans["acquisition"]["new_measurement"] is False


def test_other_client_changes_range_with_expected_revision_is_conflict(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    r = call(scope, "scope_set_settings", {"mode": "SING", "time_base": "5ms/Div"}).structured_content
    fcid = r["first_capture_id"]
    rev = r["revision"]
    fake.set_ready_capture(capture_id=fcid)
    other = oscilloagent.apply_settings(fake, {"voltage_range": "0.2V/Div"})
    assert other["applied"]
    fake.set_ready_capture(capture_id=fake.first_capture_id)
    captures_before = len(fake.calls_for(0x53))
    err = error_payload(call(scope, "scope_capture", {
        "since_capture_id": fcid, "expected_revision": rev, "timeout_s": 5}))
    assert err["code"] == "SETTINGS_CONFLICT"
    assert len(fake.calls_for(0x53)) == captures_before
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []


def test_keys_change_time_base_marks_since_request(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    r = call(scope, "scope_set_settings", {"mode": "SING", "time_base": "5ms/Div"}).structured_content
    fcid = r["first_capture_id"]
    fake.set_ready_capture(capture_id=fcid)
    fake.press_key(3, 5)  # time base key
    fake.set_ready_capture(capture_id=fake.first_capture_id)
    res = call(scope, "scope_capture", {"since_capture_id": fcid, "timeout_s": 5})
    ans = assert_invalid(res, "settings_changed_since_request")
    assert ans["invalid_reasons"]


def test_a_b_a_change_during_capture_detected_by_revision(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"step": 0}

    def hook(req, value, index, length):
        if req == 0x53 and value == (0x00010005 & 0xFFFF) and index in (1, 2):
            if state["step"] == 0:
                fake.values[11] = 1
                fake.revision += 1
                fake.source = 1
                state["step"] = 1
            elif state["step"] == 1:
                fake.values[11] = 0
                fake.revision += 1
                fake.source = 1
                state["step"] = 2
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"timeout_s": 5})
    ans = assert_invalid(res, "settings_changed_during_capture")
    sc = ans["settings_check"]
    assert sc["revision_after"] == sc["revision_before"] + 2
    assert sc["changed_during_capture"] is True


def test_header_flag_bit0_marks_during_capture(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005, header_overrides={"flags": 1})
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"timeout_s": 5})
    assert_invalid(res, "settings_changed_during_capture")


def test_header_range_differs_marks_capture_settings_mismatch(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    r = call(scope, "scope_set_settings", {"mode": "SING", "time_base": "5ms/Div"}).structured_content
    fcid = r["first_capture_id"]
    fake.set_ready_capture(capture_id=fcid,
                           header_overrides={"voltage_range_index": 7})
    res = call(scope, "scope_capture", {"since_capture_id": fcid, "timeout_s": 5})
    ans = assert_invalid(res, "capture_settings_mismatch")
    assert ans["acquisition"]["new_measurement"] is False


def test_sing_finishing_is_still_valid_with_expected_revision(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    r = call(scope, "scope_arm", {}).structured_content
    fcid, rev = r["first_capture_id"], r["revision"]
    fake.complete_single_capture()
    res = call(scope, "scope_capture", {
        "since_capture_id": fcid, "expected_revision": rev, "timeout_s": 5})
    assert not res.is_error, res.content
    ans = res.structured_content
    assert ans["measurement_valid"] is True
    assert ans["invalid_reasons"] == []
    assert ans["acquisition"]["measurement_valid"] is True
    assert ans["acquisition"]["new_measurement"] is True
    assert ans["settings_check"]["changed_during_capture"] is False
    assert ans["settings_check"]["revision_before"] == rev + 1


def test_lost_samples_and_clock_inconsistent_reasons(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005,
                           header_overrides={"clock_check": 1, "clock_excess": 84})
    scope = make_scope(tmp_path, fake)
    assert_invalid(call(scope, "scope_capture", {"timeout_s": 5}), "samples_lost")

    fake2 = FakeScope040()
    fake2.set_ready_capture(capture_id=0x00010005,
                            header_overrides={"clock_check": 1, "clock_excess": -84})
    scope2 = make_scope(tmp_path / "inc", fake2)
    assert_invalid(call(scope2, "scope_capture", {"timeout_s": 5}),
                   "clock_inconsistent")


# ---------------------------------------------------------------------------
# 2f: HOLD finished capture with different present settings only warns

def test_hold_finished_capture_header_differs_warns_but_stays_valid(tmp_path):
    fake = FakeScope040(values=[0, 0, 0, 128, 128, 0, 0, 0, 1, 3072, 0, 0, 0])
    fake.set_ready_capture(capture_id=0x00010005)
    # keys in HOLD move the time base; the frozen capture keeps its header
    fake.values[2] = 5
    fake.revision += 1
    fake.source = 1
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"cycle": "any", "timeout_s": 5})
    assert not res.is_error, res.content
    ans = res.structured_content
    assert ans["measurement_valid"] is True
    assert ans["acquisition"]["new_measurement"] is False
    assert any("present settings differ" in w for w in ans["warnings"])
    assert not ans["invalid_reasons"]


# ---------------------------------------------------------------------------
# 2g: invalid capture storage and retrieval

def test_invalid_capture_stored_with_flag_and_measure_flag_changes(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005,
                           header_overrides={"clock_check": 1, "clock_excess": 84})
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"timeout_s": 5})
    ans = assert_invalid(res, "samples_lost")
    cid = ans["capture_id"]
    folder = tmp_path / "store" / cid
    assert (folder / "capture.png").exists()
    record = json.loads((folder / "record.json").read_text(encoding="utf-8"))
    assert record["acquisition"]["measurement_valid"] is False
    assert record["acquisition"]["invalid_reasons"] == ["samples_lost"]

    reader = oscilloagent_mcp.Scope(tmp_path / "store", origin="test",
                                connect=lambda **kw: (_ for _ in ()).throw(
                                    AssertionError("no USB read for stored capture")),
                                lock_path=tmp_path / "test.lock")
    meas = call(reader, "scope_measure", {"capture_id": cid}).structured_content
    assert meas["measurement_valid"] is False
    assert meas["invalid_reasons"] == ["samples_lost"]
    assert any("not a valid measurement" in w for w in meas["warnings"])
    samples = call(reader, "scope_get_samples", {
        "capture_id": cid, "start": 0, "count": 4}).structured_content
    assert samples["measurement_valid"] is False
    assert samples["invalid_reasons"] == ["samples_lost"]


def _valid_capture_id(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    scope = make_scope(tmp_path, fake)
    res = call(scope, "scope_capture", {"timeout_s": 5})
    assert not res.is_error, res.content
    return res.structured_content["capture_id"]


def _reader(tmp_path):
    return oscilloagent_mcp.Scope(
        tmp_path / "store", origin="test",
        connect=lambda **kw: (_ for _ in ()).throw(AssertionError("unexpected USB")),
        lock_path=tmp_path / "test.lock")


def test_old_record_measurement_valid_is_null(tmp_path):
    cid = _valid_capture_id(tmp_path)
    path = tmp_path / "store" / cid / "record.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["acquisition"].pop("measurement_valid", None)
    record["acquisition"].pop("invalid_reasons", None)
    path.write_text(json.dumps(record), encoding="utf-8")
    reader = _reader(tmp_path)
    meas = call(reader, "scope_measure", {"capture_id": cid}).structured_content
    assert meas["measurement_valid"] is None
    assert meas["invalid_reasons"] is None
    assert any("no trusted measurement_valid" in w for w in meas["warnings"])
    samples = call(reader, "scope_get_samples", {
        "capture_id": cid, "start": 0, "count": 2}).structured_content
    assert samples["measurement_valid"] is None


def test_forged_non_bool_flag_is_null_never_true(tmp_path):
    cid = _valid_capture_id(tmp_path)
    path = tmp_path / "store" / cid / "record.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["acquisition"]["measurement_valid"] = "yes"
    path.write_text(json.dumps(record), encoding="utf-8")
    reader = _reader(tmp_path)
    meas = call(reader, "scope_measure", {"capture_id": cid}).structured_content
    assert meas["measurement_valid"] is None
    assert meas["measurement_valid"] is not True
    samples = call(reader, "scope_get_samples", {
        "capture_id": cid, "start": 0, "count": 2}).structured_content
    assert samples["measurement_valid"] is None
    assert samples["measurement_valid"] is not True


# ---------------------------------------------------------------------------
# 3: settings results, input window, next_step, COMMIT unknown

def test_settings_results_input_window_ready_and_next_step(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    doc = call(scope, "scope_get_settings").structured_content
    assert doc["measurement_ready"] is True and doc["not_ready_reasons"] == []
    window = doc["input_window_v"]
    vmin, vmax = oscilloagent.input_window_volts(0, 128)
    assert window["min"] == round(vmin, 4)
    assert window["max"] == round(vmax, 4)
    assert "connector" in window["note"] and "x10" in window["note"]

    r = call(scope, "scope_set_settings", {"time_base": "5ms/Div"}).structured_content
    assert r["measurement_ready"] is True and r["not_ready_reasons"] == []
    assert r["input_window_v"]["min"] == round(
        oscilloagent.input_window_volts(0, fake.values[3])[0], 4)
    assert f"since_capture_id={r['first_capture_id']}" in r["next_step"]
    assert f"expected_revision={r['revision']}" in r["next_step"]

    a = call(scope, "scope_arm", {}).structured_content
    assert f"since_capture_id={a['first_capture_id']}" in a["next_step"]
    assert f"expected_revision={a['revision']}" in a["next_step"]


def test_measurement_ready_reasons_fault_and_hold(tmp_path):
    fake = FakeScope040()
    fake.scan_error = 2
    scope = make_scope(tmp_path, fake)
    doc = call(scope, "scope_get_settings").structured_content
    assert doc["measurement_ready"] is False
    assert doc["not_ready_reasons"] == ["adc_fault"]
    r = call(scope, "scope_set_settings", {"mode": "NORM"}).structured_content
    assert r["applied"] is True
    assert r["measurement_ready"] is False and "adc_fault" in r["not_ready_reasons"]
    low = r["next_step"].lower()
    assert "settings are applied" in low and "no measurement yet" in low

    fake2 = FakeScope040(values=[0, 0, 0, 128, 128, 0, 0, 0, 1, 3072, 0, 0, 0])
    fake2.recovery_level = 2
    doc2 = call(make_scope(tmp_path / "f2", fake2),
                "scope_get_settings").structured_content
    assert doc2["measurement_ready"] is False
    assert doc2["not_ready_reasons"] == ["adc_recovery", "hold"]


def test_commit_without_result_is_settings_state_unknown(tmp_path):
    fake = FakeScope040()
    fake.corrupt_commit_ack = 1
    state = {"committed": False}

    def hook(req, value, index, length):
        if req == 0x58:
            state["committed"] = True
        if req == 0x55 and state["committed"]:
            return b"\x00" * 64
        return None
    fake.hook = hook
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, clock=clock, sleep=clock.sleep)
    err = error_payload(call(scope, "scope_set_settings", {"mode": "NORM"}))
    assert err["code"] == "SETTINGS_STATE_UNKNOWN"
    assert "may or may not have been applied" in err["message"]
    assert "scope_get_settings" in err["message"]
    assert len(fake.calls_for(0x58)) == 1


def test_commit_transport_error_is_state_unknown_but_before_commit_keeps_code(tmp_path):
    fake = FakeScope040()

    def hook_commit(req, value, index, length):
        if req == 0x58:
            raise oscilloagent.TransportError("USB device disconnected during control transfer")
        return None
    fake.hook = hook_commit
    scope = make_scope(tmp_path, fake)
    err = error_payload(call(scope, "scope_set_settings", {"mode": "NORM"}))
    assert err["code"] == "SETTINGS_STATE_UNKNOWN"
    assert len(fake.calls_for(0x58)) == 1

    fake2 = FakeScope040()

    def hook_stage(req, value, index, length):
        if req == 0x57:
            raise oscilloagent.TransportError("USB device disconnected during control transfer")
        return None
    fake2.hook = hook_stage
    scope2 = make_scope(tmp_path / "pre", fake2)
    err2 = error_payload(call(scope2, "scope_set_settings", {"mode": "NORM"}))
    assert err2["code"] == "USB_DISCONNECTED_OR_TIMEOUT"
    assert fake2.calls_for(0x58) == []


# ---------------------------------------------------------------------------
# Firmware before 0.4.0 path unchanged

def test_firmware_030_path_unchanged_and_read_only_schema(tmp_path):
    fake = FakeScope040(firmware="0.3.0")
    fake.set_ready_capture(capture_id=0x00010005)
    scope = make_scope(tmp_path, fake, control=False)
    res = call(scope, "scope_capture", {"cycle": "any", "timeout_s": 5})
    assert not res.is_error, res.content
    ans = res.structured_content
    assert ans["settings_check"] is None
    assert ans["acquisition"]["settings_check"] is None
    assert ans["measurement_valid"] is True
    assert ans["invalid_reasons"] == []
    assert not ans["acquisition"]["summary"].startswith("NOT A VALID MEASUREMENT")
    assert fake.calls_for(0x55) == []
    assert len(fake.calls_for(0x52)) == 1

    async def list_tools():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return {t.name: t for t in (await client.list_tools()).tools}
    tools = asyncio.run(list_tools())
    cap_props = tools["scope_capture"].input_schema["properties"]
    assert "since_capture_id" not in cap_props
    assert "expected_revision" not in cap_props


def test_firmware_030_header_flag_marks_invalid(tmp_path):
    fake = FakeScope040(firmware="0.3.0")
    fake.set_ready_capture(capture_id=0x00010005, header_overrides={"flags": 1})
    scope = make_scope(tmp_path, fake, control=False)
    res = call(scope, "scope_capture", {"cycle": "any", "timeout_s": 5})
    # old firmware has no settings revision, so next_step names cycle='new'
    assert not res.is_error, res.content
    ans = res.structured_content
    assert ans["measurement_valid"] is False
    assert ans["invalid_reasons"] == ["settings_changed_during_capture"]
    assert ans["next_step"] and "cycle='new'" in ans["next_step"]
    assert ans["acquisition"]["summary"].startswith("NOT A VALID MEASUREMENT: ")
    assert ans["settings_check"] is None


def test_expected_revision_needs_firmware_that_reports_it(tmp_path):
    fake = FakeScope040(firmware="0.3.0")
    fake.set_ready_capture(capture_id=0x00010005)
    err = error_payload(call(make_scope(tmp_path, fake), "scope_capture",
                             {"timeout_s": 5, "expected_revision": 1}))
    assert err["code"] == "UNSUPPORTED_FIRMWARE"
    assert fake.calls_for(0x53) == []


def test_hold_next_step_does_not_name_a_revision_that_run_will_change(tmp_path):
    fake = FakeScope040()
    r = call(make_scope(tmp_path, fake), "scope_set_settings",
             {"run": "HOLD"}).structured_content
    assert "returned by that call" in r["next_step"]
    assert f"expected_revision={r['revision']}" not in r["next_step"]


def test_invalid_single_capture_in_hold_is_repeated_with_arm(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake)
    r = call(scope, "scope_arm", {}).structured_content
    fake.complete_single_capture()
    fake.recovery_level = 1
    ans = call(scope, "scope_capture", {
        "since_capture_id": r["first_capture_id"], "expected_revision": r["revision"],
        "timeout_s": 5}).structured_content
    assert ans["measurement_valid"] is False
    assert ans["invalid_reasons"] == ["adc_recovery"]
    assert "scope_arm" in ans["next_step"]


def test_limitations_of_0_4_name_the_measured_analog_limits():
    import oscilloagent_mcp as m
    text = " ".join(m.limitations_for("0.4.0"))
    assert "overshoot" in text and "2-10 V/div" in text and "STORE_FULL" in text
    assert "overshoot" not in " ".join(m.limitations_for("0.3.0"))
