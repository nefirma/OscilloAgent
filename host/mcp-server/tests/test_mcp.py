import asyncio
import base64
import datetime
import hashlib
import http.client
import importlib.util
import json
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

MCP_DIR = Path(__file__).resolve().parents[1]
HOST_DIR = MCP_DIR.parent
sys.path.insert(0, str(MCP_DIR))
import oscilloagent_mcp  # noqa: E402
import oscilloagent  # noqa: E402
from mcp import Client  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "_host_test_oscilloagent", HOST_DIR / "tests" / "test_oscilloagent.py")
st = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(st)

SCRIPT = MCP_DIR / "oscilloagent_mcp.py"
TOOL_NAMES = {"scope_info", "scope_status", "scope_diagnostics", "scope_capture",
              "scope_get_samples", "scope_measure"}


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += dt


def make_info(fw="0.2"):
    return oscilloagent.parse_info(st.make_info(fw))


def make_scope(tmp_path, responder, connect=None, lock_path=..., **kwargs):
    transports = []
    info = make_info()

    def default_connect(**kw):
        tr = st.FakeTransport(responder)
        transports.append(tr)
        return tr, info

    if lock_path is ...:
        tmp_path.mkdir(parents=True, exist_ok=True)
        lock_path = tmp_path / "test.lock"
    scope = oscilloagent_mcp.Scope(
        tmp_path / "store", connect=connect or default_connect,
        origin="test", lock_path=lock_path, **kwargs)
    scope._test_transports = transports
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


def status_only_responder(status_bytes):
    def responder(req, value, index, length):
        if req == oscilloagent.STATUS_REQUEST:
            return status_bytes
        raise AssertionError(f"unexpected request {req:#x}")
    return responder


def capture_once(tmp_path, valid=3072, first_index=0, trigger_index=100,
                 samples=None, **header_overrides):
    hb, data, raw = st.make_capture(
        valid=valid, first_index=first_index, trigger_index=trigger_index,
        samples=samples, **header_overrides)
    cap_id = struct.unpack_from("<I", hb, 8)[0]
    status_bytes = st.make_status(capture_state=2, capture_id=cap_id)
    scope = make_scope(tmp_path, st.good_responder(hb, data, status_bytes))
    res = call(scope, "scope_capture", {})
    assert not res.is_error, res.content
    return scope, res.structured_content, hb, data, raw


# ---------------------------------------------------------------------------
# 1. Tools and schemas

def test_tools_schemas_and_metadata(tmp_path):
    hb, data, raw = st.make_capture()
    scope = make_scope(tmp_path, st.good_responder(hb, data))

    async def go():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return await client.list_tools()
    tools = asyncio.run(go()).tools
    assert len(tools) == 6
    assert {t.name for t in tools} == TOOL_NAMES
    forbidden = ("path", "device", "shell", "transport", "host", "port",
                 "store", "origin", "connect", "sysfs")
    for tool in tools:
        props = tool.input_schema.get("properties", {})
        for name, spec in props.items():
            assert not any(word in name.lower() for word in forbidden), (tool.name, name)
            assert spec.get("description"), (tool.name, name)
        assert "Use this when" in (tool.description or "")
        assert tool.annotations.open_world_hint is False
        if tool.name == "scope_capture":
            assert tool.annotations.read_only_hint is False
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.idempotent_hint is False
        else:
            assert tool.annotations.read_only_hint is True
    instr = oscilloagent_mcp.INSTRUCTIONS
    assert len(instr) <= 700
    first = instr[:512]
    assert "physical" in first.lower()
    assert "scope_info" in first and "scope_get_samples" in first
    assert "scope_measure" in first
    assert "uncalibrated" in first.lower()
    for phrase in ("report acquisition.summary to the user",
                   "never call a capture a new measurement unless new_measurement is true",
                   "a stored capture is never live"):
        assert phrase in first.lower(), phrase
        assert phrase in instr.lower(), phrase


# Snapshot of oscilloagent_mcp.py from 0.3.0 RC2, the last release before control tools.
SCHEMA_BASE = MCP_DIR / "tests" / "fixtures" / "scopelab_mcp_0_3_0.py"


def test_existing_tool_schemas_match_0_3_0(tmp_path):
    source = SCHEMA_BASE.read_text()
    old = importlib.util.module_from_spec(
        importlib.util.spec_from_loader("_old_oscilloagent_mcp", loader=None))
    old.__file__ = str(MCP_DIR / "oscilloagent_mcp.py")
    # The 0.3.0 snapshot imports the host module by its former name.
    sys.modules.setdefault("scopelab", sys.modules["oscilloagent"])
    exec(compile(source, str(MCP_DIR / "oscilloagent_mcp.py"), "exec"), old.__dict__)
    dummy = object()

    async def list_for(module):
        async with Client(module.build_server(dummy)) as client:
            return {t.name: t.model_dump() for t in (await client.list_tools()).tools}

    old_tools = asyncio.run(list_for(old))
    new_tools = asyncio.run(list_for(oscilloagent_mcp))
    assert set(old_tools) == {"scope_info", "scope_status", "scope_capture",
                              "scope_get_samples", "scope_measure"}
    assert set(new_tools) - set(old_tools) == {"scope_diagnostics"}
    for name, schema in old_tools.items():
        assert new_tools[name] == schema, name


# ---------------------------------------------------------------------------
# 2. info, status

def test_info_and_status(tmp_path):
    status_bytes = st.make_status(capture_state=2, run_hold=1, sync_mode=1,
                                  capture_id=0x1234)
    scope = make_scope(tmp_path, status_only_responder(status_bytes))
    res = call(scope, "scope_info")
    assert not res.is_error
    info = res.structured_content
    assert info["connected"] is True
    assert info["source"] == "test"
    assert info["device"]["app_signature"] == "0x11111111"
    assert info["device"]["lib_signature"] == "0x22222222"
    assert info["capabilities"]["samples_per_capture"] == 3072
    assert info["capabilities"]["adc_bits"] == 12
    assert info["capabilities"]["read_only"] is True
    assert any("uncalibrated" in x.lower() for x in info["limitations"])
    assert any("14 MHz" in x for x in info["limitations"])

    res = call(scope, "scope_status")
    assert not res.is_error
    status = res.structured_content
    expected = set(oscilloagent.parse_status(status_bytes).keys()) | {
        "time_base_label", "voltage_range_label", "read_at", "source"}
    assert set(status.keys()) == expected
    assert status["time_base_label"] == "1us/Div"
    assert status["voltage_range_label"] == "10mV/Div"
    assert status["source"] == "test"
    assert status["read_at"].endswith("Z")
    datetime.datetime.fromisoformat(status["read_at"].replace("Z", "+00:00"))
    assert status["run_hold_name"] == "hold"
    assert scope._test_transports[0].closed is True
    assert scope._test_transports[1].closed is True


