import asyncio
import json
import os
import subprocess
import sys
import threading
import time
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
from fake_scope040 import FakeScope040  # noqa: E402
from mcp import Client  # noqa: E402

OLD_TOOL_NAMES = {"scope_info", "scope_status", "scope_diagnostics", "scope_capture",
                  "scope_get_samples", "scope_measure"}
CONTROL_TOOL_NAMES = OLD_TOOL_NAMES | {"scope_get_settings", "scope_set_settings",
                                       "scope_arm"}


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += dt


def make_scope(tmp_path, fake, control=True, clock=None, sleep=None,
               lock_path=..., **kw):
    info = oscilloagent.parse_info(fake.info)
    transports = []

    def connect(**kwargs):
        transports.append(fake)
        return fake, info

    if lock_path is ...:
        tmp_path.mkdir(parents=True, exist_ok=True)
        lock_path = tmp_path / "test.lock"
    args = dict(connect=connect, origin="test", lock_path=lock_path, control=control)
    if clock is not None:
        args["clock"] = clock
    if sleep is not None:
        args["sleep"] = sleep
    args.update(kw)
    scope = oscilloagent_mcp.Scope(tmp_path / "store", **args)
    scope._test_fakes = transports
    return scope


def call(scope, tool, args=None):
    async def go():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return await client.call_tool(tool, args or {})
    return asyncio.run(go())


def error_payload(result):
    assert result.is_error, result.content
    text = result.content[0].text
    return json.loads(text[text.index("{"):])


# ---------------------------------------------------------------------------
# Tool list / mode truthfulness

def test_without_control_tool_list_is_031_and_set_fails(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake, control=False)
    async def list_tools():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return (await client.list_tools()).tools
    tools = asyncio.run(list_tools())
    assert {t.name for t in tools} == OLD_TOOL_NAMES
    assert len(tools) == 6
    res = call(scope, "scope_info")
    caps = res.structured_content["capabilities"]
    assert caps["read_only"] is True
    assert caps["settings_change_over_mcp"] is False
    # calling a control tool fails
    try:
        res = call(scope, "scope_set_settings", {"mode": "NORM"})
    except Exception as exc:
        assert "scope_set_settings" in str(exc) or "not found" in str(exc).lower()
    else:
        assert res.is_error


def test_control_mode_tools_texts_annotations_and_capabilities(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake, control=True)
    async def describe():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            tools = (await client.list_tools()).tools
            return tools, client
    tools, _ = asyncio.run(describe())
    by_name = {t.name: t for t in tools}
    assert set(by_name) == CONTROL_TOOL_NAMES
    for name in ("scope_get_settings", "scope_set_settings", "scope_arm",
                 "scope_capture"):
        assert "Use this when" in (by_name[name].description or "")
    set_tool = by_name["scope_set_settings"]
    assert set_tool.annotations.read_only_hint is False
    assert set_tool.annotations.destructive_hint is False
    assert set_tool.annotations.idempotent_hint is True
    arm_tool = by_name["scope_arm"]
    assert arm_tool.annotations.read_only_hint is False
    assert arm_tool.annotations.destructive_hint is False
    assert arm_tool.annotations.idempotent_hint is False
    cap_tool = by_name["scope_capture"]
    assert cap_tool.annotations.read_only_hint is False
    assert cap_tool.annotations.destructive_hint is False
    assert cap_tool.annotations.idempotent_hint is False
    # Literal enums in schema for labels
    props = set_tool.input_schema["properties"]
    assert "enum" in json.dumps(props["mode"])
    assert "since_capture_id" in by_name["scope_capture"].input_schema["properties"]
    # truth about control mode
    info = call(scope, "scope_info").structured_content
    assert info["capabilities"]["read_only"] is False
    assert info["capabilities"]["settings_change_over_mcp"] is True
    instr = oscilloagent_mcp.CONTROL_INSTRUCTIONS.lower()
    assert "scope_set_settings" in instr and "read-only" not in instr


