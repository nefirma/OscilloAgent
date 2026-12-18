#!/usr/bin/env python3
"""Minimal MCP server for the physical ScopeLab DSO201 oscilloscope."""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import hashlib
import json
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
import scopelab  # noqa: E402
from scope_analysis import measure  # noqa: E402

SERVER_VERSION = "0.2.0"
CAPTURE_ID_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")
MAX_CAPTURES = 2000
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "::1")
_DEFAULT = object()
PNG_WARNING = "PNG rendering failed; the capture was saved without an image."
INSTRUCTIONS = (
    "ScopeLab MCP server for a physical DSO201 oscilloscope over USB, read-only. "
    "Tools: scope_info (device/limits), scope_status (state), scope_capture "
    "(USB snapshot+PNG; cycle='new' waits for an ADC cycle that started or "
    "triggered after this request), scope_get_samples (stored ADC/time/uncalibrated "
    "volts; use for numbers), scope_measure (measurements, UART). Always "
    "report acquisition.summary to the user. Never call a capture a new measurement "
    "unless new_measurement is true. A stored capture is never live. USB snapshots may "
    "repeat "
    "the same ADC cycle. Voltages are uncalibrated; circular DMA does not prove "
    "continuity, see continuity.clock_check; settings are read-only: set them on "
    "the device.")
CAPABILITIES = {"samples_per_capture": 3072, "adc_bits": 12, "read_only": True,
                "settings_change_over_mcp": False,
                "settings_note": "Settings cannot be changed over MCP; set them on the device."}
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
    return list(LIMITATIONS_0_3 if _firmware_at_least(version) else LIMITATIONS_0_2)


def _utc_now() -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="seconds").replace("+00:00", "Z"))


def _fail(code: str, message: str, hint: str = "") -> None:
    raise ToolError(json.dumps({"code": code, "message": message, "hint": hint}, ensure_ascii=False))


def _raise_mapped(exc: BaseException, *, storing: bool = False) -> None:
    if isinstance(exc, ToolError):
        raise exc
    if storing and isinstance(exc, OSError):
        _fail("STORE_ERROR", "failed to store the capture",
              "Check free space and permissions of the store directory.")
    if isinstance(exc, scopelab.AccessDenied):
        _fail("ACCESS_DENIED", str(exc), "Install host/70-scopelab.rules as root and reconnect the oscilloscope.")
    if isinstance(exc, scopelab.DeviceError):
        _fail("DEVICE_NOT_FOUND", str(exc), "Check that the oscilloscope is connected and powered on.")
    if isinstance(exc, scopelab.UsageError):
        _fail("MULTIPLE_DEVICES", str(exc), "Disconnect all but one ScopeLab oscilloscope and retry.")
    if isinstance(exc, scopelab.TransportError):
        _fail("USB_DISCONNECTED_OR_TIMEOUT", str(exc), "Reconnect the oscilloscope and retry.")
    if isinstance(exc, scopelab.NotReady):
        _fail("NOT_READY", str(exc), "Capture is not ready; adjust trigger/HOLD or wait and retry.")
    if isinstance(exc, (scopelab.IntegrityError, scopelab.ProtocolError)):
        _fail("INTEGRITY", str(exc), "Retry the capture; if it persists, check the USB connection.")
    if isinstance(exc, scopelab.Stall):
        _fail("PROTOCOL", "device answered a control request with STALL",
              "Retry; check that firmware and host protocol match.")
    if isinstance(exc, scopelab.Busy):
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
    volts = [scopelab.volts_estimate(v, header) for v in adc]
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