def test_diagnostics_tool(tmp_path):
    raw0 = st.make_diag(episodes=1, outcome=3)
    raw1 = st.make_diag(episodes=2, outcome=0)
    info = oscilloagent.parse_info(st.make_info("0.3.1"))
    transports = []

    def responder(req, value, index, length):
        if req == 0x54 and value == 0 and length == 128 and index in (0, 1):
            return raw0 if index == 0 else raw1
        raise AssertionError((req, value, index, length))

    def connect(**kw):
        tr = st.FakeTransport(responder)
        transports.append(tr)
        return tr, info

    scope = oscilloagent_mcp.Scope(tmp_path / "store", connect=connect, origin="test",
                               lock_path=tmp_path / "test.lock")
    res = call(scope, "scope_diagnostics")
    assert not res.is_error, res.content
    answer = res.structured_content
    assert answer["supported"] is True
    assert answer["source"] == "test"
    assert answer["firmware_version"] == "0.3.1"
    assert answer["first"] == oscilloagent.parse_diag(raw0)
    assert answer["latest"] == oscilloagent.parse_diag(raw1)
    assert answer["read_at"].endswith("Z")
    assert "message" not in answer
    assert transports[0].closed is True
    assert transports[0].calls == [(0x54, 0, 0, 128), (0x54, 0, 1, 128)]


def test_diagnostics_tool_unsupported_firmware(tmp_path):
    def responder(req, value, index, length):
        assert req == 0x54 and value == 0 and length == 128
        raise oscilloagent.Stall()

    scope = make_scope(tmp_path, responder)
    res = call(scope, "scope_diagnostics")
    assert not res.is_error, res.content
    answer = res.structured_content
    assert answer["supported"] is False
    assert answer["first"] is None and answer["latest"] is None
    assert "not supported by firmware 0.2" in answer["message"]
    assert scope._test_transports[0].closed is True


@pytest.mark.parametrize("fw,old", [
    ("0.2.0", True), ("0.2", True), ("0.3.0", False), ("0.3", False),
    ("1.0", False), ("unknown", True), ("", True),
])
def test_info_limitations_by_firmware_version(tmp_path, fw, old):
    status_bytes = st.make_status(capture_state=2, capture_id=0x1234)
    info = make_info(fw)
    transports = []

    def connect(**kw):
        tr = st.FakeTransport(status_only_responder(status_bytes))
        transports.append(tr)
        return tr, info

    scope = oscilloagent_mcp.Scope(tmp_path / "store", connect=connect, origin="test",
                               lock_path=tmp_path / "test.lock")
    res = call(scope, "scope_info")
    assert not res.is_error
    lims = res.structured_content["limitations"]
    assert any("uncalibrated" in x.lower() for x in lims)
    assert any("857.143" in x for x in lims)
    assert any("ADC counts fall" in x for x in lims)
    has_old = any("14 MHz" in x or "Continuity at DMA" in x or "shifted waveform" in x
                  for x in lims)
    assert has_old is old


def test_capture_0_3_0_no_gaps_statistics_get_samples_measure(tmp_path):
    samples = [1000] * 10 + [3000] * 390 + [1000] * (3072 - 400)
    # Gap after physical 1023 would be chronological index 246 for first_index=777;
    # the only edge interval (10, 400) crosses it.
    scope, answer, hb, data, raw = capture_once(
        tmp_path, first_index=777, samples=samples, flags=0, adc1_cr2=0x2,
        rcc_cfgr=st.rcc_cfgr(adcpre=2), time_base_index=0,
        capture_id=0x00020020)
    cid = answer["capture_id"]
    assert answer["timing"]["adc_mode"] == "continuous"
    assert answer["timing"]["sample_period_ns"] == pytest.approx(
        14 / 12e6 * 1e9, rel=1e-6)
    assert answer["timing"]["adc_clock_hz"] == pytest.approx(12e6)
    cont = answer["continuity"]
    assert cont["verified"] is False
    assert cont["architecture"] == "circular_dma"
    assert cont["possible_gaps_after_index"] == []
    assert cont["lost_samples"] is None
    assert cont["clock_check"]["status"] == "not_measured"
    assert answer["clock_check_status"] == "not_measured"
    assert not any("Continuity" in w or "gap" in w.lower()
                   for w in answer["warnings"])
    ibe = answer["statistics"]["edges"]["interval_between_edges"]
    assert ibe is not None and ibe["min_samples"] == 390
    folder = tmp_path / "store" / cid
    doc = json.loads((folder / "capture.json").read_text())
    assert doc["continuity"]["possible_gaps_after_index"] == []
    assert doc["continuity"]["verified"] is False
    assert doc["timing"]["adc_mode"] == "continuous"

    doc_s = call(scope, "scope_get_samples",
                 {"capture_id": cid, "start": 0, "count": 3072}).structured_content
    assert doc_s["possible_gaps_after_index"] == []
    assert "not_measured" in doc_s["gap_note"]
    assert "not verified" in doc_s["gap_note"]
    assert "consecutive" not in doc_s["gap_note"]
    assert doc_s["clock_check_status"] == "not_measured"
    assert doc_s["adc"] == samples
    assert doc_s["time"]["sample_period_ns"] == pytest.approx(
        14 / 12e6 * 1e9, rel=1e-6)
    meas = call(scope, "scope_measure", {"capture_id": cid}).structured_content
    assert meas["possible_gaps_after_index"] == []
    assert meas["clock_check_status"] == "not_measured"
    assert meas["warnings"] == []