def test_control_server_instructions_used_in_session(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake, control=True)
    async def init_instr():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return client
    # the client exposes initialization result instructions via private attr if present
    # check at least that build_server does not use the read-only instructions
    server = oscilloagent_mcp.build_server(scope)
    assert server.instructions == oscilloagent_mcp.CONTROL_INSTRUCTIONS
    assert "scope_arm" in server.instructions
    scope2 = make_scope(tmp_path / "ro", fake, control=False)
    server2 = oscilloagent_mcp.build_server(scope2)
    assert server2.instructions == oscilloagent_mcp.INSTRUCTIONS
    assert len(oscilloagent_mcp.INSTRUCTIONS) <= 700


# ---------------------------------------------------------------------------
# get_settings / set_settings / arm

def test_get_settings_shape_and_allowed(tmp_path):
    fake = FakeScope040(values=[1, 6, 5, 100, 120, 10, 0, 0, 0, 3072, 0, 0, 0])
    scope = make_scope(tmp_path, fake, control=True)
    res = call(scope, "scope_get_settings")
    assert not res.is_error, res.content
    doc = res.structured_content
    assert doc["revision"] == 1
    assert doc["settings"]["mode"] == "NORM"
    assert doc["settings"]["trigger_level_px"] == 120
    assert doc["transaction"]["state"] == "none"
    assert doc["adc_fault"] is None
    allowed = doc["allowed"]
    assert allowed["time_base"] == oscilloagent.TIME_BASE_LABELS
    assert allowed["trigger_level_px"] == [21 + 10, 218 - 10]
    assert allowed["trigger_position_px"] == [-1000, 1000]
    # range index 6 (x1 1V/Div) = 40000 uV/px, V0=100
    assert allowed["trigger_level_v"][0] == pytest.approx((31 - 100) * 40000 / 1e6)
    assert allowed["trigger_level_v"][1] == pytest.approx((208 - 100) * 40000 / 1e6)
    assert allowed["voltage_range"]["x1"][0] == "10mV/Div"
    assert allowed["voltage_range"]["x10"][-1] == "100V/Div"


def test_set_settings_result_next_step_and_errors(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake, control=True)
    res = call(scope, "scope_set_settings", {
        "mode": "SING", "time_base": "2ms/Div", "output_frequency": "1kHz",
        "measure_display": "Vrms"})
    assert not res.is_error, res.content
    r = res.structured_content
    assert r["applied"] is True
    assert r["settings"]["mode"] == "SING"
    assert r["settings"]["time_base_label"] == "2ms/Div"
    assert r["settings"]["output_frequency"] == "1kHz"
    assert r["settings"]["measure_display"] == "Vrms"
    assert r["next_step"] == (
        f"Capture with since_capture_id={r['first_capture_id']} and "
        f"expected_revision={r['revision']}.")
    assert r["expected_capture_seconds"] == pytest.approx(
        r["settling_ms"] / 1000.0 + r["settings"]["full_buffer_s"])
    assert len(fake.calls_for(0x58)) == 1

    # at least one parameter
    err = error_payload(call(scope, "scope_set_settings", {}))
    assert err["code"] == "INVALID_SETTING"
    # invalid setting (trigger_level_px + trigger_level_v)
    err = error_payload(call(scope, "scope_set_settings", {
        "trigger_level_px": 120, "trigger_level_v": 0.1}))
    assert err["code"] == "INVALID_SETTING"
    # out of local range
    err = error_payload(call(scope, "scope_set_settings",
                             {"trigger_sensitivity_px": 99}))
    assert err["code"] == "INVALID_SETTING"
    # conflict reported by device code 6
    err = error_payload(call(scope, "scope_set_settings", {
        "mode": "NORM", "expected_revision": 999}))
    assert err["code"] == "SETTINGS_CONFLICT"
    assert err["reason"] and "revision" in err["reason"]
    # rejected code 7 with parameter and reason
    err = error_payload(call(scope, "scope_set_settings", {
        "mode": "AUTO", "time_base": "100ms/Div"}))
    assert err["code"] == "SETTINGS_REJECTED"
    assert err["parameter"] == "mode"
    assert "not allowed" in err["reason"]
    # rejected before COMMIT for wrong types never commit
    commits_before = len(fake.calls_for(0x58))
    err = error_payload(call(scope, "scope_set_settings",
                             {"ground_position_px": 20}))
    assert err["code"] == "INVALID_SETTING"
    assert len(fake.calls_for(0x58)) == commits_before


