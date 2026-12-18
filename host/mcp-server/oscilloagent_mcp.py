#!/usr/bin/env python3
"""Minimal MCP server for the physical OscilloAgent DSO201 oscilloscope."""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import oscilloagent  # noqa: E402
from scope_analysis import measure  # noqa: E402

SERVER_VERSION = "0.4.1"
CAPTURE_ID_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")
MAX_CAPTURES = 2000
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "::1")
_DEFAULT = object()
PNG_WARNING = "PNG rendering failed; the capture was saved without an image."
INSTRUCTIONS = (
    "OscilloAgent MCP server for a physical DSO201 over USB, read-only. "
    "Tools: scope_info, scope_status, scope_capture (USB snapshot+PNG; "
    "cycle='new' waits for a newer/triggered ADC cycle), scope_get_samples "
    "(stored ADC/time/uncalibrated volts), scope_measure (measurements, UART). "
    "A capture is a measurement only when measurement_valid is true. Report "
    "acquisition.summary to the user. Never call a capture a new measurement "
    "unless new_measurement is true. A stored capture is never live. USB "
    "snapshots may repeat the same ADC cycle. Voltages are uncalibrated; "
    "circular DMA does not prove continuity (see continuity.clock_check). "
    "Settings are read-only: set them on the device.")
CAPABILITIES = {"samples_per_capture": 3072, "adc_bits": 12, "read_only": True,
                "settings_change_over_mcp": False,
                "settings_note": "Settings cannot be changed over MCP; set them on the device."}
CONTROL_CAPABILITIES = {
    "samples_per_capture": 3072, "adc_bits": 12, "read_only": False,
    "settings_change_over_mcp": True,
    "settings_note": ("Settings can be read and changed over MCP when the server "
                      "runs with --control; firmware 0.4.0 or later is required."),
}
CONTROL_INSTRUCTIONS = (
    "OscilloAgent MCP server for a physical DSO201 over USB, control mode ON "
    "(--control): scope_get_settings, scope_set_settings and scope_arm change "
    "settings with verified read-back. Use scope_info, scope_status, "
    "scope_capture (pass since_capture_id and expected_revision from settings; "
    "cycle='new' waits for a newer ADC cycle), scope_get_samples, scope_measure. "
    "Report acquisition.summary; a capture is a measurement only when "
    "measurement_valid is true, and never a new measurement unless "
    "new_measurement is true. A stored capture is never live; voltages are "
    "uncalibrated estimates. Before choosing a range check input_window_v: the "
    "window is at the input connector, x10 does not attenuate, and beyond it "
    "the amplifier drives the ADC pin out of range and can overload it. For an "
    "unknown signal start with x1 10V/Div and go to a more sensitive range only "
    "when the measured peaks fit its window; if they do not, say that an external "
    "attenuator is needed. Read scope_info limitations: offsets and edge overshoot "
    "on the x1 2-10 V/div and x10 ranges were measured on this device.")
LIMITATIONS_0_2 = [
    "Voltage values are uncalibrated estimates.",
    "Continuity at DMA segment borders (1023, 2047, 3071) is not verified.",
    "ADC clock is 18 MHz, above the 14 MHz limit.",
    "Sampling rate is the same 857.143 kS/s on 1-20 us/div.",
    "On fast time bases the screen can show a shifted waveform while raw data are right.",
    "ADC counts fall when the input voltage rises."]
LIMITATIONS_0_3 = [
    "Voltage values are uncalibrated estimates.",
    "Continuity is not verified; circular DMA does not prove no sample was lost.",
    "The CPU clock check method is not yet confirmed on hardware.",
    "Sampling rate is the same 857.143 kS/s on 1-20 us/div.",
    "ADC counts fall when the input voltage rises."]
LIMITATIONS_0_4 = LIMITATIONS_0_3 + [
    "Measured on this device (0/5 V square wave): x1 0.5 and 1 V/div read within 0.1 V. "
    "x1 2-10 V/div and x10 20-100 V/div read about 0.3-0.6 V high at the connector and "
    "about 5 % high in amplitude.",
    "x1 2-10 V/div show an overshoot of about 2-3 V on fast edges that is not in the "
    "signal; a trigger level near the top of the signal can fire on it. Peaks and "
    "edges on these ranges are not trustworthy; prefer 0.5 or 1 V/div when the signal "
    "fits their input window.",
    "Stored captures are limited to 2000; STORE_FULL means old captures must be archived."]
LIMITATIONS = LIMITATIONS_0_2


def _firmware_at_least(version: Any, target: tuple[int, int, int] = (0, 3, 0)) -> bool:
    if not isinstance(version, str):
        return False
    m = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?", version.strip())
    if not m:
        return False
    parts = tuple(int(x or 0) for x in m.groups())
    return parts >= target


def limitations_for(version: Any) -> list[str]:
    if _firmware_at_least(version, (0, 4, 0)):
        return list(LIMITATIONS_0_4)
    return list(LIMITATIONS_0_3 if _firmware_at_least(version) else LIMITATIONS_0_2)


def _utc_now() -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds").replace("+00:00", "Z"))


def _fail(code: str, message: str, hint: str = "", **extra: Any) -> None:
    payload = {"code": code, "message": message, "hint": hint}
    payload.update(extra)
    raise ToolError(json.dumps(payload, ensure_ascii=False))


def _raise_mapped(exc: BaseException, *, storing: bool = False) -> None:
    if isinstance(exc, ToolError):
        raise exc
    if storing and isinstance(exc, OSError):
        _fail("STORE_ERROR", "failed to store the capture",
              "Check free space and permissions of the store directory.")
    if isinstance(exc, oscilloagent.SettingsRejected):
        code = "SETTINGS_CONFLICT" if exc.code == 6 else "SETTINGS_REJECTED"
        _fail(code, str(exc),
              "Read scope_get_settings and retry with current values or revision.",
              parameter=exc.parameter, reason=exc.reason, rejection_code=exc.code)
    if isinstance(exc, oscilloagent.SettingsUnverified):
        _fail("SETTINGS_UNVERIFIED", str(exc),
              "Retry; if it persists, check the USB connection and firmware.",
              )
    if isinstance(exc, oscilloagent.SettingsStateUnknown):
        _fail("SETTINGS_STATE_UNKNOWN", str(exc),
              "Read scope_get_settings to see whether the settings were applied.")
    if isinstance(exc, oscilloagent.AdcFault):
        _fail("ADC_FAULT", str(exc),
              "Run scope_diagnostics, wait for the ADC recovery to finish, then retry.",
              scan_error=exc.scan_error, recovery_level=exc.recovery_level)
    if isinstance(exc, oscilloagent.UnsupportedFirmware):
        _fail("UNSUPPORTED_FIRMWARE", str(exc),
              "Firmware 0.4.0 or later is required for remote control.")
    if isinstance(exc, oscilloagent.InvalidSetting):
        _fail("INVALID_SETTING", str(exc),
              "Check scope_get_settings allowed values and parameter types.")
    if isinstance(exc, oscilloagent.AccessDenied):
        _fail("ACCESS_DENIED", str(exc), "Install host/70-oscilloagent.rules as root and reconnect the oscilloscope.")
    if isinstance(exc, oscilloagent.DeviceError):
        _fail("DEVICE_NOT_FOUND", str(exc), "Check that the oscilloscope is connected and powered on.")
    if isinstance(exc, oscilloagent.UsageError):
        _fail("MULTIPLE_DEVICES", str(exc), "Disconnect all but one OscilloAgent oscilloscope and retry.")
    if isinstance(exc, oscilloagent.TransportError):
        _fail("USB_DISCONNECTED_OR_TIMEOUT", str(exc), "Reconnect the oscilloscope and retry.")
    if isinstance(exc, oscilloagent.NotReady):
        _fail("NOT_READY", str(exc), "Capture is not ready; adjust trigger/HOLD or wait and retry.")
    if isinstance(exc, (oscilloagent.IntegrityError, oscilloagent.ProtocolError)):
        _fail("INTEGRITY", str(exc), "Retry the capture; if it persists, check the USB connection.")
    if isinstance(exc, oscilloagent.Stall):
        _fail("PROTOCOL", "device answered a control request with STALL",
              "Retry; check that firmware and host protocol match.")
    if isinstance(exc, oscilloagent.Busy):
        _fail("BUSY", str(exc),
              "Wait for the other server or capture to finish and retry.")
    raise exc