def test_clock_check_status_consistent_and_loss_in_mcp(tmp_path):
    _scope, answer, hb, data, raw = capture_once(
        tmp_path, capture_id=0x00020030, flags=0,
        clock_check=1, clock_excess=0)
    cid = answer["capture_id"]
    assert answer["continuity"]["clock_check"]["status"] == "consistent"
    assert answer["continuity"]["clock_check"]["resolution_samples"] == 0
    assert answer["continuity"]["verified"] is False
    assert "not yet confirmed on hardware" in answer["continuity"]["text"]
    reader = oscilloagent_mcp.Scope(tmp_path / "store", origin="test",
                                lock_path=tmp_path / "test.lock")
    doc_s = call(reader, "scope_get_samples",
                 {"capture_id": cid, "start": 0, "count": 10}).structured_content
    assert "consistent" in doc_s["gap_note"]
    assert "not verified" in doc_s["gap_note"]
    assert "consecutive" not in doc_s["gap_note"]
    meas = call(reader, "scope_measure", {"capture_id": cid}).structured_content
    assert meas["clock_check"]["status"] == "consistent"
    assert meas["warnings"] == []

    _scope2, answer2, _hb2, _d2, _r2 = capture_once(
        tmp_path / "loss", capture_id=0x00020031, flags=0,
        clock_check=1, clock_excess=2 * 84 + 5)
    cid2 = answer2["capture_id"]
    assert answer2["continuity"]["clock_check"]["status"] == "loss_detected"
    assert answer2["continuity"]["clock_check"]["missing_samples"] == 2
    warn = [w for w in answer2["warnings"] if "unreliable" in w]
    assert len(warn) == 1 and "2 missing samples" in warn[0]
    reader2 = oscilloagent_mcp.Scope(tmp_path / "loss" / "store", origin="test",
                                 lock_path=tmp_path / "test.lock")
    doc_s2 = call(reader2, "scope_get_samples",
                  {"capture_id": cid2, "start": 0, "count": 10}).structured_content
    assert "loss_detected" in doc_s2["gap_note"]
    assert "unreliable" in doc_s2["gap_note"]
    meas2 = call(reader2, "scope_measure", {"capture_id": cid2}).structured_content
    assert meas2["clock_check_status"] == "loss_detected"
    assert meas2["measurement_valid"] is False
    assert any("unreliable" in w for w in meas2["warnings"])
    assert any("not a valid measurement" in w for w in meas2["warnings"])
    assert len(meas2["warnings"]) == 2


def test_info_no_device(tmp_path):
    def bad_connect(**kw):
        raise oscilloagent.DeviceError("no OscilloAgent device found")

    scope = oscilloagent_mcp.Scope(tmp_path / "store", connect=bad_connect, origin="test",
                               lock_path=tmp_path / "test.lock")
    res = call(scope, "scope_info")
    err = error_payload(res)
    assert err["code"] == "DEVICE_NOT_FOUND"
    assert '"connected": true' not in res.content[0].text
    assert res.structured_content is None


# ---------------------------------------------------------------------------
# 3. capture

def test_capture_basic(tmp_path):
    hb, data, raw = st.make_capture(capture_id=0x00010001)
    status_bytes = st.make_status(capture_state=2, capture_id=0x00010001)
    scope = make_scope(tmp_path, st.good_responder(hb, data, status_bytes))
    res = call(scope, "scope_capture", {"note": "hello"})
    assert not res.is_error, res.content
    assert [b.type for b in res.content] == ["text", "image"]
    answer = res.structured_content
    assert json.loads(res.content[0].text) == answer
    cid = answer["capture_id"]
    assert oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(cid)
    assert answer["integrity"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert answer["integrity"]["data_crc_ok"] is True
    header_crc = struct.unpack_from("<I", hb, 124)[0]
    assert answer["integrity"]["header_crc32"] == f"0x{header_crc:08x}"
    assert answer["acquisition"]["source"] == "test"
    assert answer["acquisition"]["device_capture_id"] == 0x10001
    assert answer["acquisition"]["adc_cycle"] == "finished_before_request"
    assert answer["acquisition"]["new_adc_cycle"] is False
    assert answer["acquisition"]["usb_read_at"].endswith("Z")
    assert answer["acquisition"]["summary"].startswith(
        "NOT FROM THE PHYSICAL DEVICE (origin: test).")
    assert "finished before this request" in answer["acquisition"]["summary"]
    assert answer["samples"]["valid_count"] == 3072
    assert "scope_get_samples" in answer["samples"]["hint"]
    for key in ("trigger", "ranges", "timing", "calibration", "continuity",
                "flags", "statistics", "raw_settings", "warnings"):
        assert key in answer
    assert answer["raw_settings"]["capture_id"] == 0x10001
    for banned in ("adc", "time_us", "volts_est"):
        assert banned not in answer
    dump = res.content[0].text + json.dumps(answer)
    assert str(tmp_path) not in dump

    png = base64.b64decode(res.content[1].data)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert res.content[1].mime_type == "image/png"
    folder = tmp_path / "store" / cid
    assert (folder / "capture.bin").read_bytes() == raw
    oscilloagent.parse_header((folder / "capture.bin").read_bytes()[:128])
    assert (folder / "capture.png").read_bytes() == png
    assert (folder / "capture.json").exists()
    assert (folder / "capture.csv").exists()
    record = json.loads((folder / "record.json").read_text())
    assert record["id"] == cid
    assert record["origin"] == "test"
    assert record["sha256"] == answer["integrity"]["sha256"]
    assert record["note"] == "hello"
    assert record["acquisition"] == answer["acquisition"]
    assert stat.S_IMODE((tmp_path / "store").stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# 4. adc_cycle values, HOLD twice

@pytest.mark.parametrize("before_id,before_state,header_id,expected,new", [
    (0x10001, 1, 0x10002, "started_after_request", True),
    (0x10001, 1, 0x10001, "running_at_request", False),
    (0x10001, 2, 0x10001, "finished_before_request", False),
    (0x10002, 2, 0x10001, "unknown", False),
])
def test_adc_cycle_values(tmp_path, before_id, before_state, header_id, expected, new):
    hb, data, raw = st.make_capture(capture_id=header_id)
    status_bytes = st.make_status(capture_state=before_state, capture_id=before_id)
    scope = make_scope(tmp_path, st.good_responder(hb, data, status_bytes))
    res = call(scope, "scope_capture", {})
    assert not res.is_error, res.content
    acq = res.structured_content["acquisition"]
    assert acq["adc_cycle"] == expected
    assert acq["new_adc_cycle"] is new
    assert acq["summary"].startswith("NOT FROM THE PHYSICAL DEVICE (origin: test).")


def test_acquisition_summary_cases():
    make = oscilloagent_mcp.acquisition_summary
    assert make("started_after_request", 0, [], "physical_usb") == (
        "New ADC cycle that started after this request.")
    assert make("running_at_request", 0, [], "physical_usb") == (
        "The ADC cycle was already running when the request arrived.")
    assert make("finished_before_request", 1, [], "physical_usb") == (
        "Read from the physical device now, but the ADC cycle had finished before "
        "this request (device in HOLD): the signal may have changed since.")
    assert make("finished_before_request", 0, [], "physical_usb") == (
        "Read from the physical device now, but the ADC cycle had finished before "
        "this request: the signal may have changed since.")
    assert make("unknown", 0, [], "physical_usb") == (
        "Age of the ADC cycle is unknown.")
    assert make("started_after_request", 0, ["cap-1"], "physical_usb") == (
        "New ADC cycle that started after this request. "
        "Same ADC cycle as stored capture cap-1.")
    nonphysical = make("finished_before_request", 1, ["cap-1"], "test")
    assert nonphysical.startswith("NOT FROM THE PHYSICAL DEVICE (origin: test).")
    assert "device in HOLD" in nonphysical
    assert "Same ADC cycle as stored capture cap-1." in nonphysical


def test_capture_hold_twice_same_capture(tmp_path):
    hb, data, raw = st.make_capture(capture_id=0x00010001)
    status_bytes = st.make_status(capture_state=2, run_hold=1, capture_id=0x00010001)
    scope = make_scope(tmp_path, st.good_responder(hb, data, status_bytes))
    r1 = call(scope, "scope_capture", {})
    r2 = call(scope, "scope_capture", {})
    assert not r1.is_error and not r2.is_error
    a1, a2 = r1.structured_content, r2.structured_content
    id1, id2 = a1["capture_id"], a2["capture_id"]
    assert id1 != id2
    assert a1["acquisition"]["same_device_capture_as"] == []
    assert a2["acquisition"]["same_device_capture_as"] == [id1]
    assert a2["acquisition"]["new_adc_cycle"] is False
    assert f"Same ADC cycle as stored capture {id1}." in a2["acquisition"]["summary"]
    assert "Same ADC cycle as stored capture" not in a1["acquisition"]["summary"]
    assert a2["acquisition"]["summary"].startswith(
        "NOT FROM THE PHYSICAL DEVICE (origin: test).")
    assert a1["acquisition"]["device_status_before"]["run_hold_name"] == "hold"
    assert a1["acquisition"]["adc_cycle"] == "finished_before_request"
    assert (tmp_path / "store" / id1).is_dir()
    assert (tmp_path / "store" / id2).is_dir()


# ---------------------------------------------------------------------------
# 5. cycle="new"

def cycling_responder(old_capture, new_captures, before_id, status_kwargs=None):
    old_hb, old_data = old_capture
    state = {"reads": 0, "cur": None}
    kwargs = {"capture_state": 2, "run_hold": 0, "capture_id": before_id}
    if status_kwargs:
        kwargs.update(status_kwargs)

    def responder(req, value, index, length):
        if req == oscilloagent.STATUS_REQUEST:
            return st.make_status(**kwargs)
        if req == oscilloagent.CAPTURE_REQUEST:
            if value == 0 and index == 0:
                state["reads"] += 1
                if state["reads"] == 1 or not new_captures:
                    hb, data = old_hb, old_data
                else:
                    hb, data = new_captures[min(state["reads"] - 2, len(new_captures) - 1)]
                state["cur"] = (hb, data)
                return hb
            hb, data = state["cur"]
            id16 = struct.unpack_from("<I", hb, 8)[0] & 0xFFFF
            if value == id16 and index == 0:
                return hb
            if value == id16 and 1 <= index <= 6:
                return data[(index - 1) * 1024:index * 1024]
        raise AssertionError(f"unexpected request {req:#x} {value} {index}")

    return state, responder


def test_cycle_new_waits_for_newer_id(tmp_path):
    old_hb, old_data, _ = st.make_capture(capture_id=0x10001)
    new_hb, new_data, _ = st.make_capture(capture_id=0x10002)
    state, responder = cycling_responder(
        (old_hb, old_data), [(new_hb, new_data)], before_id=0x10001)
    clock = FakeClock()
    scope = make_scope(tmp_path, responder, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 10})
    assert not res.is_error, res.content
    answer = res.structured_content
    assert answer["acquisition"]["device_capture_id"] == 0x10002
    assert answer["acquisition"]["adc_cycle"] == "started_after_request"
    assert answer["acquisition"]["new_adc_cycle"] is True
    assert state["reads"] == 2
    assert any(abs(s - 1.2) < 1e-9 for s in clock.sleeps)
    assert len([p for p in (tmp_path / "store").iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)]) == 1