def test_set_settings_scan_next_step_and_expected_capture(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake, control=True)
    res = call(scope, "scope_set_settings", {
        "mode": "SCAN", "time_base": "100ms/Div", "ground_position_px": 140})
    assert not res.is_error, res.content
    r = res.structured_content
    assert r["settings"]["mode"] == "SCAN"
    assert r["settling_ms"] == 200
    assert r["expected_capture_seconds"] == pytest.approx(
        0.2 + r["settings"]["full_buffer_s"])
    assert "HOLD" in r["next_step"]
    assert f"since_capture_id={r['first_capture_id']}" in r["next_step"]


def test_arm_result_and_rejected_arm(tmp_path):
    fake = FakeScope040()
    scope = make_scope(tmp_path, fake, control=True)
    res = call(scope, "scope_arm", {"time_base": "5ms/Div"})
    assert not res.is_error, res.content
    r = res.structured_content
    assert r["settings"]["mode"] == "SING"
    assert r["settings"]["run"] == "RUN"
    assert f"since_capture_id={r['first_capture_id']}" in r["next_step"]
    err = error_payload(call(scope, "scope_arm", {"mode": "NORM"}))
    assert err["code"] == "SETTINGS_REJECTED"
    assert err["parameter"] == "action"


def test_unsupported_firmware_mcp(tmp_path):
    for fw in ("0.3.1", "0.2.0"):
        fake = FakeScope040(firmware=fw)
        fake.set_ready_capture(capture_id=0x00010001)
        scope = make_scope(tmp_path / fw, fake, control=True)
        for tool, args in (("scope_get_settings", {}),
                           ("scope_set_settings", {"mode": "NORM"}),
                           ("scope_arm", {})):
            err = error_payload(call(scope, tool, args))
            assert err["code"] == "UNSUPPORTED_FIRMWARE", tool
            assert fw in err["message"]


# ---------------------------------------------------------------------------
# Full agent cycle over a real MCP client session

def test_full_agent_cycle_get_set_capture_samples_measure_set_capture(tmp_path):
    fake = FakeScope040()
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, control=True, clock=clock, sleep=clock.sleep)

    res = call(scope, "scope_get_settings")
    assert not res.is_error, res.content
    assert res.structured_content["settings"]["mode"] == "AUTO"

    res = call(scope, "scope_set_settings", {
        "mode": "SING", "time_base": "100us/Div", "trigger_level_v": 0.004,
        "trigger_slope": "falling"})
    assert not res.is_error, res.content
    s1 = res.structured_content
    fcid1 = s1["first_capture_id"]
    assert s1["settings"]["mode"] == "SING" and s1["settings"]["run"] == "RUN"
    assert s1["settings"]["trigger_slope"] == "falling"
    assert s1["overridden_on_device"] == []
    # device completes the single capture -> HOLD with a ready capture
    fake.complete_single_capture()
    res = call(scope, "scope_capture", {
        "cycle": "new", "since_capture_id": fcid1, "timeout_s": 5})
    assert not res.is_error, res.content
    cap1 = res.structured_content
    assert cap1["acquisition"]["adc_cycle"] == "started_after_settings"
    assert cap1["acquisition"]["new_measurement"] is True
    assert cap1["acquisition"]["device_capture_id"] == fcid1
    sc = cap1["acquisition"]["settings_check"]
    assert sc["revision_before"] == sc["revision_after"]
    assert sc["first_capture_id"] == fcid1
    assert sc["capture_after_last_remote_change"] is True
    assert sc["changed_during_capture"] is False
    assert cap1["settings_check"] == sc

    stored1 = cap1["capture_id"]
    res = call(scope, "scope_get_samples", {
        "capture_id": stored1, "start": 0, "count": 8})
    assert not res.is_error, res.content
    assert len(res.structured_content["adc"]) == 8
    assert res.structured_content["device_capture_id"] == fcid1
    res = call(scope, "scope_measure", {"capture_id": stored1})
    assert not res.is_error, res.content
    assert res.structured_content["device_capture_id"] == fcid1

    # second change: old ready capture must not be returned as new
    old_ready = fake.capture_id
    res = call(scope, "scope_set_settings", {"voltage_range": "0.2V/Div"})
    assert not res.is_error, res.content
    s2 = res.structured_content
    fcid2 = s2["first_capture_id"]
    assert fcid2 != fcid1 and fcid2 > old_ready
    assert s2["settling_ms"] == 200
    # the completed SING left the device in HOLD: no capture can come
    res = call(scope, "scope_capture", {
        "since_capture_id": fcid2, "timeout_s": 1})
    assert error_payload(res)["code"] == "DEVICE_IN_HOLD"
    r = call(scope, "scope_set_settings", {"run": "RUN"}).structured_content
    fcid2 = r["first_capture_id"]
    # running, but still no capture for the new settings: old not returned
    res = call(scope, "scope_capture", {
        "since_capture_id": fcid2, "timeout_s": 1})
    assert error_payload(res)["code"] == "NOT_READY"
    # now device produces the new capture
    fake.set_ready_capture(capture_id=fcid2)
    res = call(scope, "scope_capture", {"since_capture_id": fcid2, "timeout_s": 5})
    assert not res.is_error, res.content
    cap2 = res.structured_content
    assert cap2["acquisition"]["device_capture_id"] == fcid2
    assert cap2["acquisition"]["adc_cycle"] == "started_after_settings"
    assert cap2["acquisition"]["new_measurement"] is True
    assert cap2["settings_check"]["capture_after_last_remote_change"] is True