def compute_statistics(header: dict, adc: list[int], timing: dict,
                       gaps: list[int]) -> dict[str, Any]:
    """Pure statistics and hysteresis edge detection over chronological ADC counts."""
    n = len(adc)
    if n == 0:
        return {"adc_min": None, "adc_max": None, "adc_mean": None, "adc_median": None,
                "adc_stdev": None, "count_at_0": None, "count_at_4095": None,
                "volts_est_min": None, "volts_est_max": None, "volts_est_mean": None,
                "edges": None, "edges_reason": "no valid samples"}
    volts = [oscilloagent.volts_estimate(v, header) for v in adc]
    amin, amax = min(adc), max(adc)
    out: dict[str, Any] = {
        "adc_min": amin, "adc_max": amax, "adc_mean": statistics.mean(adc),
        "adc_median": statistics.median(adc), "adc_stdev": statistics.pstdev(adc),
        "count_at_0": sum(1 for v in adc if v == 0),
        "count_at_4095": sum(1 for v in adc if v == 4095),
        "volts_est_min": min(volts), "volts_est_max": max(volts),
        "volts_est_mean": statistics.mean(volts),
        "edges": None, "edges_reason": None,
    }
    if amax - amin < 100:
        out["edges_reason"] = f"adc range {amax - amin} is below 100 counts"
        return out
    low = amin + (amax - amin) / 4.0
    high = amax - (amax - amin) / 4.0
    rising: list[int] = []   # counts fall through low => voltage rises
    falling: list[int] = []  # counts rise through high => voltage falls
    state: str | None = None
    for i, v in enumerate(adc):
        if state is None:
            if v >= high:
                state = "high"
            elif v <= low:
                state = "low"
            continue
        if state == "high" and v <= low:
            rising.append(i)
            state = "low"
        elif state == "low" and v >= high:
            falling.append(i)
            state = "high"
    all_edges = sorted(
        [(i, "rising") for i in rising] + [(i, "falling") for i in falling])
    intervals = []
    for (a, _), (b, _) in zip(all_edges, all_edges[1:]):
        if any(a <= g < b for g in gaps):
            continue
        intervals.append(b - a)
    period_ns = (timing or {}).get("sample_period_ns")
    interval_between_edges = None
    if intervals:
        med = statistics.median(intervals)
        interval_between_edges = {
            "min_samples": min(intervals), "median_samples": med,
            "min_us": round(min(intervals) * period_ns / 1000.0, 6) if period_ns is not None else None,
            "median_us": round(med * period_ns / 1000.0, 6) if period_ns is not None else None,
        }
    out["edges"] = {
        "low_counts": low, "high_counts": high,
        "voltage_rising_count": len(rising),
        "voltage_falling_count": len(falling),
        "first_edges": [[i, kind] for i, kind in all_edges[:100]],
        "edges_truncated": len(all_edges) > 100,
        "interval_between_edges": interval_between_edges,
        "note": "sample indices; first 100 edges in order; intervals in samples and nominal time",
    }
    return out


def acquisition_summary(adc_cycle: str, run_hold: int,
                        same_device_capture_as: list[str], origin: str) -> str:
    if adc_cycle == "started_after_request":
        core = "New ADC cycle that started after this request."
    elif adc_cycle == "started_after_settings":
        core = "New ADC cycle that started after the settings change."
    elif adc_cycle == "triggered_after_request":
        core = ("New measurement: the trigger came after this request. The ADC was "
                "already sampling and waiting for it, so samples before the trigger "
                "may be older than the request.")
    elif adc_cycle == "running_at_request":
        core = "The ADC cycle was already running when the request arrived."
    elif adc_cycle == "finished_before_request":
        hold = " (device in HOLD)" if run_hold else ""
        if origin == "physical_usb":
            core = ("Read from the physical device now, but the ADC cycle had finished "
                    f"before this request{hold}: the signal may have changed since.")
        else:
            core = (f"The ADC cycle had finished before this request{hold}: "
                    "the signal may have changed since.")
    else:
        core = "Age of the ADC cycle is unknown."
    if same_device_capture_as:
        core += (" Same ADC cycle as stored capture "
                 + ", ".join(same_device_capture_as) + ".")
    if origin != "physical_usb":
        core = f"NOT FROM THE PHYSICAL DEVICE (origin: {origin}). " + core
    return core


def _record_measurement_flag(record: Any) -> tuple[bool | None, list[str] | None]:
    """Read the stored measurement_valid flag; anything but a real bool is null."""
    acq = record.get("acquisition") if isinstance(record, dict) else None
    if not isinstance(acq, dict):
        return None, None
    flag = acq.get("measurement_valid")
    reasons = acq.get("invalid_reasons")
    if not isinstance(flag, bool):
        return None, None
    clean_reasons = ([r for r in reasons if isinstance(r, str)]
                     if isinstance(reasons, list) else None)
    if flag:
        return True, clean_reasons if clean_reasons is not None else []
    return False, clean_reasons if clean_reasons is not None else []