def test_cycle_new_timeout_not_ready(tmp_path):
    old_hb, old_data, _ = st.make_capture(capture_id=0x10001)
    _state, responder = cycling_responder((old_hb, old_data), [], before_id=0x10001)
    clock = FakeClock()
    scope = make_scope(tmp_path, responder, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 1})
    err = error_payload(res)
    assert err["code"] == "NOT_READY"
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []


def test_cycle_new_hold_refused_without_get_capture(tmp_path):
    status_bytes = st.make_status(capture_state=2, run_hold=1, capture_id=0x10001)
    scope = make_scope(tmp_path, status_only_responder(status_bytes))
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 5})
    err = error_payload(res)
    assert err["code"] == "DEVICE_IN_HOLD"
    assert "Play/Pause" in err["hint"] or "HOLD" in err["message"]
    for tr in scope._test_transports:
        assert not any(c[0] == oscilloagent.CAPTURE_REQUEST for c in tr.calls)


@pytest.mark.parametrize("scan_mode,sync_mode", [(2, 1), (2, 2)])
def test_cycle_new_armed_same_id_triggered_after_request(tmp_path, scan_mode, sync_mode):
    hb, data, _ = st.make_capture(capture_id=0x10001)
    status_kwargs = {"capture_state": 1, "scan_mode": scan_mode,
                     "sync_mode": sync_mode}
    state, responder = cycling_responder(
        (hb, data), [], before_id=0x10001, status_kwargs=status_kwargs)
    clock = FakeClock()
    scope = make_scope(tmp_path, responder, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 10})
    assert not res.is_error, res.content
    acq = res.structured_content["acquisition"]
    assert acq["device_capture_id"] == 0x10001
    assert acq["adc_cycle"] == "triggered_after_request"
    assert acq["new_measurement"] is True
    assert acq["new_adc_cycle"] is False
    assert ("New measurement: the trigger came after this request. The ADC was "
            "already sampling and waiting for it, so samples before the trigger "
            "may be older than the request.") in acq["summary"]
    assert state["reads"] == 1