def test_capture_since_in_hold_after_sing_and_old_capture_never_new(tmp_path):
    fake = FakeScope040()
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, control=True, clock=clock, sleep=clock.sleep)
    # existing old READY capture
    fake.set_ready_capture(capture_id=0x00020001)
    res = call(scope, "scope_arm", {})
    r = res.structured_content
    fcid = r["first_capture_id"]
    assert fcid == 0x00020002
    # arm discarded old capture state in fake; simulate SING completion -> HOLD
    fake.complete_single_capture()
    assert fake.values[8] == 1
    res = call(scope, "scope_capture", {
        "cycle": "new", "since_capture_id": fcid, "timeout_s": 5})
    assert not res.is_error, res.content
    acq = res.structured_content["acquisition"]
    assert acq["adc_cycle"] == "started_after_settings"
    assert acq["new_measurement"] is True
    assert acq["device_capture_id"] == fcid
    # without since, cycle new in HOLD is still refused as before
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 5})
    err = error_payload(res)
    assert err["code"] == "DEVICE_IN_HOLD"


def test_old_ready_capture_never_returned_as_new_for_since(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010001)
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, control=True, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {
        "since_capture_id": 0x00010002, "timeout_s": 1})
    err = error_payload(res)
    assert err["code"] == "NOT_READY"
    assert "older than the required" in err["message"]
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []
    # equal or newer accepted
    fake.set_ready_capture(capture_id=0x00010002)
    res = call(scope, "scope_capture", {
        "since_capture_id": 0x00010002, "timeout_s": 1})
    assert not res.is_error, res.content
    assert res.structured_content["acquisition"]["device_capture_id"] == 0x00010002


def test_capture_timeout_limit_and_full_buffer_hint(tmp_path):
    fake = FakeScope040()
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, control=True, clock=clock, sleep=clock.sleep)
    # timeout above 30 requires since_capture_id
    err = error_payload(call(scope, "scope_capture",
                             {"timeout_s": 31, "cycle": "any"}))
    assert err["code"] == "INVALID_SETTING"
    # slow time base: 10s/Div -> full buffer is ~1228.8 s
    fake.values[2] = 21
    fake.capture_state = 0
    fake._capture_header = None
    res = call(scope, "scope_capture", {"since_capture_id": 1, "timeout_s": 1})
    err = error_payload(res)
    assert err["code"] == "NOT_READY"
    assert "needs about" in err["hint"]
    assert "1228" in err["hint"]
    assert "timeout_s" in err["hint"]
    assert "faster time base" in err["hint"] or "HOLD" in err["hint"]