class Scope:
    """Owns the physical USB access policy and the capture store."""

    def __init__(self, store_dir, *, connect=_DEFAULT, origin=_DEFAULT,
                 clock=time.monotonic, sleep=time.sleep, busy_timeout: float = 10.0,
                 lock_path=None, control: bool = False):
        if connect is _DEFAULT:
            connect = oscilloagent.connect_device
        if origin is _DEFAULT:
            if connect is not oscilloagent.connect_device:
                raise ValueError("origin must be passed explicitly when connect is overridden")
            origin = "physical_usb"
        self.store_dir = Path(store_dir)
        self.connect = connect
        self.origin = origin
        self.clock = clock
        self.sleep = sleep
        self.busy_timeout = busy_timeout
        self.control = bool(control)
        self._lock_path_override = Path(lock_path) if lock_path is not None else None
        self._thread_lock = threading.Lock()
        self._png_lock = threading.Lock()

    def _ensure_store(self) -> None:
        try:
            self.store_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.store_dir, 0o700)
        except OSError as exc:
            _raise_mapped(exc, storing=True)

    def _lock_path(self) -> Path:
        if self._lock_path_override is not None:
            return self._lock_path_override
        return Path(oscilloagent.default_lock_path())

    @contextlib.contextmanager
    def _locks(self):
        deadline = self.clock() + self.busy_timeout
        got_thread = False
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            if self._thread_lock.acquire(timeout=min(remaining, 0.05)):
                got_thread = True
                break
        if not got_thread:
            _fail("BUSY", "oscilloscope is busy: another request holds the USB lock",
                  "Wait for the other capture to finish and retry.")
        try:
            remaining = max(0.0, deadline - self.clock())
            with contextlib.ExitStack() as stack:
                try:   # only the lock itself: errors of the USB session keep their own codes
                    stack.enter_context(oscilloagent.usb_lock(
                        self._lock_path(), timeout=remaining, clock=self.clock,
                        sleep=self.sleep,
                        busy_message=("oscilloscope is busy: another process holds "
                                      "the USB lock")))
                except oscilloagent.Busy as exc:
                    _fail("BUSY", str(exc),
                          "Wait for the other server or capture to finish and retry.")
                except OSError as exc:
                    _raise_mapped(exc, storing=True)
                yield
        finally:
            if got_thread:
                self._thread_lock.release()

    @contextlib.contextmanager
    def _usb_session(self):
        with self._locks():
            try:
                tr, info = self.connect()
            except Exception as exc:
                _raise_mapped(exc)
            try:
                yield tr, info
            finally:
                try:
                    tr.close()
                except Exception:
                    pass

    def info(self) -> dict[str, Any]:
        with self._usb_session() as (_tr, info):
            device = dict(info)
            for key in ("app_signature", "lib_signature"):
                device[key] = f"0x{device[key]:08x}"
        caps = CONTROL_CAPABILITIES if self.control else CAPABILITIES
        return {"connected": True, "source": self.origin, "device": device,
                "server_version": SERVER_VERSION, "capabilities": dict(caps),
                "limitations": limitations_for(device.get("firmware_version"))}

    def status(self) -> dict[str, Any]:
        with self._usb_session() as (tr, _info):
            st = oscilloagent.parse_status(tr.control_in(oscilloagent.STATUS_REQUEST, 0, 0, 32))
        tbi, vri = st["time_base_index"], st["voltage_range_index"]
        st["time_base_label"] = (
            oscilloagent.TIME_BASE_LABELS[tbi] if 0 <= tbi < len(oscilloagent.TIME_BASE_LABELS) else None)
        st["voltage_range_label"] = (
            oscilloagent.VOLTAGE_RANGE_LABELS[vri]
            if 0 <= vri < len(oscilloagent.VOLTAGE_RANGE_LABELS) else None)
        st["read_at"] = _utc_now()
        st["source"] = self.origin
        return st

    def diagnostics(self) -> dict[str, Any]:
        with self._usb_session() as (tr, info):
            first = oscilloagent.read_diag(tr, 0)
            latest = oscilloagent.read_diag(tr, 1)
        fw = info.get("firmware_version")
        supported = first is not None or latest is not None
        answer: dict[str, Any] = {
            "source": self.origin,
            "read_at": _utc_now(),
            "firmware_version": fw,
            "supported": supported,
            "first": first,
            "latest": latest,
        }
        if not supported:
            answer["message"] = f"DIAG is not supported by firmware {fw}"
        return answer

    def _count_captures(self) -> int:
        try:
            if not self.store_dir.exists():
                return 0
            return sum(1 for e in os.scandir(self.store_dir)
                       if e.is_dir(follow_symlinks=False) and CAPTURE_ID_RE.fullmatch(e.name))
        except OSError as exc:
            _raise_mapped(exc, storing=True)

    def _same_stored(self, sha256_hex: str) -> list[str]:
        found = []
        try:
            entries = list(os.scandir(self.store_dir)) if self.store_dir.exists() else []
        except OSError:
            return found
        for entry in entries:
            if not CAPTURE_ID_RE.fullmatch(entry.name) or entry.is_symlink():
                continue
            try:
                rec = json.loads((Path(entry.path) / "record.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("sha256") == sha256_hex:
                found.append(entry.name)
        return sorted(found)

    def _hold_hint(self) -> str:
        if self.control:
            return ("Use scope_arm for one capture, or scope_set_settings(run='RUN'), "
                    "then retry with the returned first_capture_id.")
        return "Press Play/Pause on the oscilloscope to leave HOLD, then retry."

    def _trigger_hint(self) -> str:
        if self.control:
            return ("Check run, mode and trigger level with scope_get_settings and "
                    "change them with scope_set_settings, then retry.")
        return "Press Play/Pause or adjust the trigger, then retry."

    def _read_cycle(self, tr, before: dict, cycle: str, timeout_s: float):
        if cycle == "any":
            cap = oscilloagent.read_capture(tr, timeout=timeout_s, sleep=self.sleep, clock=self.clock)
            cid = cap.header["capture_id"]
            if cid > before["capture_id"]:
                adc_cycle = "started_after_request"
            elif cid == before["capture_id"] and before["capture_state"] == 1:
                adc_cycle = "running_at_request"
            elif cid == before["capture_id"] and before["capture_state"] == 2:
                adc_cycle = "finished_before_request"
            else:
                adc_cycle = "unknown"
            return cap, adc_cycle
        armed = (before["capture_state"] == 1
                 and before["scan_mode"] in (1, 2)
                 and before["sync_mode"] in (1, 2))
        deadline = self.clock() + timeout_s
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                _fail("NOT_READY", "no new capture started before the timeout",
                      self._trigger_hint())
            cap = oscilloagent.read_capture(tr, timeout=remaining, sleep=self.sleep, clock=self.clock)
            cid = cap.header["capture_id"]
            if cid > before["capture_id"]:
                return cap, "started_after_request"
            if cid == before["capture_id"] and armed:
                return cap, "triggered_after_request"
            remaining = deadline - self.clock()
            if remaining <= 0:
                _fail("NOT_READY", "no new capture started before the timeout",
                      self._trigger_hint())
            self.sleep(1.2)

    def _require_settings(self, tr, info):
        st = oscilloagent.read_settings(tr)
        if st is None:
            raise oscilloagent.UnsupportedFirmware(
                f"remote control not supported by firmware "
                f"{info.get('firmware_version')}")
        return st

    def get_settings(self) -> dict[str, Any]:
        with self._usb_session() as (tr, info):
            st = self._require_settings(tr, info)
        doc = oscilloagent.settings_document(st)
        doc["source_ipc"] = self.origin
        doc["read_at"] = _utc_now()
        doc["allowed"] = oscilloagent.allowed_values_for(st["settings"])
        return doc

    def _finish_settings_result(self, result: dict[str, Any]) -> dict[str, Any]:
        settings = result["settings"]
        full_s = settings.get("full_buffer_s") or 0.0
        expected = result.get("settling_ms", 0) / 1000.0 + full_s
        result["expected_capture_seconds"] = expected
        fcid = result["first_capture_id"]
        revision = result["revision"]
        reasons = list(result.get("not_ready_reasons") or [])
        if "adc_fault" in reasons or "adc_recovery" in reasons:
            result["next_step"] = (
                "Settings are applied, but there is no measurement yet: "
                f"not ready ({', '.join(reasons)}). Run scope_diagnostics, wait "
                f"for the ADC recovery, then capture with "
                f"since_capture_id={fcid} and expected_revision={revision}.")
        elif settings.get("run") == "HOLD":
            result["next_step"] = (
                "The device is in HOLD: no capture starts. Use scope_arm for one "
                "capture or scope_set_settings(run='RUN'), then capture with the "
                "since_capture_id and expected_revision returned by that call.")
        elif settings.get("mode") == "SCAN":
            result["next_step"] = (
                f"SCAN mode keeps running: stop it with scope_set_settings(run='HOLD'), "
                f"then capture with since_capture_id={fcid} and the "
                "expected_revision returned by that call.")
        else:
            result["next_step"] = (
                f"Capture with since_capture_id={fcid} and "
                f"expected_revision={revision}.")
        return result

    def set_settings(self, changes: dict[str, Any],
                     expected_revision: int | None = None) -> dict[str, Any]:
        with self._usb_session() as (tr, info):
            self._require_settings(tr, info)
            try:
                result = oscilloagent.apply_settings(
                    tr, changes, expected_revision=expected_revision,
                    sleep=self.sleep, clock=self.clock)
            except Exception as exc:
                _raise_mapped(exc)
        return self._finish_settings_result(result)

    def arm(self, changes: dict[str, Any],
            expected_revision: int | None = None) -> dict[str, Any]:
        with self._usb_session() as (tr, info):
            self._require_settings(tr, info)
            try:
                result = oscilloagent.apply_settings(
                    tr, changes, action=1, expected_revision=expected_revision,
                    sleep=self.sleep, clock=self.clock)
            except Exception as exc:
                _raise_mapped(exc)
        return self._finish_settings_result(result)

    def capture(self, cycle: str, timeout_s: float, note: str,
                since_capture_id: int | None = None,
                expected_revision: int | None = None) -> CallToolResult:
        if since_capture_id is not None:
            if isinstance(since_capture_id, bool) or not isinstance(since_capture_id, int):
                raise oscilloagent.InvalidSetting("since_capture_id must be an integer")
            if not 0 <= since_capture_id <= 0xFFFFFFFF:
                raise oscilloagent.InvalidSetting("since_capture_id must be 0..4294967295")
            if timeout_s > 60:
                _fail("INVALID_SETTING", "timeout_s must be at most 60 seconds",
                      "Use timeout_s between 1 and 60.")
        elif timeout_s > 30:
            _fail("INVALID_SETTING",
                  "timeout_s above 30 requires since_capture_id",
                  "Use timeout_s up to 30, or pass since_capture_id and up to 60.")
        if expected_revision is not None:
            if (isinstance(expected_revision, bool)
                    or not isinstance(expected_revision, int)
                    or not 0 <= expected_revision <= 65535):
                raise oscilloagent.InvalidSetting(
                    "expected_revision must be an integer 0..65535")
        if self._count_captures() >= MAX_CAPTURES:
            _fail("STORE_FULL", f"the capture store already holds {MAX_CAPTURES} captures",
                  "Move or delete old captures manually; nothing is deleted automatically.")
        settings_check = None
        settings_before = None
        settings_after = None
        status_after = None
        with self._usb_session() as (tr, info):
            fw = info.get("firmware_version")
            modern = _firmware_at_least(fw, (0, 4, 0))
            before = oscilloagent.parse_status(tr.control_in(oscilloagent.STATUS_REQUEST, 0, 0, 32))
            if expected_revision is not None and not modern:
                raise oscilloagent.UnsupportedFirmware(
                    f"firmware {fw} does not report a settings revision")
            if modern:
                settings_before = oscilloagent.read_settings_required(tr)
                if expected_revision is not None:
                    rb = settings_before["revision"]
                    if rb != expected_revision:
                        next_rev = (expected_revision + 1
                                    if expected_revision < 65535 else 1)
                        finished_sing = (
                            rb == next_rev
                            and settings_before["source_name"] == "device"
                            and settings_before["settings"]["mode"] == "SING"
                            and settings_before["settings"]["run"] == "HOLD")
                        if not finished_sing:
                            raise oscilloagent.SettingsRejected(
                                6, message=(
                                    f"settings rejected (code 6): revision differs "
                                    f"(device {rb}, expected {expected_revision}); "
                                    "settings were changed meanwhile"))
            if since_capture_id is None and cycle == "new" and before["run_hold"] == 1:
                _fail("DEVICE_IN_HOLD", "device is in HOLD; no new ADC cycle can start",
                      self._hold_hint())
            if since_capture_id is not None:
                if before["run_hold"] == 1 and before["capture_state"] == 0:
                    _fail("DEVICE_IN_HOLD",
                          "device is in HOLD and holds no capture for these settings",
                          self._hold_hint())
                if (before["run_hold"] == 1 and before["capture_state"] == 2
                        and oscilloagent._capture_id_before(before["capture_id"],
                                                        since_capture_id)):
                    _fail("DEVICE_IN_HOLD",
                          f"device is in HOLD with capture ID {before['capture_id']}; "
                          f"no capture with ID {since_capture_id} or later can appear",
                          self._hold_hint())

            def check_adc_fault():
                st_now = oscilloagent.read_settings_required(tr)
                if st_now["scan_error"] or st_now["recovery_level"]:
                    raise oscilloagent.AdcFault(st_now["scan_error"],
                                            st_now["recovery_level"])

            if since_capture_id is not None:
                try:
                    cap = oscilloagent.read_capture(
                        tr, timeout=timeout_s, sleep=self.sleep, clock=self.clock,
                        min_capture_id=since_capture_id)
                except oscilloagent.NotReady as exc:
                    if modern:
                        check_adc_fault()
                    full_s = None
                    settling_s = 0.0
                    if settings_before is not None:
                        full_s = settings_before["settings"].get("full_buffer_s")
                        settling_s = settings_before.get("settling_ms", 0) / 1000.0
                    if full_s is None:
                        tbi = before["time_base_index"]
                        try:
                            full_s = oscilloagent.time_base_full_buffer_s(tbi)
                        except Exception:
                            full_s = None
                    if full_s is not None and full_s + settling_s > timeout_s:
                        need = full_s + settling_s
                        _fail(
                            "NOT_READY", str(exc),
                            f"A full buffer at this time base needs about {need:.6g} s "
                            f"(settling {settling_s:.3g} s + buffer {full_s:.6g} s), "
                            f"more than timeout_s={timeout_s:g}. Use timeout_s up to "
                            f"{min(60, max(1, math.ceil(need)))} (maximum 60), or "
                            "select a faster time base, or stop the acquisition with "
                            "run=HOLD and read the frozen capture.")
                    raise
                except Exception as exc:
                    _raise_mapped(exc)
                cid = cap.header["capture_id"]
                adc_cycle = "started_after_settings"
                if oscilloagent._capture_id_before(cid, since_capture_id):
                    new_measurement = False
                else:
                    new_measurement = True
                new_cycle = True
            else:
                try:
                    cap, adc_cycle = self._read_cycle(tr, before, cycle, timeout_s)
                except oscilloagent.NotReady as exc:
                    if modern:
                        check_adc_fault()
                    raise
                except ToolError as exc:
                    if modern and "NOT_READY" in str(exc):
                        check_adc_fault()
                    raise
                except Exception as exc:
                    _raise_mapped(exc)
                cid = cap.header["capture_id"]
                new_cycle = adc_cycle == "started_after_request"
                new_measurement = adc_cycle in ("started_after_request",
                                                "triggered_after_request")
            if modern:
                settings_after = oscilloagent.read_settings_required(tr)
                try:
                    status_after = oscilloagent.parse_status(
                        tr.control_in(oscilloagent.STATUS_REQUEST, 0, 0, 32))
                except Exception as exc:
                    raise oscilloagent.SettingsUnverified(
                        f"STATUS read at the end failed: {exc}") from exc
            usb_read_at = _utc_now()

        header = cap.header
        cid = header["capture_id"]
        invalid_reasons: list[str] = []
        warning_extra: list[str] = []
        older_than_settings = False
        fcid = None
        if modern:
            vals_b = settings_before["values"]
            vals_a = settings_after["values"]
            rev_b = settings_before["revision"]
            rev_a = settings_after["revision"]
            fcid_b = settings_before["first_capture_id"]
            fcid_a = settings_after["first_capture_id"]
            fcid = fcid_a if fcid_a is not None else fcid_b
            capture_after = True if not fcid else not oscilloagent._capture_id_before(cid, fcid)

            acq_idx = (0, 1, 2, 3, 4, 5, 6, 7, 9, 10)
            acq_changed = any(vals_b[i] != vals_a[i] for i in acq_idx)
            rev_delta = (rev_a - rev_b) % 65535
            explained = sum(1 for i in (8, 11) if vals_b[i] != vals_a[i])
            changed = (bool(header["flags"] & 1) or acq_changed
                       or rev_delta > explained or fcid_b != fcid_a)
            settings_check = {
                "revision_before": rev_b,
                "revision_after": rev_a,
                "first_capture_id": fcid,
                "capture_after_last_remote_change": capture_after,
                "changed_during_capture": changed,
            }
            if changed:
                invalid_reasons.append("settings_changed_during_capture")
            if since_capture_id is not None:
                since_changed = False
                for f in (fcid_b, fcid_a):
                    if f and oscilloagent._capture_id_before(since_capture_id, f):
                        since_changed = True
                if expected_revision is None and (
                        1 in (settings_before["source"], settings_after["source"])):
                    since_changed = True
                if since_changed:
                    invalid_reasons.append("settings_changed_since_request")
            claimed_new = (
                since_capture_id is not None
                or adc_cycle in ("started_after_request", "triggered_after_request"))
            header_differs = (
                header["sync_mode"] != vals_a[0]
                or header["voltage_range_index"] != vals_a[1]
                or header["time_base_index"] != vals_a[2]
                or header["v0"] != vals_a[3]
                or header["vt"] != vals_a[4]
                or header["vs"] != vals_a[5]
                or header["trigger_slope"] != vals_a[6]
                or header["attenuator"] != vals_a[7])
            if claimed_new and header_differs:
                invalid_reasons.append("capture_settings_mismatch")
            if settings_before["scan_error"] or settings_after["scan_error"]:
                invalid_reasons.append("adc_fault")
            if (settings_before["recovery_level"]
                    or settings_after["recovery_level"]):
                invalid_reasons.append("adc_recovery")
            counters_grew = (
                status_after["dma_errors"] != before["dma_errors"]
                or status_after["scan_stalls"] != before["scan_stalls"])
            finished_snapshot = (
                cycle == "any" and adc_cycle == "finished_before_request")
            no_fault_now = (not settings_after["scan_error"]
                            and not settings_after["recovery_level"])
            if counters_grew and not (finished_snapshot and no_fault_now):
                if "adc_recovery" not in invalid_reasons:
                    invalid_reasons.append("adc_recovery")
            if (header_differs and adc_cycle == "finished_before_request"
                    and (before["run_hold"] == 1 or header["run_hold"] == 1)):
                warning_extra.append(
                    "The present settings differ from those of this capture "
                    "(the capture finished earlier and was kept in HOLD); the "
                    "capture header holds its own scale.")
            older_than_settings = bool(
                fcid and oscilloagent._capture_id_before(cid, fcid))
        else:
            if header["flags"] & 1:
                invalid_reasons.append("settings_changed_during_capture")
        cc = oscilloagent.clock_check_info(header)
        if cc["status"] == "loss_detected":
            invalid_reasons.append("samples_lost")
        elif cc["status"] == "inconsistent":
            invalid_reasons.append("clock_inconsistent")
        deduped = []
        for reason in invalid_reasons:
            if reason not in deduped:
                deduped.append(reason)
        invalid_reasons = deduped
        measurement_valid = not invalid_reasons
        if not measurement_valid or older_than_settings:
            new_measurement = False
        raw = cap.header_bytes + cap.data_bytes
        sha = hashlib.sha256(raw).hexdigest()
        same_ids = self._same_stored(sha)
        summary = acquisition_summary(
            adc_cycle, before["run_hold"], same_ids, self.origin)
        if older_than_settings:
            summary += (
                f" It belongs to the earlier settings: capture ID {cid} is below "
                f"first_capture_id {fcid}.")
        next_step = None
        if not measurement_valid:
            summary = ("NOT A VALID MEASUREMENT: " + ", ".join(invalid_reasons)
                       + ". " + summary)
            if modern and settings_after["settings"]["run"] == "HOLD":
                next_step = (
                    "Check scope_get_settings. The device is in HOLD: use scope_arm, "
                    "then capture with the since_capture_id and expected_revision "
                    "returned by that call.")
            elif modern:
                next_step = (
                    f"Check scope_get_settings, then repeat the capture with since_capture_id="
                    f"{(cid + 1) & 0xFFFFFFFF} and expected_revision="
                    f"{settings_after['revision']}.")
            else:
                next_step = (
                    "Repeat the capture with cycle='new' to get a fresh ADC cycle.")
        acquisition = {
            "source": self.origin, "usb_read_at": usb_read_at,
            "device_capture_id": cid, "adc_cycle": adc_cycle,
            "new_adc_cycle": new_cycle, "new_measurement": new_measurement,
            "measurement_valid": measurement_valid,
            "invalid_reasons": invalid_reasons,
            "same_device_capture_as": same_ids,
            "summary": summary,
            "settings_check": settings_check,
            "device_status_before": {
                "run_hold_name": before["run_hold_name"],
                "capture_state_name": before["capture_state_name"],
                "sync_mode_name": before["sync_mode_name"],
            },
        }
        if next_step is not None:
            acquisition["next_step"] = next_step
        analyses, adc, phys, _volts = oscilloagent.analyze_capture(header, cap.data_bytes)
        stored_id, saved_warnings = self._store_capture(cap, info, note, acquisition, sha)
        answer = {
            "capture_id": stored_id,
            "acquisition": acquisition,
            "measurement_valid": measurement_valid,
            "invalid_reasons": invalid_reasons,
            "settings_check": settings_check,
            "integrity": {"header_crc32": f"0x{header['header_crc32']:08x}",
                          "data_crc32": f"0x{header['data_crc32']:08x}",
                          "data_crc_ok": True, "sha256": sha},
            "trigger": analyses["trigger"],
            "ranges": analyses["ranges"],
            "timing": analyses["timing"],
            "calibration": analyses["calibration"],
            "continuity": analyses["continuity"],
            "clock_check_status": analyses["continuity"]["clock_check"]["status"],
            "flags": analyses["flags"],
            "statistics": compute_statistics(
                header, adc, analyses["timing"],
                oscilloagent.possible_gaps(header, phys)),
            "raw_settings": {name: header[name] for name in oscilloagent.HEADER_NAMES},
            "warnings": (list(analyses["warnings"]) + saved_warnings
                         + warning_extra),
            "samples": {
                "valid_count": len(adc),
                "hint": ("Call scope_get_samples(capture_id, start, count) to read "
                         "ADC, time_us and volts_est samples in chunks."),
            },
        }
        if next_step is not None:
            answer["next_step"] = next_step
        png_path = self.store_dir / stored_id / "capture.png"
        try:
            png_data = png_path.read_bytes()
        except OSError:
            png_data = None
        if png_data is None and PNG_WARNING not in answer["warnings"]:
            answer["warnings"].append(PNG_WARNING)
        content = [TextContent(type="text", text=json.dumps(answer, ensure_ascii=False))]
        if png_data is not None:
            content.append(ImageContent(
                type="image", data=base64.b64encode(png_data).decode("ascii"),
                mime_type="image/png"))
        return CallToolResult(content=content, structured_content=answer)

    def _store_capture(self, cap, info, note, acquisition, sha) -> tuple[str, list[str]]:
        self._ensure_store()
        for _ in range(10):
            cid = (datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                   + "-" + secrets.token_hex(4))
            if not (self.store_dir / cid).exists():
                break
        tmp = None
        warnings: list[str] = []
        try:
            tmp = tempfile.mkdtemp(prefix=".tmp-", dir=str(self.store_dir))
            saved_at = _utc_now()

            def warn(msg: str, *args: Any, **kwargs: Any) -> None:
                warnings.append(str(msg))
                print(msg, file=sys.stderr)
            raw = cap.header_bytes + cap.data_bytes
            with self._png_lock:
                try:
                    oscilloagent._write_outputs(
                        tmp, "capture", cap.header, cap.data_bytes, info, note, saved_at,
                        want_csv=True, want_png=True, bin_to_write=raw,
                        source_bin_bytes=raw, source_bin_name="capture.bin",
                        warn=warn, check_bin=False)
                except ToolError:
                    raise
                except OSError as exc:
                    _raise_mapped(exc, storing=True)
                except Exception:
                    if not all(os.path.exists(os.path.join(tmp, n))
                               for n in ("capture.bin", "capture.json", "capture.csv")):
                        raise
            if not os.path.exists(os.path.join(tmp, "capture.png")):
                kept = [w for w in warnings
                        if "without an image" not in w
                        and "PNG" not in w and "matplotlib" not in w]
                warnings[:] = kept + [PNG_WARNING]
                json_path = os.path.join(tmp, "capture.json")
                with open(json_path, encoding="utf-8") as fh:
                    doc = json.load(fh)
                doc["files"]["png"] = None
                oscilloagent.write_atomic(
                    tmp, "capture.json",
                    json.dumps(doc, indent=2, ensure_ascii=False) + "\n", binary=False)
            record = {"id": cid, "origin": self.origin, "saved_at": saved_at,
                      "sha256": sha, "acquisition": acquisition, "note": note}
            oscilloagent.write_atomic(
                tmp, "record.json",
                json.dumps(record, indent=2, ensure_ascii=False) + "\n", binary=False)
            os.rename(tmp, os.path.join(self.store_dir, cid))
            tmp = None
        except ToolError:
            raise
        except Exception as exc:
            _raise_mapped(exc, storing=True)
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
        return cid, warnings

    def _load(self, capture_id: str):
        if not isinstance(capture_id, str) or not CAPTURE_ID_RE.fullmatch(capture_id):
            _fail("CAPTURE_NOT_FOUND", "capture ID not found", "Use an ID returned by scope_capture.")
        path = self.store_dir / capture_id
        if path.is_symlink() or not path.is_dir():
            _fail("CAPTURE_NOT_FOUND", "capture ID not found", "Use an ID returned by scope_capture.")
        try:
            raw = (path / "capture.bin").read_bytes()
            record = json.loads((path / "record.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _fail("STORED_CAPTURE_CORRUPT", "stored capture files are unreadable",
                  "Capture the device again.")
        if len(raw) != oscilloagent.HEADER_SIZE + oscilloagent.BUFFER_SIZE * 2:
            _fail("STORED_CAPTURE_CORRUPT", "stored capture has a wrong size",
                  "Capture the device again.")
        if hashlib.sha256(raw).hexdigest() != (record.get("sha256") if isinstance(record, dict) else None):
            _fail("STORED_CAPTURE_CORRUPT", "stored capture sha256 does not match record.json",
                  "Capture the device again.")
        header_bytes, data = raw[:oscilloagent.HEADER_SIZE], raw[oscilloagent.HEADER_SIZE:]
        try:
            header = oscilloagent.parse_header(header_bytes)
            adc, phys = oscilloagent.decode_samples(header, data)
        except (oscilloagent.ProtocolError, oscilloagent.IntegrityError) as exc:
            _fail("STORED_CAPTURE_CORRUPT", f"stored capture is corrupt: {exc}",
                  "Capture the device again.")
        return record, header, adc, phys

    def measure(self, capture_id: str, baud: float | None) -> dict[str, Any]:
        record, header, adc, phys = self._load(capture_id)
        measurement_valid, invalid_reasons = _record_measurement_flag(record)
        period_ns = oscilloagent.timing_info(header)["sample_period_ns"]
        period_us = period_ns / 1000.0 if period_ns is not None else None
        trigger = header["trigger_index"]
        gaps = oscilloagent.possible_gaps(header, phys)
        cc = oscilloagent.clock_check_info(header)
        warnings = []
        warning = oscilloagent.clock_check_warning(cc)
        if warning:
            warnings.append(warning)
        if measurement_valid is not True:
            if measurement_valid is False:
                reasons_text = ", ".join(invalid_reasons or ["unknown reason"])
                warnings.append(
                    "This stored capture is not a valid measurement "
                    f"({reasons_text}).")
            else:
                warnings.append(
                    "This stored capture has no trusted measurement_valid flag; "
                    "treat it as not a verified measurement.")
        result = measure(adc, period_us, trigger, gaps,
                         lambda v: oscilloagent.volts_estimate(v, header), baud)
        return {
            "capture_id": capture_id, "source": "stored_capture",
            "original_source": record.get("origin"), "captured_at": record.get("saved_at"),
            "device_capture_id": header["capture_id"],
            "data_crc32": f"0x{header['data_crc32']:08x}",
            "new_measurement": False, "volts_calibrated": False,
            "measurement_valid": measurement_valid,
            "invalid_reasons": invalid_reasons,
            "method": "deterministic, all samples",
            "possible_gaps_after_index": gaps,
            "clock_check": cc, "clock_check_status": cc["status"],
            "warnings": warnings,
            "result": result,
        }

    def get_samples(self, capture_id: str, start: int, count: int,
                    columns: list[str]) -> dict[str, Any]:
        record, header, adc, phys = self._load(capture_id)
        measurement_valid, invalid_reasons = _record_measurement_flag(record)
        total_valid = len(adc)
        if start >= total_valid:
            _fail("INVALID_RANGE", f"start {start} is past total_valid {total_valid}",
                  f"Use start between 0 and {total_valid - 1}.")
        actual = min(count, total_valid - start)
        last = start + actual - 1
        timing = oscilloagent.timing_info(header)
        period_ns = timing["sample_period_ns"]
        trigger = header["trigger_index"]
        gaps = oscilloagent.possible_gaps(header, phys)
        cc = oscilloagent.clock_check_info(header)
        status = cc["status"]
        if header["flags"] & (1 << 1):
            gap_note = ("Clock check status: not_measured. Samples may be missing after "
                        "these indices (segment boundaries); continuity is not verified.")
        elif status == "consistent":
            gap_note = ("Clock check status: consistent. The sample count agrees with "
                        "the CPU clock; the measurement method itself is not yet "
                        "confirmed on hardware. Continuity is not verified.")
        elif status == "loss_detected":
            gap_note = (
                f"Clock check status: loss_detected ({cc['missing_samples']} missing "
                "sample(s)). Time positions are unreliable.")
        elif status == "inconsistent":
            gap_note = ("Clock check status: inconsistent. Time positions are "
                        "unreliable.")
        else:
            gap_note = ("Clock check status: not_measured. The sample count against the "
                        "CPU clock was not measured, so continuity is not verified.")
        answer: dict[str, Any] = {
            "capture_id": capture_id, "source": "stored_capture",
            "original_source": record.get("origin"), "captured_at": record.get("saved_at"),
            "device_capture_id": header["capture_id"], "new_measurement": False,
            "measurement_valid": measurement_valid,
            "invalid_reasons": invalid_reasons,
            "total_valid": total_valid, "start": start, "count": actual,
            "next_start": last + 1 if last + 1 < total_valid else None,
            "decimated": False, "interpolated": False,
            "time": {"unit": "us", "zero": "trigger", "nominal": True,
                     "sample_period_ns": period_ns},
            "possible_gaps_after_index": [i for i in gaps if start - 1 <= i <= last],
            "gap_note": gap_note,
            "clock_check": cc, "clock_check_status": status,
            "volts_calibrated": False,
        }
        seen: list[str] = []
        for col in columns:
            if col not in seen:
                seen.append(col)
        for col in seen:
            if col == "adc":
                answer["adc"] = adc[start:start + actual]
            elif col == "time_us":
                if period_ns is None:
                    answer["time_us"] = None
                    answer["time_us_reason"] = timing.get("reason") or "sample period is unknown"
                else:
                    answer["time_us"] = [round((i - trigger) * period_ns / 1000.0, 6)
                                         for i in range(start, start + actual)]
            elif col == "volts_est":
                answer["volts_est"] = [round(oscilloagent.volts_estimate(adc[i], header), 6)
                                       for i in range(start, start + actual)]
        return answer


def build_server(scope: Scope) -> MCPServer:
    control = bool(getattr(scope, "control", False))
    instructions = CONTROL_INSTRUCTIONS if control else INSTRUCTIONS
    server = MCPServer(name="oscilloagent", instructions=instructions, version=SERVER_VERSION)
    if control:
        @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
        def scope_info() -> dict[str, Any]:
            """Use this when you need to know whether the physical oscilloscope is connected, what firmware and protocol it reports, and the server's capabilities and data limitations. Takes no parameters. In --control mode settings can be read and changed with scope_get_settings, scope_set_settings and scope_arm (firmware 0.4.0+)."""
            try:
                return scope.info()
            except Exception as exc:
                _raise_mapped(exc)
    else:
        @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
        def scope_info() -> dict[str, Any]:
            """Use this when you need to know whether the physical oscilloscope is connected, what firmware and protocol it reports, and the server's capabilities and data limitations. Takes no parameters. Settings cannot be changed over MCP."""
            try:
                return scope.info()
            except Exception as exc:
                _raise_mapped(exc)
    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def scope_status() -> dict[str, Any]:
        """Use this when you need the current physical oscilloscope state (capture state, scan/sync mode, run/HOLD, capture ID, time base and voltage range with labels, stack state, read_at UTC time). Takes no parameters. Does not read a capture or change settings."""
        try:
            return scope.status()
        except Exception as exc:
            _raise_mapped(exc)
    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def scope_diagnostics() -> dict[str, Any]:
        """Use this when you need the device's recovery diagnostics: the first episode since power-on and the latest recovery episode, with fault counters, outcomes, places, registers and the derived finding (dma_not_fetching, adc_not_converting, adc_calibration_failed or undetermined), plus the calibration timeout counter adc_calibration_timeouts, which is valid even when no episode was recorded. Takes no parameters. Firmware before 0.3.1 returns a clear not-supported result. Read-only; counters are never cleared."""
        try:
            return scope.diagnostics()
        except Exception as exc:
            _raise_mapped(exc)

    if not control:
        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False,
            idempotent_hint=False, open_world_hint=False))
        def scope_capture(
            cycle: Annotated[Literal["any", "new"], Field(description="Use 'any' for whatever complete capture the device holds (works in HOLD); use 'new' to wait only for an ADC cycle that started, or whose trigger came, after this request.")] = "any",
            timeout_s: Annotated[float, Field(ge=1, le=30, description="Timeout in seconds, 1 to 30, default 10.")] = 10,
            note: Annotated[str, Field(max_length=200, description="Optional note stored with the capture, at most 200 characters.")] = "",
        ) -> CallToolResult:
            """Use this when you need a reading from the physical oscilloscope: reads the last complete ADC capture (a USB snapshot, possibly the same ADC cycle as before), saves it and returns metadata plus a PNG image. Parameters are described in the schema; use scope_get_samples for numeric samples. Saves a file and pauses the display about 1 second. Voltage values are uncalibrated estimates."""
            try:
                return scope.capture(cycle, float(timeout_s), note)
            except Exception as exc:
                _raise_mapped(exc)
    else:
        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False,
            idempotent_hint=False, open_world_hint=False))
        def scope_capture(
            cycle: Annotated[Literal["any", "new"], Field(description="Use 'any' for whatever complete capture the device holds (works in HOLD); use 'new' to wait only for an ADC cycle that started, or whose trigger came, after this request.")] = "any",
            timeout_s: Annotated[float, Field(ge=1, le=60, description="Timeout in seconds, 1 to 30 by default, up to 60 only with since_capture_id.")] = 10,
            note: Annotated[str, Field(max_length=200, description="Optional note stored with the capture, at most 200 characters.")] = "",
            since_capture_id: Annotated[int | None, Field(description="Optional device capture ID from scope_set_settings or scope_arm: accept only a capture with this or a later ID.")] = None,
            expected_revision: Annotated[int | None, Field(description="Optional settings revision from scope_get_settings/scope_set_settings/scope_arm; reject with SETTINGS_CONFLICT if the device differs.")] = None,
        ) -> CallToolResult:
            """Use this when you need a reading from the physical oscilloscope after changing settings or arming: reads the last complete ADC capture (a USB snapshot, possibly the same ADC cycle as before), saves it and returns metadata plus a PNG image. Pass since_capture_id and expected_revision to accept only a capture that belongs to the new settings; works in HOLD after a completed SING. A capture is a measurement only when measurement_valid is true. Parameters are described in the schema; use scope_get_samples for numeric samples. Voltage values are uncalibrated estimates."""
            try:
                return scope.capture(cycle, float(timeout_s), note,
                                     since_capture_id=since_capture_id,
                                     expected_revision=expected_revision)
            except Exception as exc:
                _raise_mapped(exc)

        @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
        def scope_get_settings() -> dict[str, Any]:
            """Use this when you need the current oscilloscope settings, settings revision, allowed values and limits, input_window_v, measurement_ready with not_ready_reasons, transaction state and ADC fault state before changing anything. Check input_window_v before choosing a range: the window is at the input connector, x10 does not attenuate, and outside it the amplifier can overload the ADC pin. Firmware 0.4.0 or later is required; older firmware returns UNSUPPORTED_FIRMWARE. Read-only."""
            try:
                return scope.get_settings()
            except Exception as exc:
                _raise_mapped(exc)

        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False,
            idempotent_hint=True, open_world_hint=False))
        def scope_set_settings(
            mode: Annotated[Literal["AUTO", "NORM", "SING", "SCAN"] | None, Field(description="Trigger mode: AUTO, NORM, SING or SCAN.")] = None,
            voltage_range: Annotated[Literal["10mV/Div", "20mV/Div", "50mV/Div", "0.1V/Div", "0.2V/Div", "0.5V/Div", "1V/Div", "2V/Div", "5V/Div", "10V/Div", "20V/Div", "50V/Div", "100V/Div"] | None, Field(description="Voltage range label; resolved with the resulting probe.")] = None,
            time_base: Annotated[Literal["1us/Div", "2us/Div", "5us/Div", "10us/Div", "20us/Div", "50us/Div", "100us/Div", "200us/Div", "500us/Div", "1ms/Div", "2ms/Div", "5ms/Div", "10ms/Div", "20ms/Div", "50ms/Div", "100ms/Div", "200ms/Div", "500ms/Div", "1s/Div", "2s/Div", "5s/Div", "10s/Div"] | None, Field(description="Time base label.")] = None,
            ground_position_px: Annotated[int | None, Field(description="Ground position V0 in pixels, 21..218.")] = None,
            trigger_level_px: Annotated[int | None, Field(description="Trigger level VT as an absolute screen position in pixels, same scale as ground_position_px (allowed interval in scope_get_settings); cannot be combined with trigger_level_v.")] = None,
            trigger_level_v: Annotated[float | None, Field(description="Trigger level in volts relative to ground (uncalibrated estimate); cannot be combined with trigger_level_px.")] = None,
            trigger_sensitivity_px: Annotated[int | None, Field(description="Trigger sensitivity VS in pixels, 0..98.")] = None,
            trigger_slope: Annotated[Literal["rising", "falling"] | None, Field(description="Trigger slope.")] = None,
            probe: Annotated[Literal["x1", "x10"] | None, Field(description="Probe attenuation x1 or x10.")] = None,
            run: Annotated[Literal["RUN", "HOLD"] | None, Field(description="Run or HOLD.")] = None,
            trigger_position_px: Annotated[int | None, Field(description="Trigger position offset from the centre, in pixels (TP - 3072).")] = None,
            output_frequency: Annotated[Literal["1MHz", "500kHz", "200kHz", "100kHz", "50kHz", "20kHz", "10kHz", "5kHz", "2kHz", "1kHz", "500Hz", "200Hz", "100Hz", "50Hz", "20Hz", "10Hz"] | None, Field(description="Test output frequency label.")] = None,
            measure_display: Annotated[Literal["Freq", "Duty", "Vrms", "Vavg", "Vpp", "DC V", "Vmin", "Vmax"] | None, Field(description="Measurement shown on the LCD.")] = None,
            expected_revision: Annotated[int | None, Field(description="Expected settings revision; reject with SETTINGS_CONFLICT if the device differs.")] = None,
        ) -> dict[str, Any]:
            """Use this when you need to change one or more oscilloscope settings with verified read-back. All parameters are optional but at least one setting must be given. Returns applied settings, read-back, changed_by_device, first_capture_id, expected_revision, input_window_v, measurement_ready, not_ready_reasons, next_step and expected_capture_seconds. Check input_window_v before choosing a range: the window is at the connector, x10 does not attenuate, and beyond it the amplifier can overload the ADC pin. Firmware 0.4.0 or later is required."""
            try:
                params = {k: v for k, v in {
                    "mode": mode, "voltage_range": voltage_range, "time_base": time_base,
                    "ground_position_px": ground_position_px,
                    "trigger_level_px": trigger_level_px,
                    "trigger_level_v": trigger_level_v,
                    "trigger_sensitivity_px": trigger_sensitivity_px,
                    "trigger_slope": trigger_slope, "probe": probe, "run": run,
                    "trigger_position_px": trigger_position_px,
                    "output_frequency": output_frequency,
                    "measure_display": measure_display,
                }.items() if v is not None}
                if not params:
                    raise oscilloagent.InvalidSetting("at least one setting parameter is required")
                return scope.set_settings(params, expected_revision)
            except Exception as exc:
                _raise_mapped(exc)

        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False,
            idempotent_hint=False, open_world_hint=False))
        def scope_arm(
            mode: Annotated[Literal["AUTO", "NORM", "SING", "SCAN"] | None, Field(description="Optional settings before arming; must be SING if given.")] = None,
            voltage_range: Annotated[Literal["10mV/Div", "20mV/Div", "50mV/Div", "0.1V/Div", "0.2V/Div", "0.5V/Div", "1V/Div", "2V/Div", "5V/Div", "10V/Div", "20V/Div", "50V/Div", "100V/Div"] | None, Field(description="Optional voltage range label; resolved with the resulting probe.")] = None,
            time_base: Annotated[Literal["1us/Div", "2us/Div", "5us/Div", "10us/Div", "20us/Div", "50us/Div", "100us/Div", "200us/Div", "500us/Div", "1ms/Div", "2ms/Div", "5ms/Div", "10ms/Div", "20ms/Div", "50ms/Div", "100ms/Div", "200ms/Div", "500ms/Div", "1s/Div", "2s/Div", "5s/Div", "10s/Div"] | None, Field(description="Optional time base label.")] = None,
            ground_position_px: Annotated[int | None, Field(description="Optional ground position V0 in pixels.")] = None,
            trigger_level_px: Annotated[int | None, Field(description="Optional trigger level VT as an absolute screen position in pixels; cannot be combined with trigger_level_v.")] = None,
            trigger_level_v: Annotated[float | None, Field(description="Optional trigger level in volts relative to ground; cannot be combined with trigger_level_px.")] = None,
            trigger_sensitivity_px: Annotated[int | None, Field(description="Optional trigger sensitivity VS in pixels.")] = None,
            trigger_slope: Annotated[Literal["rising", "falling"] | None, Field(description="Optional trigger slope.")] = None,
            probe: Annotated[Literal["x1", "x10"] | None, Field(description="Optional probe attenuation.")] = None,
            run: Annotated[Literal["RUN", "HOLD"] | None, Field(description="Optional run state; must be RUN if given.")] = None,
            trigger_position_px: Annotated[int | None, Field(description="Optional trigger position offset from the centre, in pixels.")] = None,
            output_frequency: Annotated[Literal["1MHz", "500kHz", "200kHz", "100kHz", "50kHz", "20kHz", "10kHz", "5kHz", "2kHz", "1kHz", "500Hz", "200Hz", "100Hz", "50Hz", "20Hz", "10Hz"] | None, Field(description="Optional test output frequency label.")] = None,
            measure_display: Annotated[Literal["Freq", "Duty", "Vrms", "Vavg", "Vpp", "DC V", "Vmin", "Vmax"] | None, Field(description="Optional measurement shown on the LCD.")] = None,
            expected_revision: Annotated[int | None, Field(description="Optional expected settings revision.")] = None,
        ) -> dict[str, Any]:
            """Use this when you need to arm a single fresh capture (SING + RUN) with optional settings changes and verified read-back. Returns applied settings, first_capture_id, expected_revision, input_window_v, measurement_ready, not_ready_reasons, next_step and expected_capture_seconds. Check input_window_v before choosing a range: the window is at the connector, x10 does not attenuate, and beyond it the amplifier can overload the ADC pin. Firmware 0.4.0 or later is required."""
            try:
                params = {k: v for k, v in {
                    "mode": mode, "voltage_range": voltage_range, "time_base": time_base,
                    "ground_position_px": ground_position_px,
                    "trigger_level_px": trigger_level_px,
                    "trigger_level_v": trigger_level_v,
                    "trigger_sensitivity_px": trigger_sensitivity_px,
                    "trigger_slope": trigger_slope, "probe": probe, "run": run,
                    "trigger_position_px": trigger_position_px,
                    "output_frequency": output_frequency,
                    "measure_display": measure_display,
                }.items() if v is not None}
                return scope.arm(params, expected_revision)
            except Exception as exc:
                _raise_mapped(exc)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def scope_get_samples(
        capture_id: Annotated[str, Field(description="Stored capture ID returned by scope_capture; must fully match the ID pattern.")],
        start: Annotated[int, Field(ge=0, description="0-based index of the first sample to return, default 0.")] = 0,
        count: Annotated[int, Field(ge=1, le=3072, description="Number of samples to return, 1 to 3072, default 512.")] = 512,
        columns: Annotated[list[Literal["adc", "time_us", "volts_est"]], Field(description="Columns to return: adc (exact 12-bit counts), time_us (nominal time from trigger), volts_est (uncalibrated estimate); default all three.")] = ["adc", "time_us", "volts_est"],
    ) -> dict[str, Any]:
        """Use this when you need exact numbers from a stored capture: ADC counts, nominal time relative to trigger, and uncalibrated voltage estimates, in chunks. Parameters are described in the schema. Time is nominal and volts are uncalibrated estimates; possible gaps are marked."""
        try:
            return scope.get_samples(capture_id, start, count, columns)
        except Exception as exc:
            _raise_mapped(exc)
    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def scope_measure(
        capture_id: Annotated[str, Field(description="Stored capture ID returned by scope_capture; must fully match the ID pattern.")],
        baud: Annotated[float | None, Field(ge=50, le=1000000, description="Known UART speed; omit to estimate the bit time from the edges.")] = None,
    ) -> dict[str, Any]:
        """Use this when you need measurements instead of computing from samples yourself: logic levels, edges, period and frequency, and UART 8N1 decoding (text, bit time, baud estimate) for a stored capture. The computation is deterministic and uses every sample. Volts are uncalibrated estimates."""
        try:
            return scope.measure(capture_id, baud)
        except Exception as exc:
            _raise_mapped(exc)
    return server


def default_store_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base) / "oscilloagent" / "captures"
    return Path.home() / ".local" / "share" / "oscilloagent" / "captures"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oscilloagent_mcp.py",
                                     description="MCP server for the OscilloAgent oscilloscope.")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--store", metavar="DIR", default=None)
    parser.add_argument("--control", action="store_true",
                        help="enable settings control tools (scope_get_settings, "
                             "scope_set_settings, scope_arm); off by default")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if os.geteuid() == 0:
        print("error: refusing to run as root; run oscilloagent_mcp.py as a regular user",
              file=sys.stderr)
        return 1
    if args.host not in ALLOWED_HOSTS:
        print("error: --host must be 127.0.0.1, localhost or ::1; the server has no "
              "authentication, so expose it through the OpenAI tunnel instead of binding "
              "a non-loopback address", file=sys.stderr)
        return 1
    store = Path(args.store) if args.store else default_store_dir()
    server = build_server(Scope(store, control=args.control))
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )
        server.run(transport="streamable-http", host=args.host, port=args.port,
                   streamable_http_path="/mcp", json_response=True, stateless_http=True,
                   transport_security=security)
    return 0
if __name__ == "__main__":
    sys.exit(main())