def test_cycle_new_auto_same_id_waits_for_newer(tmp_path):
    old_hb, old_data, _ = st.make_capture(capture_id=0x10001)
    new_hb, new_data, _ = st.make_capture(capture_id=0x10002)
    status_kwargs = {"capture_state": 1, "sync_mode": 0}
    state, responder = cycling_responder(
        (old_hb, old_data), [(new_hb, new_data)], before_id=0x10001,
        status_kwargs=status_kwargs)
    clock = FakeClock()
    scope = make_scope(tmp_path, responder, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 10})
    assert not res.is_error, res.content
    acq = res.structured_content["acquisition"]
    assert acq["device_capture_id"] == 0x10002
    assert acq["adc_cycle"] == "started_after_request"
    assert acq["new_measurement"] is True
    assert acq["new_adc_cycle"] is True
    assert state["reads"] == 2


def test_cycle_new_not_armed_scan_mode_3_rejected(tmp_path):
    hb, data, _ = st.make_capture(capture_id=0x10001)
    status_kwargs = {"capture_state": 1, "scan_mode": 3, "sync_mode": 1}
    state, responder = cycling_responder(
        (hb, data), [], before_id=0x10001, status_kwargs=status_kwargs)
    clock = FakeClock()
    scope = make_scope(tmp_path, responder, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 1})
    err = error_payload(res)
    assert err["code"] == "NOT_READY"
    assert state["reads"] >= 1
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []


def test_cycle_new_ready_state_same_id_rejected(tmp_path):
    hb, data, _ = st.make_capture(capture_id=0x10001)
    status_kwargs = {"capture_state": 2, "scan_mode": 2, "sync_mode": 1}
    state, responder = cycling_responder(
        (hb, data), [], before_id=0x10001, status_kwargs=status_kwargs)
    clock = FakeClock()
    scope = make_scope(tmp_path, responder, clock=clock, sleep=clock.sleep)
    res = call(scope, "scope_capture", {"cycle": "new", "timeout_s": 1})
    err = error_payload(res)
    assert err["code"] == "NOT_READY"
    assert state["reads"] >= 1


# ---------------------------------------------------------------------------
# 6. device disappears / unplug in the middle

def test_capture_no_fallback_to_stored(tmp_path):
    hb, data, raw = st.make_capture(capture_id=0x10001)
    status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
    responder = st.good_responder(hb, data, status_bytes)
    info = make_info()
    state = {"calls": 0}

    def connect(**kw):
        state["calls"] += 1
        if state["calls"] == 1:
            return st.FakeTransport(responder), info
        raise oscilloagent.DeviceError("no OscilloAgent device found")

    scope = oscilloagent_mcp.Scope(tmp_path / "store", connect=connect, origin="test",
                               lock_path=tmp_path / "test.lock")
    r1 = call(scope, "scope_capture", {})
    assert not r1.is_error
    r2 = call(scope, "scope_capture", {})
    err = error_payload(r2)
    assert err["code"] == "DEVICE_NOT_FOUND"
    dirs = [p for p in (tmp_path / "store").iterdir()
            if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)]
    assert len(dirs) == 1


def test_unplug_in_the_middle(tmp_path):
    hb, data, raw = st.make_capture(capture_id=0x10001)
    status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
    info = make_info()
    state = {"fail": True}
    transports = []

    def responder(req, value, index, length):
        if req == oscilloagent.STATUS_REQUEST:
            return status_bytes
        if req == oscilloagent.CAPTURE_REQUEST:
            if state["fail"] and index >= 1:
                state["fail"] = False
                raise oscilloagent.TransportError("USB device disconnected during control transfer")
            id16 = struct.unpack_from("<I", hb, 8)[0] & 0xFFFF
            if value == 0 and index == 0:
                return hb
            if value == id16 and index == 0:
                return hb
            if value == id16 and 1 <= index <= 6:
                return data[(index - 1) * 1024:index * 1024]
        raise AssertionError(f"unexpected request {req:#x} {value} {index}")

    def connect(**kw):
        tr = st.FakeTransport(responder)
        transports.append(tr)
        return tr, info

    scope = oscilloagent_mcp.Scope(tmp_path / "store", connect=connect, origin="test",
                               lock_path=tmp_path / "test.lock")
    r1 = call(scope, "scope_capture", {})
    err = error_payload(r1)
    assert err["code"] == "USB_DISCONNECTED_OR_TIMEOUT"
    store = tmp_path / "store"
    if store.exists():
        assert [p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)] == []
    assert transports[0].closed is True
    r2 = call(scope, "scope_capture", {})
    assert not r2.is_error, r2.content
    assert len([p for p in store.iterdir()
                if oscilloagent_mcp.CAPTURE_ID_RE.fullmatch(p.name)]) == 1


# ---------------------------------------------------------------------------
# 7. get_samples

def test_get_samples_all_chunks_independent_decoding(tmp_path):
    samples = [((i * 13 + 500) % 4096) for i in range(3072)]
    _scope, answer, hb, data, raw = capture_once(
        tmp_path, samples=samples, first_index=250, trigger_index=777,
        capture_id=0x00020001)
    cid = answer["capture_id"]
    buf = struct.unpack("<3072H", data)
    expected = [buf[(250 + i) % 3072] for i in range(3072)]
    assert expected == samples
    scope = oscilloagent_mcp.Scope(tmp_path / "store", origin="test",
                               lock_path=tmp_path / "test.lock")

    # Full chunk gap marks: physical 1023, 2047, 3071 -> chronological 773, 1797, 2821
    full = call(scope, "scope_get_samples",
                {"capture_id": cid, "start": 0, "count": 3072})
    assert not full.is_error
    doc = full.structured_content
    assert doc["possible_gaps_after_index"] == [773, 1797, 2821]
    assert doc["source"] == "stored_capture"
    assert doc["original_source"] == "test"
    assert doc["new_measurement"] is False
    assert doc["decimated"] is False and doc["interpolated"] is False
    assert doc["volts_calibrated"] is False
    assert doc["device_capture_id"] == 0x20001
    assert doc["total_valid"] == 3072
    assert doc["time"]["unit"] == "us" and doc["time"]["zero"] == "trigger"
    assert doc["time"]["nominal"] is True
    period_ns = doc["time"]["sample_period_ns"]
    assert period_ns is not None
    assert doc["adc"] == expected
    assert len(doc["time_us"]) == 3072 and len(doc["volts_est"]) == 3072
    for i in (0, 1, 777, 3071):
        assert doc["time_us"][i] == round((i - 777) * period_ns / 1000.0, 6)
        adc_val = expected[i]
        y = 2956 * (2048.0 - adc_val) / 4096.0 + 120.0
        expected_v = (y - 128) * 400 / 1e6
        assert doc["volts_est"][i] == round(expected_v, 6)

    collected = []
    start = 0
    while start is not None:
        res = call(scope, "scope_get_samples",
                   {"capture_id": cid, "start": start, "count": 512,
                    "columns": ["adc"]})
        assert not res.is_error
        chunk = res.structured_content
        assert chunk["columns"] if "columns" in chunk else True
        assert chunk["start"] == start
        assert chunk["count"] == len(chunk["adc"])
        collected.extend(chunk["adc"])
        start = chunk["next_start"]
    assert collected == expected

    # gap just before start is included; farther gap excluded
    res = call(scope, "scope_get_samples",
               {"capture_id": cid, "start": 774, "count": 10, "columns": ["adc"]})
    assert res.structured_content["possible_gaps_after_index"] == [773]
    res = call(scope, "scope_get_samples",
               {"capture_id": cid, "start": 775, "count": 10, "columns": ["adc"]})
    assert res.structured_content["possible_gaps_after_index"] == []

    # end of range
    last = call(scope, "scope_get_samples",
                {"capture_id": cid, "start": 3070, "count": 512, "columns": ["adc"]})
    assert last.structured_content["count"] == 2
    assert last.structured_content["next_start"] is None
    err = error_payload(call(scope, "scope_get_samples",
                             {"capture_id": cid, "start": 3072}))
    assert err["code"] == "INVALID_RANGE"