def test_capture_older_than_first_capture_id_and_old_firmware_null(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    fake.first_capture_id = 0x00020000
    scope = make_scope(tmp_path, fake, control=True)
    res = call(scope, "scope_capture", {})
    assert not res.is_error, res.content
    acq = res.structured_content["acquisition"]
    assert acq["settings_check"]["capture_after_last_remote_change"] is False
    assert acq["new_measurement"] is False
    assert "belongs to the earlier settings" in acq["summary"]
    assert "first_capture_id" in acq["summary"]

    old = FakeScope040(firmware="0.3.1")
    old.set_ready_capture(capture_id=0x00010005)
    scope_old = make_scope(tmp_path / "old", old, control=False)
    res = call(scope_old, "scope_capture", {})
    assert not res.is_error, res.content
    answer = res.structured_content
    assert answer["settings_check"] is None
    assert answer["acquisition"]["settings_check"] is None
    assert answer["acquisition"]["adc_cycle"] == "finished_before_request"


def test_capture_changed_during_capture_and_adc_fault_in_settings(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    state = {"capture_calls": 0}
    def hook(req, value, index, length):
        if req == 0x53 and value == 0 and index == 0:
            state["capture_calls"] += 1
            # a setting changes while the capture is running (key, source 1)
            fake.press_key(11, 1)
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake, control=True)
    res = call(scope, "scope_capture", {})
    assert not res.is_error, res.content
    sc = res.structured_content["acquisition"]["settings_check"]
    assert sc["revision_after"] == sc["revision_before"] + 1
    assert sc["changed_during_capture"] is True

    fake2 = FakeScope040()
    fake2.scan_error = 2
    fake2.recovery_level = 1
    scope2 = make_scope(tmp_path / "fault", fake2, control=True)
    doc = call(scope2, "scope_get_settings").structured_content
    assert "stall" in doc["adc_fault"] and "recovery level 1" in doc["adc_fault"]


# ---------------------------------------------------------------------------
# Concurrency: threads and two processes on one lock file

def test_threads_settings_during_capture_serialised_no_interleaving(tmp_path):
    fake = FakeScope040()
    fake.set_ready_capture(capture_id=0x00010005)
    def hook(req, value, index, length):
        if req == 0x53 and index == 1:
            time.sleep(0.08)
        return None
    fake.hook = hook
    scope = make_scope(tmp_path, fake, control=True, busy_timeout=5.0)
    results = {}

    def do_capture():
        results["capture"] = call(scope, "scope_capture", {})
    t1 = threading.Thread(target=do_capture)
    t1.start()
    time.sleep(0.02)
    results["set"] = call(scope, "scope_set_settings", {"mode": "NORM"})
    t1.join(timeout=10)
    assert not results["capture"].is_error, results["capture"].content
    assert not results["set"].is_error, results["set"].content
    # no settings request may appear between the capture header and blocks
    reqs = [(r, i) for r, v, i, l in fake.calls]
    cap_indices = [n for n, (r, i) in enumerate(reqs) if r == 0x53]
    assert cap_indices
    lo, hi = min(cap_indices), max(cap_indices)
    between = reqs[lo:hi + 1]
    assert all(r == 0x53 for r, i in between), reqs
    assert len(fake.calls_for(0x58)) == 1


def test_two_processes_one_lock_file_settings_busy(tmp_path):
    lock_path = tmp_path / ".scopelab-mcp.lock"
    holder = (
        "import sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import oscilloagent\n"
        "from pathlib import Path\n"
        "oscilloagent.default_lock_path = lambda: Path(sys.argv[2])\n"
        "with oscilloagent.usb_lock(path=sys.argv[2], timeout=2):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    env = {"HOME": os.environ.get("HOME", str(tmp_path)),
           "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", holder, str(HOST_DIR), str(lock_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env)
    try:
        assert proc.stdout.readline().strip() == "locked", proc.stderr.read()
        fake = FakeScope040()
        scope = make_scope(tmp_path / "s", fake, control=True,
                           lock_path=lock_path, busy_timeout=0.1)
        res = call(scope, "scope_set_settings", {"mode": "NORM"})
        err = error_payload(res)
        assert err["code"] == "BUSY"
        assert fake.calls == []  # no USB calls while lock is held elsewhere
        # CLI set also uses the same lock and exits 5
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import oscilloagent\n"
            "from pathlib import Path\n"
            "oscilloagent.default_lock_path = lambda: Path(sys.argv[2])\n"
            "oscilloagent.USB_LOCK_TIMEOUT = 0.2\n"
            "sys.exit(oscilloagent.main(['set', 'mode=NORM']))\n"
        )
        res2 = subprocess.run(
            [sys.executable, "-B", "-c", script, str(HOST_DIR), str(lock_path)],
            capture_output=True, text=True, timeout=10, env=env)
        assert res2.returncode == 5
        assert "busy" in res2.stderr.lower()
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def test_change_in_hold_tells_the_agent_to_run_or_arm(tmp_path):
    fake = FakeScope040(values=[2, 6, 3, 128, 128, 3, 0, 0, 1, 3072, 0, 0, 0])
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, control=True, clock=clock, sleep=clock.sleep)
    r = call(scope, "scope_set_settings", {"time_base": "50us/Div"}).structured_content
    assert r["settings"]["run"] == "HOLD"
    assert "scope_arm" in r["next_step"] and "run='RUN'" in r["next_step"]
    err = error_payload(call(scope, "scope_capture", {
        "since_capture_id": r["first_capture_id"], "timeout_s": 30}))
    assert err["code"] == "DEVICE_IN_HOLD" and clock.t < 1
    assert "scope_arm" in err["hint"] and "Press" not in err["hint"]
    r = call(scope, "scope_arm", {}).structured_content
    fake.complete_single_capture()
    res = call(scope, "scope_capture", {"since_capture_id": r["first_capture_id"]})
    assert not res.is_error and res.structured_content["acquisition"]["new_measurement"]