class Scope:
    """Owns the physical USB access policy and the capture store."""

    def __init__(self, store_dir, *, connect=_DEFAULT, origin=_DEFAULT,
                 clock=time.monotonic, sleep=time.sleep, busy_timeout: float = 10.0,
                 lock_path=None):
        if connect is _DEFAULT:
            connect = scopelab.connect_device
        if origin is _DEFAULT:
            if connect is not scopelab.connect_device:
                raise ValueError("origin must be passed explicitly when connect is overridden")
            origin = "physical_usb"
        self.store_dir = Path(store_dir)
        self.connect = connect
        self.origin = origin
        self.clock = clock
        self.sleep = sleep
        self.busy_timeout = busy_timeout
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
        return Path(scopelab.default_lock_path())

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
                    stack.enter_context(scopelab.usb_lock(
                        self._lock_path(), timeout=remaining, clock=self.clock,
                        sleep=self.sleep,
                        busy_message=("oscilloscope is busy: another process holds "
                                      "the USB lock")))
                except scopelab.Busy as exc:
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
        return {"connected": True, "source": self.origin, "device": device,
                "server_version": SERVER_VERSION, "capabilities": dict(CAPABILITIES),
                "limitations": limitations_for(device.get("firmware_version"))}

    def status(self) -> dict[str, Any]:
        with self._usb_session() as (tr, _info):
            st = scopelab.parse_status(tr.control_in(scopelab.STATUS_REQUEST, 0, 0, 32))
        tbi, vri = st["time_base_index"], st["voltage_range_index"]
        st["time_base_label"] = (
            scopelab.TIME_BASE_LABELS[tbi] if 0 <= tbi < len(scopelab.TIME_BASE_LABELS) else None)
        st["voltage_range_label"] = (
            scopelab.VOLTAGE_RANGE_LABELS[vri]
            if 0 <= vri < len(scopelab.VOLTAGE_RANGE_LABELS) else None)
        st["read_at"] = _utc_now()
        st["source"] = self.origin
        return st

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

    def _read_cycle(self, tr, before: dict, cycle: str, timeout_s: float):
        if cycle == "any":
            cap = scopelab.read_capture(tr, timeout=timeout_s, sleep=self.sleep, clock=self.clock)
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
                      "Press Play/Pause or adjust the trigger, then retry.")
            cap = scopelab.read_capture(tr, timeout=remaining, sleep=self.sleep, clock=self.clock)
            cid = cap.header["capture_id"]
            if cid > before["capture_id"]:
                return cap, "started_after_request"
            if cid == before["capture_id"] and armed:
                return cap, "triggered_after_request"
            remaining = deadline - self.clock()
            if remaining <= 0:
                _fail("NOT_READY", "no new capture started before the timeout",
                      "Press Play/Pause or adjust the trigger, then retry.")
            self.sleep(1.2)

    def capture(self, cycle: str, timeout_s: float, note: str) -> CallToolResult:
        if self._count_captures() >= MAX_CAPTURES:
            _fail("STORE_FULL", f"the capture store already holds {MAX_CAPTURES} captures",
                  "Move or delete old captures manually; nothing is deleted automatically.")
        with self._usb_session() as (tr, info):
            before = scopelab.parse_status(tr.control_in(scopelab.STATUS_REQUEST, 0, 0, 32))
            if cycle == "new" and before["run_hold"] == 1:
                _fail("DEVICE_IN_HOLD", "device is in HOLD; no new ADC cycle can start",
                      "Press Play/Pause on the oscilloscope to leave HOLD, then retry.")
            cap, adc_cycle = self._read_cycle(tr, before, cycle, timeout_s)
            usb_read_at = _utc_now()
        header = cap.header
        cid = header["capture_id"]
        new_cycle = adc_cycle == "started_after_request"
        new_measurement = adc_cycle in ("started_after_request", "triggered_after_request")
        raw = cap.header_bytes + cap.data_bytes
        sha = hashlib.sha256(raw).hexdigest()
        same_ids = self._same_stored(sha)
        acquisition = {
            "source": self.origin, "usb_read_at": usb_read_at,
            "device_capture_id": cid, "adc_cycle": adc_cycle,
            "new_adc_cycle": new_cycle, "new_measurement": new_measurement,
            "same_device_capture_as": same_ids,
            "summary": acquisition_summary(
                adc_cycle, before["run_hold"], same_ids, self.origin),
            "device_status_before": {
                "run_hold_name": before["run_hold_name"],
                "capture_state_name": before["capture_state_name"],
                "sync_mode_name": before["sync_mode_name"],
            },
        }
        analyses, adc, phys, _volts = scopelab.analyze_capture(header, cap.data_bytes)
        stored_id, saved_warnings = self._store_capture(cap, info, note, acquisition, sha)
        answer = {
            "capture_id": stored_id,
            "acquisition": acquisition,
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
                scopelab.possible_gaps(header, phys)),
            "raw_settings": {name: header[name] for name in scopelab.HEADER_NAMES},
            "warnings": list(analyses["warnings"]) + saved_warnings,
            "samples": {
                "valid_count": len(adc),
                "hint": ("Call scope_get_samples(capture_id, start, count) to read "
                         "ADC, time_us and volts_est samples in chunks."),
            },
        }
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
                    scopelab._write_outputs(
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
                scopelab.write_atomic(
                    tmp, "capture.json",
                    json.dumps(doc, indent=2, ensure_ascii=False) + "\n", binary=False)
            record = {"id": cid, "origin": self.origin, "saved_at": saved_at,
                      "sha256": sha, "acquisition": acquisition, "note": note}
            scopelab.write_atomic(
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
        if len(raw) != scopelab.HEADER_SIZE + scopelab.BUFFER_SIZE * 2:
            _fail("STORED_CAPTURE_CORRUPT", "stored capture has a wrong size",
                  "Capture the device again.")
        if hashlib.sha256(raw).hexdigest() != (record.get("sha256") if isinstance(record, dict) else None):
            _fail("STORED_CAPTURE_CORRUPT", "stored capture sha256 does not match record.json",
                  "Capture the device again.")
        header_bytes, data = raw[:scopelab.HEADER_SIZE], raw[scopelab.HEADER_SIZE:]
        try:
            header = scopelab.parse_header(header_bytes)
            adc, phys = scopelab.decode_samples(header, data)
        except (scopelab.ProtocolError, scopelab.IntegrityError) as exc:
            _fail("STORED_CAPTURE_CORRUPT", f"stored capture is corrupt: {exc}",
                  "Capture the device again.")
        return record, header, adc, phys

    def measure(self, capture_id: str, baud: float | None) -> dict[str, Any]:
        record, header, adc, phys = self._load(capture_id)
        period_ns = scopelab.timing_info(header)["sample_period_ns"]
        period_us = period_ns / 1000.0 if period_ns is not None else None
        trigger = header["trigger_index"]
        gaps = scopelab.possible_gaps(header, phys)
        cc = scopelab.clock_check_info(header)
        warnings = []
        warning = scopelab.clock_check_warning(cc)
        if warning:
            warnings.append(warning)
        result = measure(adc, period_us, trigger, gaps,
                         lambda v: scopelab.volts_estimate(v, header), baud)
        return {
            "capture_id": capture_id, "source": "stored_capture",
            "original_source": record.get("origin"), "captured_at": record.get("saved_at"),
            "device_capture_id": header["capture_id"],
            "data_crc32": f"0x{header['data_crc32']:08x}",
            "new_measurement": False, "volts_calibrated": False,
            "method": "deterministic, all samples",
            "possible_gaps_after_index": gaps,
            "clock_check": cc, "clock_check_status": cc["status"],
            "warnings": warnings,
            "result": result,
        }

    def get_samples(self, capture_id: str, start: int, count: int,
                    columns: list[str]) -> dict[str, Any]:
        record, header, adc, phys = self._load(capture_id)
        total_valid = len(adc)
        if start >= total_valid:
            _fail("INVALID_RANGE", f"start {start} is past total_valid {total_valid}",
                  f"Use start between 0 and {total_valid - 1}.")
        actual = min(count, total_valid - start)
        last = start + actual - 1
        timing = scopelab.timing_info(header)
        period_ns = timing["sample_period_ns"]
        trigger = header["trigger_index"]
        gaps = scopelab.possible_gaps(header, phys)
        cc = scopelab.clock_check_info(header)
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
                answer["volts_est"] = [round(scopelab.volts_estimate(adc[i], header), 6)
                                       for i in range(start, start + actual)]
        return answer


def build_server(scope: Scope) -> MCPServer:
    server = MCPServer(name="scopelab", instructions=INSTRUCTIONS, version=SERVER_VERSION)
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
        return Path(base) / "scopelab" / "captures"
    return Path.home() / ".local" / "share" / "scopelab" / "captures"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scopelab_mcp.py",
                                     description="MCP server for the ScopeLab oscilloscope.")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--store", metavar="DIR", default=None)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if os.geteuid() == 0:
        print("error: refusing to run as root; run scopelab_mcp.py as a regular user",
              file=sys.stderr)
        return 1
    if args.host not in ALLOWED_HOSTS:
        print("error: --host must be 127.0.0.1, localhost or ::1; the server has no "
              "authentication, so expose it through the OpenAI tunnel instead of binding "
              "a non-loopback address", file=sys.stderr)
        return 1
    store = Path(args.store) if args.store else default_store_dir()
    server = build_server(Scope(store))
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