def test_get_samples_partial_and_columns(tmp_path):
    samples = [(i * 3 + 100) % 4000 for i in range(2048)]
    _scope, answer, hb, data, raw = capture_once(
        tmp_path, valid=2048, first_index=100, trigger_index=50,
        samples=samples, capture_id=0x00020002)
    cid = answer["capture_id"]
    buf = struct.unpack("<3072H", data)
    expected = [buf[(100 + i) % 3072] for i in range(2048)]
    scope = oscilloagent_mcp.Scope(tmp_path / "store", origin="test",
                               lock_path=tmp_path / "test.lock")

    doc = call(scope, "scope_get_samples",
               {"capture_id": cid, "start": 2000, "count": 512}).structured_content
    assert doc["total_valid"] == 2048
    assert doc["count"] == 48
    assert doc["next_start"] is None
    assert doc["adc"] == expected[2000:2048]
    err = error_payload(call(scope, "scope_get_samples",
                             {"capture_id": cid, "start": 2048}))
    assert err["code"] == "INVALID_RANGE"

    cols = call(scope, "scope_get_samples",
                {"capture_id": cid, "start": 10, "count": 5,
                 "columns": ["adc", "volts_est"]}).structured_content
    assert "time_us" not in cols
    assert len(cols["adc"]) == len(cols["volts_est"]) == 5
    assert cols["adc"] == expected[10:15]
    only_time = call(scope, "scope_get_samples",
                     {"capture_id": cid, "start": 0, "count": 5,
                      "columns": ["time_us"]}).structured_content
    assert "adc" not in only_time and "volts_est" not in only_time
    assert len(only_time["time_us"]) == 5

    # unknown sample period -> null time column with reason
    _s2, answer2, _hb2, _d2, _r2 = capture_once(
        tmp_path / "slow", capture_id=0x00020003, rcc_cfgr=0)
    cid2 = answer2["capture_id"]
    scope2 = oscilloagent_mcp.Scope(tmp_path / "slow" / "store", origin="test",
                                lock_path=tmp_path / "test.lock")
    slow = call(scope2, "scope_get_samples",
                {"capture_id": cid2, "start": 0, "count": 5,
                 "columns": ["adc", "time_us"]}).structured_content
    assert slow["time"]["sample_period_ns"] is None
    assert slow["time_us"] is None
    assert slow["time_us_reason"]


def test_scope_measure_stored_capture(tmp_path):
    _scope, answer, hb, data, raw = capture_once(
        tmp_path, capture_id=0x00020010)
    cid = answer["capture_id"]

    def no_connect(**kw):
        raise AssertionError("connect must not be called")

    reader = oscilloagent_mcp.Scope(tmp_path / "store", connect=no_connect, origin="test",
                                lock_path=tmp_path / "test.lock")
    res = call(reader, "scope_measure", {"capture_id": cid})
    assert not res.is_error, res.content
    doc = res.structured_content
    assert doc["capture_id"] == cid
    assert doc["source"] == "stored_capture"
    assert doc["data_crc32"] == answer["integrity"]["data_crc32"]
    assert doc["new_measurement"] is False
    assert doc["volts_calibrated"] is False
    assert "result" in doc
    with_baud = call(reader, "scope_measure", {"capture_id": cid, "baud": 115200})
    assert not with_baud.is_error, with_baud.content
    assert "result" in with_baud.structured_content

    err = error_payload(call(reader, "scope_measure",
                             {"capture_id": "20260101T000000Z-deadbeef"}))
    assert err["code"] == "CAPTURE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 8. bad IDs, symlink, corrupt bytes

def test_bad_ids_symlink_and_corruption(tmp_path):
    scope, answer, hb, data, raw = capture_once(tmp_path)
    cid = answer["capture_id"]
    for bad in ("../x", str(tmp_path / "store" / cid), "/etc/passwd",
                cid + "x"):
        err = error_payload(call(scope, "scope_get_samples", {"capture_id": bad}))
        assert err["code"] == "CAPTURE_NOT_FOUND", bad
    link_name = "20260101T000000Z-deadbeef"
    os.symlink(tmp_path / "store" / cid, tmp_path / "store" / link_name)
    err = error_payload(call(scope, "scope_get_samples", {"capture_id": link_name}))
    assert err["code"] == "CAPTURE_NOT_FOUND"
    bin_path = tmp_path / "store" / cid / "capture.bin"
    damaged = bytearray(bin_path.read_bytes())
    damaged[200] ^= 0x01
    bin_path.write_bytes(bytes(damaged))
    err = error_payload(call(scope, "scope_get_samples", {"capture_id": cid}))
    assert err["code"] == "STORED_CAPTURE_CORRUPT"


# ---------------------------------------------------------------------------
# 9. serialisation

def test_parallel_calls_do_not_overlap(tmp_path):
    status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def responder(req, value, index, length):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return status_bytes

    scope = make_scope(tmp_path, responder)

    async def go():
        async with Client(oscilloagent_mcp.build_server(scope)) as client:
            return await asyncio.gather(*[
                client.call_tool("scope_status", {}) for _ in range(3)])

    results = asyncio.run(go())
    assert all(not r.is_error for r in results)
    assert state["max"] == 1
    assert len(scope._test_transports) == 3
    assert all(tr.closed for tr in scope._test_transports)