def test_read_only_server_keeps_button_hint(tmp_path):
    fake = FakeScope040(values=[0, 6, 3, 128, 128, 3, 0, 0, 1, 3072, 0, 0, 0])
    err = error_payload(call(make_scope(tmp_path, fake, control=False),
                             "scope_capture", {"cycle": "new"}))
    assert err["code"] == "DEVICE_IN_HOLD" and "Play/Pause" in err["hint"]


@pytest.mark.parametrize("sid,value,changed", [(9, 1, False), (12, 3, False), (3, 5, True)])
def test_changed_during_capture_means_a_capture_setting(tmp_path, sid, value, changed):
    fake = FakeScope040(values=[2, 6, 3, 128, 128, 3, 0, 0, 0, 3072, 0, 0, 0])
    r = call(make_scope(tmp_path, fake), "scope_arm", {}).structured_content
    fake.set_ready_capture(capture_id=r["first_capture_id"])
    done = []

    def hook(request, _v, index, _length):
        if request == 0x53 and index == 6 and not done:     # while the data are read
            done.append(1)
            fake.values[sid - 1] = value
            fake.revision += 1
            fake.source = 3
        return None
    fake.hook = hook
    sc = call(make_scope(tmp_path, fake), "scope_capture",
              {"since_capture_id": r["first_capture_id"]}).structured_content["settings_check"]
    assert sc["revision_after"] == sc["revision_before"] + 1
    assert sc["changed_during_capture"] is changed


def test_later_capture_in_hold_fails_at_once(tmp_path):
    """READY capture in HOLD, a later ID is asked for: no waiting until the timeout."""
    fake = FakeScope040(values=[2, 6, 3, 128, 128, 3, 0, 0, 1, 3072, 0, 0, 0])
    clock = FakeClock()
    scope = make_scope(tmp_path, fake, control=True, clock=clock, sleep=clock.sleep)
    fake.set_ready_capture()
    err = error_payload(call(scope, "scope_capture", {
        "since_capture_id": fake.capture_id + 1, "timeout_s": 10}))
    assert err["code"] == "DEVICE_IN_HOLD" and clock.t < 1
    ok = call(scope, "scope_capture", {"since_capture_id": fake.capture_id})
    assert not ok.is_error, ok.content