def test_lock_path_independent_of_env_and_store(tmp_path, monkeypatch):
    paths = []
    for env_value in (None, str(tmp_path / "other-runtime")):
        if env_value is None:
            monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        else:
            monkeypatch.setenv("XDG_RUNTIME_DIR", env_value)
        for store in (tmp_path / "store-a", tmp_path / "store-b"):
            scope = oscilloagent_mcp.Scope(store, connect=lambda: None, origin="test")
            paths.append(scope._lock_path())
    assert len(set(paths)) == 1
    path = paths[0]
    assert path.name == ".scopelab-mcp.lock"
    uid = os.getuid()
    runtime = Path(f"/run/user/{uid}")
    if runtime.is_dir() and runtime.stat().st_uid == uid:
        assert path == runtime / ".scopelab-mcp.lock"
    else:
        import pwd
        assert path == Path(pwd.getpwuid(uid).pw_dir) / ".scopelab-mcp.lock"


def test_cross_process_busy_reduced_env_different_stores(tmp_path, monkeypatch):
    lock_path = tmp_path / ".scopelab-mcp.lock"
    holder = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import oscilloagent_mcp, oscilloagent\n"
        "from pathlib import Path\n"
        "oscilloagent.default_lock_path = lambda: Path(sys.argv[2])\n"
        "def fake_connect(**kw): raise AssertionError('no device')\n"
        "scope = oscilloagent_mcp.Scope(sys.argv[3], connect=fake_connect, origin='test')\n"
        "with scope._locks():\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    env = {"HOME": os.environ.get("HOME", str(tmp_path)),
           "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    proc = subprocess.Popen(
        [sys.executable, "-c", holder, str(MCP_DIR), str(lock_path),
         str(tmp_path / "store-a")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env)
    try:
        assert proc.stdout.readline().strip() == "locked", proc.stderr.read()
        monkeypatch.setattr(oscilloagent, "default_lock_path", lambda: lock_path)
        status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
        scope = make_scope(tmp_path / "b", status_only_responder(status_bytes),
                           lock_path=None, busy_timeout=0.1)
        res = call(scope, "scope_status")
        err = error_payload(res)
        assert err["code"] == "BUSY"
        assert scope._test_transports == []
        assert lock_path.exists()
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


def test_flock_busy(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    lock_path = tmp_path / ".scopelab-mcp.lock"
    script = ("import fcntl,sys\n"
              "f=open(sys.argv[1],'a+')\n"
              "fcntl.flock(f, fcntl.LOCK_EX)\n"
              "print('locked', flush=True)\n"
              "sys.stdin.read()\n")
    proc = subprocess.Popen([sys.executable, "-c", script, str(lock_path)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
        scope = make_scope(tmp_path, status_only_responder(status_bytes),
                           lock_path=lock_path, busy_timeout=0.1)
        start = time.monotonic()
        res = call(scope, "scope_status")
        elapsed = time.monotonic() - start
        err = error_payload(res)
        assert err["code"] == "BUSY"
        assert elapsed < 2.0
        assert scope._test_transports == []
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


def test_mcp_blocked_by_cli_lock(tmp_path):
    lock_path = tmp_path / ".scopelab-mcp.lock"
    holder = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import oscilloagent\n"
        "from pathlib import Path\n"
        "oscilloagent.default_lock_path = lambda: Path(sys.argv[2])\n"
        "class T:\n"
        "    def close(self): pass\n"
        "def fake_connect(**kw):\n"
        "    print('opened', flush=True)\n"
        "    sys.stdin.read()\n"
        "    return T(), oscilloagent.parse_info(b'SCLP' + bytes(60))\n"
        "oscilloagent.connect_device = fake_connect\n"
        "sys.exit(oscilloagent.main(['info']))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", holder, str(HOST_DIR), str(lock_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)
    try:
        assert proc.stdout.readline().strip() == "opened", proc.stderr.read()
        status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
        scope = make_scope(tmp_path / "mcp", status_only_responder(status_bytes),
                           lock_path=lock_path, busy_timeout=0.1)
        res = call(scope, "scope_status")
        err = error_payload(res)
        assert err["code"] == "BUSY"
        assert scope._test_transports == []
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


# ---------------------------------------------------------------------------
# 10. statistics

def test_statistics_edges_direction_gaps_flat():
    header = oscilloagent.parse_header(st.make_header())
    timing = {"sample_period_ns": 1000.0}
    adc = [3000] * 10 + [1000] * 10 + [3000] * 10 + [1000] * 10
    stats = oscilloagent_mcp.compute_statistics(header, adc, timing, [])
    edges = stats["edges"]
    assert edges is not None
    assert edges["voltage_rising_count"] == 2   # counts fall => voltage rises
    assert edges["voltage_falling_count"] == 1  # counts rise => voltage falls
    assert edges["first_edges"] == [[10, "rising"], [20, "falling"], [30, "rising"]]
    assert edges["edges_truncated"] is False
    assert "voltage_rising" not in edges and "voltage_falling" not in edges
    assert edges["low_counts"] == 1500.0
    assert edges["high_counts"] == 2500.0
    ibe = edges["interval_between_edges"]
    assert ibe["min_samples"] == 10 and ibe["median_samples"] == 10
    assert ibe["min_us"] == 10.0 and ibe["median_us"] == 10.0
    assert stats["adc_min"] == 1000 and stats["adc_max"] == 3000
    assert stats["adc_median"] == 2000.0
    assert stats["count_at_0"] == 0 and stats["count_at_4095"] == 0

    # interval 10 -> 20 crosses gap after 15 and is excluded
    stats2 = oscilloagent_mcp.compute_statistics(header, adc, timing, [15])
    assert stats2["edges"]["interval_between_edges"]["min_samples"] == 10
    assert stats2["edges"]["voltage_rising_count"] == 2
    # gap after 5 is before the first edge: no interval crosses it
    stats3 = oscilloagent_mcp.compute_statistics(header, adc, timing, [5])
    assert stats3["edges"]["interval_between_edges"]["min_samples"] == 10
    # gaps blocking both intervals -> null
    stats4 = oscilloagent_mcp.compute_statistics(header, adc, timing, [15, 25])
    assert stats4["edges"]["interval_between_edges"] is None
    # no period -> us fields null
    stats5 = oscilloagent_mcp.compute_statistics(header, adc, {"sample_period_ns": None}, [])
    assert stats5["edges"]["interval_between_edges"]["min_us"] is None

    flat = oscilloagent_mcp.compute_statistics(header, [2048] * 100, timing, [])
    assert flat["edges"] is None
    assert flat["edges_reason"]
    clip = oscilloagent_mcp.compute_statistics(header, [0] * 5 + [4095] * 5, timing, [])
    assert clip["count_at_0"] == 5 and clip["count_at_4095"] == 5
    assert clip["edges"]["voltage_falling_count"] == 1
    assert clip["edges"]["first_edges"] == [[5, "falling"]]


def test_statistics_more_than_100_edges():
    header = oscilloagent.parse_header(st.make_header())
    timing = {"sample_period_ns": 1000.0}
    adc = [3000, 1000] * 200
    stats = oscilloagent_mcp.compute_statistics(header, adc, timing, [])
    edges = stats["edges"]
    assert edges["voltage_rising_count"] == 200
    assert edges["voltage_falling_count"] == 199
    assert len(edges["first_edges"]) == 100
    assert edges["first_edges"][:2] == [[1, "rising"], [2, "falling"]]
    assert edges["first_edges"][-1] == [100, "falling"]
    assert edges["edges_truncated"] is True
    # intervals still use all 398 edges
    ibe = edges["interval_between_edges"]
    assert ibe["min_samples"] == 1 and ibe["median_samples"] == 1
    assert ibe["min_us"] == 1.0 and ibe["median_us"] == 1.0


# ---------------------------------------------------------------------------
# 11. subprocess transports

def _subprocess_env():
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def test_stdio_subprocess_only_jsonrpc(tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-B", str(SCRIPT), "--store", str(tmp_path / "store")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=_subprocess_env())
    try:
        init = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        proc.stdin.write(json.dumps(init) + "\n")
        proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()
        lines = []
        deadline = time.time() + 15
        while time.time() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            lines.append(line)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 2:
                break
        assert lines
        messages = []
        for line in lines:
            assert line.strip()
            msg = json.loads(line)
            assert msg.get("jsonrpc") == "2.0"
            messages.append(msg)
        init_resp = next(m for m in messages if m.get("id") == 1)
        assert "OscilloAgent" in init_resp["result"]["instructions"][:512]
        tools_resp = next(m for m in messages if m.get("id") == 2)
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert names == TOOL_NAMES
        proc.stdin.close()
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_http_subprocess_and_host_checks(tmp_path):
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-B", str(SCRIPT), "--transport", "http",
         "--host", "127.0.0.1", "--port", str(port),
         "--store", str(tmp_path / "store")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=_subprocess_env())
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError(proc.stderr.read())
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError("HTTP server did not start")

        async def go():
            async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                return await client.list_tools()
        tools = asyncio.run(go()).tools
        assert {t.name for t in tools} == TOOL_NAMES

        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

        def post(host, origin=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/mcp", skip_host=True)
            conn.putheader("Host", host)
            if origin is not None:
                conn.putheader("Origin", origin)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Accept", "application/json, text/event-stream")
            conn.putheader("Content-Length", str(len(body.encode())))
            conn.endheaders()
            conn.send(body.encode())
            resp = conn.getresponse()
            resp.read()
            status = resp.status
            conn.close()
            return status

        assert post("evil.example") == 421
        assert post(f"127.0.0.1:{port}", origin="http://evil.example") == 403
        assert post(f"127.0.0.1:{port}") == 200
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def test_host_0_0_0_0_refused(tmp_path):
    res = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--transport", "http",
         "--host", "0.0.0.0", "--port", "0", "--store", str(tmp_path / "store")],
        capture_output=True, text=True, timeout=10, env=_subprocess_env())
    assert res.returncode != 0
    assert "authentication" in res.stderr.lower()
    assert "OpenAI tunnel" in res.stderr


# ---------------------------------------------------------------------------
# 12. render failure

@pytest.mark.parametrize("exc_type", [ImportError, RuntimeError])
def test_render_failure_still_saves(tmp_path, monkeypatch, exc_type):
    hb, data, raw = st.make_capture(capture_id=0x10001)
    status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
    scope = make_scope(tmp_path, st.good_responder(hb, data, status_bytes))

    def boom(*args, **kwargs):
        raise exc_type("render failed")

    monkeypatch.setattr(oscilloagent, "save_png", boom)
    res = call(scope, "scope_capture", {})
    assert not res.is_error, res.content
    answer = res.structured_content
    cid = answer["capture_id"]
    assert [b.type for b in res.content] == ["text"]
    folder = tmp_path / "store" / cid
    assert (folder / "capture.bin").read_bytes() == raw
    doc = json.loads((folder / "capture.json").read_text())
    assert doc["files"]["png"] is None
    assert (folder / "capture.csv").exists()
    assert not (folder / "capture.png").exists()
    assert (folder / "record.json").exists()
    png_warnings = [w for w in answer["warnings"] if "without an image" in w]
    assert len(png_warnings) == 1
    assert json.loads(res.content[0].text)["warnings"] == answer["warnings"]


def test_png_read_oserror_still_returns_capture(tmp_path, monkeypatch):
    hb, data, raw = st.make_capture(capture_id=0x10001)
    status_bytes = st.make_status(capture_state=2, capture_id=0x10001)
    scope = make_scope(tmp_path, st.good_responder(hb, data, status_bytes))
    original = Path.read_bytes

    def flaky(self):
        if self.name == "capture.png":
            raise OSError("cannot read png")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    res = call(scope, "scope_capture", {})
    assert not res.is_error, res.content
    answer = res.structured_content
    cid = answer["capture_id"]
    assert [b.type for b in res.content] == ["text"]
    folder = tmp_path / "store" / cid
    assert (folder / "capture.png").exists()
    assert (folder / "capture.bin").read_bytes() == raw
    assert (folder / "record.json").exists()
    png_warnings = [w for w in answer["warnings"] if "without an image" in w]
    assert len(png_warnings) == 1
    assert json.loads(res.content[0].text) == answer


# ---------------------------------------------------------------------------
# 13. root refused

def test_root_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(oscilloagent_mcp.os, "geteuid", lambda: 0)
    rc = oscilloagent_mcp.main(["--store", str(tmp_path / "store")])
    assert rc != 0
    captured = capsys.readouterr()
    assert "root" in captured.err.lower()


def test_os_error_inside_session_is_not_a_store_error(tmp_path):
    scope = oscilloagent_mcp.Scope(tmp_path / "store", connect=lambda: None, origin="test",
                          lock_path=tmp_path / "lock")
    with pytest.raises(OSError, match="inside"):
        with scope._locks():
            raise OSError("inside")
    with scope._locks():   # released again
        pass
