#!/usr/bin/env python3
"""Host CLI for the OscilloAgent USB capture protocol (version 1)."""

import argparse
import contextlib
import ctypes
import datetime
import errno
import fcntl
import hashlib
import json
import os
import pwd
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path

# ---------------------------------------------------------------------------
# Errors


class OscilloAgentError(Exception):
    exit_code = 1


class UsageError(OscilloAgentError):
    exit_code = 1


class FileError(OscilloAgentError):
    exit_code = 1


class DeviceError(OscilloAgentError):
    exit_code = 2


class AccessDenied(DeviceError):
    exit_code = 2


class NotReady(OscilloAgentError):
    exit_code = 3


class Busy(OscilloAgentError):
    exit_code = 5


class TransportError(OscilloAgentError):
    exit_code = 4


class IntegrityError(OscilloAgentError):
    exit_code = 4


class ProtocolError(IntegrityError):
    exit_code = 4


class UnsupportedFirmware(OscilloAgentError):
    exit_code = 1


class SettingsUnverified(OscilloAgentError):
    exit_code = 4


class SettingsStateUnknown(OscilloAgentError):
    exit_code = 4


class AdcFault(OscilloAgentError):
    exit_code = 3

    def __init__(self, scan_error, recovery_level, message=None):
        self.scan_error = int(scan_error or 0)
        self.recovery_level = int(recovery_level or 0)
        if message is None:
            message = (
                f"ADC fault: scan_error {self.scan_error} "
                f"({DIAG_FAULT_KINDS.get(self.scan_error, 'unknown')}), "
                f"recovery_level {self.recovery_level}; no measurement is possible "
                "until the ADC recovers")
        super().__init__(message)


class InvalidSetting(UsageError):
    exit_code = 1


SETTINGS_REASONS = {
    1: "bad or expired token",
    2: "another transaction is pending",
    3: "unknown id",
    4: "value out of the absolute range",
    5: "staged mask does not match or is empty",
    6: "revision differs from the expected one (settings were changed meanwhile)",
    7: "value not allowed together with the other values",
    8: "FIT is active and the transaction does not name mode",
}


# Error 7 names the parameter; say what is allowed instead.
SETTINGS_COMBINATIONS = {
    1: "AUTO needs a time base up to 50ms/Div, SCAN one from 100ms/Div; "
       "NORM and SING work with every time base",
    2: "this voltage range does not exist with the resulting probe setting",
    5: "trigger level is outside the screen for the resulting trigger sensitivity",
    6: "trigger sensitivity is too large for the resulting trigger level",
    10: "trigger position is outside the limit of the resulting time base",
    13: "arming needs mode SING and RUN; restart needs RUN",
}


class SettingsRejected(OscilloAgentError):
    exit_code = 1

    def __init__(self, code, parameter_id=0, reason=None, message=None):
        self.code = int(code)
        self.parameter_id = int(parameter_id or 0)
        if reason is None:
            reason = SETTINGS_REASONS.get(self.code, f"error {self.code}")
            if self.code == 7 and self.parameter_id in SETTINGS_COMBINATIONS:
                reason += ": " + SETTINGS_COMBINATIONS[self.parameter_id]
        self.reason = reason
        self.parameter = SETTING_ID_NAMES.get(self.parameter_id)
        if message is None:
            where = f" parameter {self.parameter}" if self.parameter else ""
            message = f"settings rejected (code {self.code}{where}): {self.reason}"
        super().__init__(message)


class Stall(Exception):
    """The device answered a control request with STALL."""


LOCK_NAME = ".scopelab-mcp.lock"
USB_LOCK_TIMEOUT = 10.0


def default_lock_path():
    """Environment- and store-independent lock path for USB sessions."""
    uid = os.getuid()
    runtime = Path(f"/run/user/{uid}")
    try:
        if runtime.is_dir() and runtime.stat().st_uid == uid:
            return runtime / LOCK_NAME
    except OSError:
        pass
    return Path(pwd.getpwuid(uid).pw_dir) / LOCK_NAME


@contextlib.contextmanager
def usb_lock(path=None, timeout=USB_LOCK_TIMEOUT, clock=time.monotonic,
             sleep=time.sleep, busy_message=None):
    """Hold the exclusive cross-process USB lock for one session."""
    if path is None:
        path = default_lock_path()
    path = os.fspath(path)
    deadline = clock() + timeout
    fd = None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except InterruptedError:
                continue
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                remaining = deadline - clock()
                if remaining <= 0:
                    if busy_message is None:
                        raise Busy(
                            "oscilloscope is busy: another process holds the USB "
                            f"lock {path}; waited {timeout:g} s") from exc
                    raise Busy(busy_message) from exc
                sleep(min(0.05, remaining))
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


# ---------------------------------------------------------------------------
# USB transport (usbfs)

USBDEVFS_CONTROL = 0xC0185500 if ctypes.sizeof(ctypes.c_void_p) == 8 else 0xC0105500
USB_VENDOR = "0483"
USB_PRODUCT = "5720"
USB_PRODUCT_SUBSTR = "STM32 Mass Storage"

RULE_INSTALL_HINT = (
    "no permission to open the USB device; install host/70-oscilloagent.rules as root: "
    "sudo cp host/70-oscilloagent.rules /etc/udev/rules.d/ && "
    "sudo udevadm control --reload-rules && sudo udevadm trigger, "
    "then reconnect the oscilloscope"
)


class _UsbdevfsCtrlTransfer(ctypes.Structure):
    _fields_ = [
        ("bRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


assert ctypes.sizeof(_UsbdevfsCtrlTransfer) == (24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16)


def _read_sysfs_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read().strip()


class UsbfsTransport:
    """Vendor control transfers on endpoint 0 through Linux usbfs."""

    def __init__(self, path=None, sysfs_root="/sys/bus/usb/devices",
                 dev_root="/dev/bus/usb", bus=None, dev=None):
        self.sysfs_root = sysfs_root
        self.dev_root = dev_root
        self.bus = bus
        self.dev = dev
        if path is None and bus is not None and dev is not None:
            path = os.path.join(dev_root, f"{int(bus):03d}", f"{int(dev):03d}")
        self.path = path
        self._fd = None

    @classmethod
    def discover(cls, sysfs_root="/sys/bus/usb/devices", dev_root="/dev/bus/usb"):
        """Return matching (bus, dev, product, path) tuples from sysfs."""
        found = []
        try:
            entries = sorted(os.listdir(sysfs_root))
        except OSError as exc:
            raise DeviceError(f"cannot read sysfs USB devices {sysfs_root}: {exc}") from exc
        for entry in entries:
            base = os.path.join(sysfs_root, entry)
            if not os.path.isdir(base):
                continue
            try:
                vid = _read_sysfs_text(os.path.join(base, "idVendor")).lower()
                pid = _read_sysfs_text(os.path.join(base, "idProduct")).lower()
                product = _read_sysfs_text(os.path.join(base, "product"))
                bus = int(_read_sysfs_text(os.path.join(base, "busnum")))
                dev = int(_read_sysfs_text(os.path.join(base, "devnum")))
            except (OSError, ValueError):
                continue
            if vid != USB_VENDOR or pid != USB_PRODUCT:
                continue
            if USB_PRODUCT_SUBSTR not in product:
                continue
            path = os.path.join(dev_root, f"{bus:03d}", f"{dev:03d}")
            found.append((bus, dev, product, path))
        return found

    def open(self):
        if self._fd is not None:
            return self
        if not self.path:
            raise DeviceError("USB device path is not set")
        try:
            self._fd = os.open(self.path, os.O_RDWR)
        except PermissionError as exc:
            raise AccessDenied(RULE_INSTALL_HINT) from exc
        except FileNotFoundError as exc:
            raise DeviceError(f"USB device node not found: {self.path}") from exc
        except OSError as exc:
            if exc.errno == errno.EACCES:
                raise AccessDenied(RULE_INSTALL_HINT) from exc
            raise TransportError(f"cannot open USB device {self.path}: {exc.strerror or exc}") from exc
        return self

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def control_in(self, request, value=0, index=0, length=0, timeout_ms=2000):
        if self._fd is None:
            raise TransportError("USB device is not open")
        buf = ctypes.create_string_buffer(max(length, 1))
        xfer = _UsbdevfsCtrlTransfer()
        xfer.bRequestType = 0xC0
        xfer.bRequest = request
        xfer.wValue = value
        xfer.wIndex = index
        xfer.wLength = length
        xfer.timeout = timeout_ms
        xfer.data = ctypes.addressof(buf)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.ioctl.restype = ctypes.c_int
        libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
        ctypes.set_errno(0)
        res = libc.ioctl(self._fd, USBDEVFS_CONTROL, ctypes.byref(xfer))
        if res < 0:
            err = ctypes.get_errno()
            if err == errno.EPIPE:
                raise Stall()
            if err == errno.ENODEV or err == errno.ESHUTDOWN:
                raise TransportError("USB device disconnected during control transfer")
            if err == errno.ETIMEDOUT:
                raise TransportError("USB control transfer timed out")
            if err == errno.EACCES:
                raise AccessDenied(RULE_INSTALL_HINT)
            raise TransportError(f"USB control transfer failed: {os.strerror(err)} (errno {err})")
        n = min(int(res), length)
        return buf.raw[:n]


# ---------------------------------------------------------------------------
# Protocol parsing

INFO_REQUEST = 0x51
STATUS_REQUEST = 0x52
CAPTURE_REQUEST = 0x53
DIAG_REQUEST = 0x54
SETTINGS_REQUEST = 0x55
CAPS_REQUEST = 0x56
STAGE_REQUEST = 0x57
COMMIT_REQUEST = 0x58

MAGIC_INFO = b"SCLP"
MAGIC_STATUS = b"SCST"
MAGIC_HEADER = b"SCAP"
MAGIC_DIAG = b"SCFD"
PROTOCOL_VERSION = 1
HEADER_SIZE = 128
DIAG_SIZE = 128
DIAG_VERSION = 1
BUFFER_SIZE = 3072
BLOCK_SIZE = 1024
BLOCK_COUNT = 6


def crc32(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def parse_info(data):
    if len(data) != 64:
        raise ProtocolError(f"INFO response has {len(data)} bytes, expected 64")
    if data[0:4] != MAGIC_INFO:
        raise ProtocolError(f"INFO magic is {data[0:4]!r}, expected b'SCLP'")
    version, length = struct.unpack_from("<HH", data, 4)
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"unsupported INFO protocol version {version}")
    if length != 64:
        raise ProtocolError(f"INFO length field is {length}, expected 64")
    fw_raw = data[8:24]
    fw = fw_raw.split(b"\0", 1)[0].decode("ascii", errors="replace")
    app_sig, lib_sig = struct.unpack_from("<II", data, 24)
    (header_size, buffer_size, block_size, block_count) = struct.unpack_from("<HHHH", data, 32)
    if header_size != HEADER_SIZE:
        raise ProtocolError(f"INFO capture header size is {header_size}, expected 128")
    if buffer_size != BUFFER_SIZE:
        raise ProtocolError(f"INFO buffer size is {buffer_size}, expected 3072")
    if block_size != BLOCK_SIZE:
        raise ProtocolError(f"INFO block size is {block_size}, expected 1024")
    if block_count != BLOCK_COUNT:
        raise ProtocolError(f"INFO block count is {block_count}, expected 6")
    return {
        "magic": "SCLP",
        "protocol_version": version,
        "length": length,
        "firmware_version": fw,
        "app_signature": app_sig,
        "lib_signature": lib_sig,
        "capture_header_size": header_size,
        "buffer_size": buffer_size,
        "block_size": block_size,
        "block_count": block_count,
        "readonly_config": bool(data[40]),
    }


CAPTURE_STATES = {0: "none", 1: "sampling", 2: "ready"}
SCAN_MODES = {0: "idle", 1: "pre-fetch", 2: "trigger search", 3: "post-fetch"}
SYNC_MODES = {0: "AUTO", 1: "NORM", 2: "SING", 3: "SCAN", 4: "FIT"}
STACK_STATES = {0: "ok", 1: "low", 2: "guard damaged", 3: "unavailable"}


def parse_status(data):
    if len(data) != 32:
        raise ProtocolError(f"STATUS response has {len(data)} bytes, expected 32")
    if data[0:4] != MAGIC_STATUS:
        raise ProtocolError(f"STATUS magic is {data[0:4]!r}, expected b'SCST'")
    version = struct.unpack_from("<H", data, 4)[0]
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"unsupported STATUS protocol version {version}")
    capture_state = data[6]
    scan_mode = data[7]
    capture_id = struct.unpack_from("<I", data, 8)[0]
    run_hold = data[12]
    sync_mode = data[13]
    time_base_index = data[14]
    voltage_range_index = data[15]
    remaining_hold, dma_remaining = struct.unpack_from("<HH", data, 16)
    stack_unused = struct.unpack_from("<H", data, 20)[0]
    stack_state = data[22]
    buffer_segment = data[23]
    dma_errors, scan_stalls = struct.unpack_from("<HH", data, 24)
    return {
        "magic": "SCST",
        "protocol_version": version,
        "capture_state": capture_state,
        "capture_state_name": CAPTURE_STATES.get(capture_state, "unknown"),
        "scan_mode": scan_mode,
        "scan_mode_name": SCAN_MODES.get(scan_mode, "unknown"),
        "capture_id": capture_id,
        "run_hold": run_hold,
        "run_hold_name": "hold" if run_hold else "run",
        "sync_mode": sync_mode,
        "sync_mode_name": SYNC_MODES.get(sync_mode, "unknown"),
        "time_base_index": time_base_index,
        "voltage_range_index": voltage_range_index,
        "remaining_hold_ms": remaining_hold,
        "dma_remaining": dma_remaining,
        "stack_unused_bytes": stack_unused,
        "stack_state": stack_state,
        "stack_state_name": STACK_STATES.get(stack_state, "unknown"),
        "buffer_segment": buffer_segment,
        "dma_errors": dma_errors,
        "scan_stalls": scan_stalls,
    }


DIAG_FAULT_KINDS = {0: "none", 1: "dma_error", 2: "stall",
                    3: "adc_calibration_failed"}
DIAG_OUTCOMES = {0: "open", 1: "closed_level_1", 2: "closed_level_2",
                 3: "closed_level_3"}
DIAG_PLACES = {0: "none", 1: "ADC_Start wait", 2: "Scan_Check",
               3: "stop (Scan_Tick)", 4: "DMA interrupt",
               5: "ADC1 calibration"}


def parse_diag(data):
    if len(data) != DIAG_SIZE:
        raise ProtocolError(f"DIAG response has {len(data)} bytes, expected 128")
    if data[0:4] != MAGIC_DIAG:
        raise ProtocolError(f"DIAG magic is {data[0:4]!r}, expected b'SCFD'")
    version, size = struct.unpack_from("<HH", data, 4)
    if version != DIAG_VERSION:
        raise ProtocolError(f"unsupported DIAG version {version}")
    if size != DIAG_SIZE:
        raise ProtocolError(f"DIAG size field is {size}, expected 128")
    stored_crc = struct.unpack_from("<I", data, 124)[0]
    calc_crc = crc32(data[0:124])
    if stored_crc != calc_crc:
        raise ProtocolError(
            f"DIAG CRC mismatch: stored 0x{stored_crc:08x}, "
            f"calculated 0x{calc_crc:08x}")
    d = {"magic": "SCFD", "protocol_version": version, "size": size}
    (d["episodes"], d["episodes_closed_level1"], d["episodes_closed_level2"],
     d["episodes_closed_level3"], d["episodes_reached_level3"],
     d["starts_level3"], d["dma_errors"], d["scan_stalls"]) = \
        struct.unpack_from("<8H", data, 8)
    (d["open_level"], d["record_valid"], d["fault_kind"],
     d["outcome"]) = struct.unpack_from("<4B", data, 24)
    (d["capture_id"], d["uptime_ms"]) = struct.unpack_from("<II", data, 28)
    (d["time_base_index"], d["previous_time_base_index"], d["scan_mode"],
     d["place"]) = struct.unpack_from("<4B", data, 36)
    (d["since_set_base_ms"], d["scan_samples"],
     d["scan_period_cycles"]) = struct.unpack_from("<III", data, 40)
    (d["adc1_sr_first"], d["adc1_sr_second"]) = struct.unpack_from("<HH", data, 52)
    (d["adc1_cr1"], d["adc1_cr2"], d["adc1_sqr3"], d["dma_isr"],
     d["dma_ccr1"]) = struct.unpack_from("<5I", data, 56)
    (d["dma_cndtr_first"], d["dma_cndtr_second"]) = \
        struct.unpack_from("<HH", data, 76)
    (d["dma_cpar1"], d["dma_cmar1"], d["rcc_cfgr"], d["rcc_apb2enr"]) = \
        struct.unpack_from("<4I", data, 80)
    (d["rcc_ahbenr"], d["rcc_apb2rstr_low"]) = struct.unpack_from("<HH", data, 96)
    (d["tim1_cr1"], d["tim1_sr"], d["tim1_psc"], d["tim1_arr"],
     d["tim1_ccr1"], d["tim1_cnt_first"], d["tim1_cnt_second"],
     d["tim1_ccer"], d["tim1_ccmr1"], d["tim1_bdtr"]) = \
        struct.unpack_from("<10H", data, 100)
    (d["read_gap_cycles"], d["adc_calibration_timeouts"]) = \
        struct.unpack_from("<HH", data, 120)
    d["crc32"] = stored_crc
    d["fault_kind_name"] = DIAG_FAULT_KINDS.get(d["fault_kind"], "unknown")
    d["outcome_name"] = DIAG_OUTCOMES.get(d["outcome"], "unknown")
    d["place_name"] = DIAG_PLACES.get(d["place"], "unknown")
    eoc_first = bool(d["adc1_sr_first"] & 0x2)
    eoc_second = bool(d["adc1_sr_second"] & 0x2)
    cndtr_unchanged = d["dma_cndtr_first"] == d["dma_cndtr_second"]
    same_period = d["scan_period_cycles"] > 0
    if d["record_valid"]:
        if d["fault_kind"] == 3:
            # no scan ran: the DMA and EOC fields say nothing about a cause
            finding = "adc_calibration_failed"
        elif cndtr_unchanged and eoc_first and eoc_second:
            finding = "dma_not_fetching"
        elif (cndtr_unchanged and not eoc_first and not eoc_second
              and same_period
              # a stall already waited for more than 2 periods without a sample,
              # and EOC stays set until DR is read: clear means no conversion
              and (d["fault_kind"] == 2 or
                   d["read_gap_cycles"] >= 2 * d["scan_period_cycles"])):
            finding = "adc_not_converting"
        else:
            finding = "undetermined"
    else:
        finding = "undetermined"
    d["finding"] = finding
    return d


def read_diag(transport, which):
    if which not in (0, 1):
        raise UsageError(f"invalid DIAG index {which!r}, expected 0 or 1")
    try:
        raw = transport.control_in(DIAG_REQUEST, 0, which, DIAG_SIZE)
    except Stall:
        return None
    return parse_diag(raw)


HEADER_NAMES = [
    "magic", "protocol_version", "header_size", "capture_id", "data_crc32",
    "buffer_size", "valid_samples", "first_index", "trigger_index",
    "segment_size", "significant_bits", "trigger_kind", "flags", "rcc_cfgr",
    "tim1_psc", "tim1_arr", "tim1_ccr1", "tim1_cr1",
    "adc1_cr1", "adc1_cr2", "adc1_smpr1", "adc1_smpr2", "adc1_sqr1", "adc1_sqr3",
    "range_switches", "tim2_ccr4", "tim2_arr", "v0", "vt", "vs", "km",
    "y_posm", "y_posn", "offset_calibration", "range_calibration",
    "time_base_index", "voltage_range_index", "attenuator", "sync_mode",
    "trigger_slope", "calibration_source", "microvolts_per_pixel",
    "nanoseconds_per_pixel", "trigger_threshold1", "trigger_threshold2",
    "dma_ccr1", "dma_cndtr", "usb_requests", "trigger_position_menu",
    "run_hold", "reserved_119", "reserved_120", "clock_check", "clock_excess",
    "header_crc32",
]

REGISTER_NAMES = [
    "rcc_cfgr", "tim1_psc", "tim1_arr", "tim1_ccr1", "tim1_cr1",
    "adc1_cr1", "adc1_cr2", "adc1_smpr1", "adc1_smpr2", "adc1_sqr1", "adc1_sqr3",
    "dma_ccr1", "dma_cndtr",
]


def parse_header(data):
    if len(data) != HEADER_SIZE:
        raise ProtocolError(f"capture header has {len(data)} bytes, expected 128")
    h = {}
    h["magic"] = data[0:4].decode("ascii", errors="replace")
    if data[0:4] != MAGIC_HEADER:
        raise ProtocolError(f"capture header magic is {data[0:4]!r}, expected b'SCAP'")
    (h["protocol_version"], h["header_size"]) = struct.unpack_from("<HH", data, 4)
    if h["protocol_version"] != PROTOCOL_VERSION:
        raise ProtocolError(
            f"unsupported capture header protocol version {h['protocol_version']}")
    if h["header_size"] != HEADER_SIZE:
        raise ProtocolError(f"capture header size field is {h['header_size']}, expected 128")
    (h["capture_id"], h["data_crc32"]) = struct.unpack_from("<II", data, 8)
    (h["buffer_size"], h["valid_samples"], h["first_index"], h["trigger_index"],
     h["segment_size"]) = struct.unpack_from("<HHHHH", data, 16)
    (h["significant_bits"], h["trigger_kind"]) = struct.unpack_from("<BB", data, 26)
    (h["flags"], h["rcc_cfgr"]) = struct.unpack_from("<II", data, 28)
    (h["tim1_psc"], h["tim1_arr"], h["tim1_ccr1"], h["tim1_cr1"]) = \
        struct.unpack_from("<HHHH", data, 36)
    (h["adc1_cr1"], h["adc1_cr2"], h["adc1_smpr1"], h["adc1_smpr2"],
     h["adc1_sqr1"], h["adc1_sqr3"]) = struct.unpack_from("<IIIIII", data, 44)
    (h["range_switches"], h["tim2_ccr4"], h["tim2_arr"], h["v0"], h["vt"], h["vs"],
     h["km"], h["y_posm"]) = struct.unpack_from("<HHHHHHHH", data, 68)
    h["y_posn"] = struct.unpack_from("<h", data, 84)[0]
    (h["offset_calibration"], h["range_calibration"]) = struct.unpack_from("<HH", data, 86)
    (h["time_base_index"], h["voltage_range_index"], h["attenuator"], h["sync_mode"],
     h["trigger_slope"], h["calibration_source"]) = struct.unpack_from("<6B", data, 90)
    (h["microvolts_per_pixel"], h["nanoseconds_per_pixel"]) = struct.unpack_from("<II", data, 96)
    (h["trigger_threshold1"], h["trigger_threshold2"]) = struct.unpack_from("<hh", data, 104)
    h["dma_ccr1"] = struct.unpack_from("<I", data, 108)[0]
    (h["dma_cndtr"], h["usb_requests"], h["trigger_position_menu"]) = \
        struct.unpack_from("<HHH", data, 112)
    (h["run_hold"], h["reserved_119"]) = struct.unpack_from("<BB", data, 118)
    h["reserved_120"] = struct.unpack_from("<I", data, 120)[0]
    h["clock_check"] = data[119]
    h["clock_excess"] = struct.unpack_from("<i", data, 120)[0]
    h["header_crc32"] = struct.unpack_from("<I", data, 124)[0]

    stored_crc = h["header_crc32"]
    calc_crc = crc32(data[0:124])
    if stored_crc != calc_crc:
        raise ProtocolError(
            f"header CRC mismatch: stored 0x{stored_crc:08x}, calculated 0x{calc_crc:08x}")
    if h["buffer_size"] != BUFFER_SIZE:
        raise ProtocolError(f"header buffer size is {h['buffer_size']}, expected 3072")
    if h["segment_size"] != BLOCK_SIZE:
        raise ProtocolError(f"header segment size is {h['segment_size']}, expected 1024")
    if h["significant_bits"] != 12:
        raise ProtocolError(f"header significant bits is {h['significant_bits']}, expected 12")
    if h["valid_samples"] > BUFFER_SIZE:
        raise ProtocolError(
            f"header valid samples {h['valid_samples']} exceeds buffer size 3072")
    if h["first_index"] >= BUFFER_SIZE:
        raise ProtocolError(f"header first_index {h['first_index']} is out of range")
    if not (h["trigger_index"] < h["valid_samples"]):
        raise ProtocolError(
            f"header trigger index {h['trigger_index']} is not below valid samples "
            f"{h['valid_samples']}")
    if h["dma_cndtr"] != 0:
        raise ProtocolError(f"header DMA remaining count is {h['dma_cndtr']}, expected 0")
    if (h["capture_id"] & 0xFFFF) == 0:
        raise ProtocolError("header capture ID low half (id16) is zero")
    return h


class Capture:
    def __init__(self, header_bytes, data_bytes, header):
        self.header_bytes = header_bytes
        self.data_bytes = data_bytes
        self.header = header


def _read_status_or_none(transport):
    try:
        raw = transport.control_in(STATUS_REQUEST, 0, 0, 32)
        return parse_status(raw)
    except Exception:
        return None


def _status_advice(transport, baseline=None):
    try:
        raw = transport.control_in(STATUS_REQUEST, 0, 0, 32)
        st = parse_status(raw)
    except Exception as exc:  # status is only extra diagnostic text here
        return f"STATUS unavailable ({exc})"
    text = (
        f"capture state {st['capture_state_name']} ({st['capture_state']}), "
        f"scan mode {st['scan_mode_name']} ({st['scan_mode']}), "
        f"sync {st['sync_mode_name']} ({st['sync_mode']}), "
        f"{st['run_hold_name']}, remaining hold {st['remaining_hold_ms']} ms, "
        f"DMA remaining {st['dma_remaining']}, capture ID {st['capture_id']}, "
        f"DMA errors {st['dma_errors']}, scan stalls {st['scan_stalls']}"
    )
    grew = baseline is not None and (
        st["dma_errors"] != baseline[0] or st["scan_stalls"] != baseline[1])
    if st["dma_errors"] or st["scan_stalls"] or grew:
        text += (
            f"; device counters since power-on: DMA errors {st['dma_errors']}, "
            f"scan stalls {st['scan_stalls']}")
        if grew:
            text += (
                f" (grew during the wait: DMA errors {baseline[0]} -> "
                f"{st['dma_errors']}, scan stalls {baseline[1]} -> {st['scan_stalls']})")
        text += (
            "; run 'oscilloagent.py diag' (MCP tool scope_diagnostics) for the "
            "recovery diagnostics")
    if st["sync_mode"] in (1, 2) and st["scan_mode"] == 2:
        advice = (
            f"no trigger found in {st['sync_mode_name']} mode "
            "(NORM/SING without trigger); adjust the trigger or press HOLD")
    elif st["run_hold"] == 1:
        advice = "device is in HOLD; press RUN to start a capture"
    elif st["sync_mode"] == 3:
        advice = "SCAN may still be running; press HOLD to freeze the capture"
    else:
        advice = "capture is still sampling; wait or press HOLD to freeze it"
    return f"{text}; advice: {advice}"


def _capture_id_before(a, b):
    """True when capture ID a is older than b, modulo 2^32."""
    return ((a - b) & 0xFFFFFFFF) > 0x7FFFFFFF


def read_capture(transport, timeout=10.0, sleep=time.sleep, clock=time.monotonic,
                 min_capture_id=None):
    """Read one consistent capture, retrying at most 3 attempts."""
    start = clock()
    failures = []
    wait_counters = None
    for attempt in range(1, 4):
        # Header request with value 0: STALL means "no capture ready yet".
        header_bytes = None
        header = None
        header_failure = None
        while True:
            while True:
                try:
                    header_bytes = transport.control_in(CAPTURE_REQUEST, 0, 0, HEADER_SIZE)
                except Stall:
                    if wait_counters is None:
                        st = _read_status_or_none(transport)
                        if st is not None:
                            wait_counters = (st["dma_errors"], st["scan_stalls"])
                    if clock() - start >= timeout:
                        raise NotReady(
                            f"capture not ready after {timeout:g} s: "
                            f"{_status_advice(transport, wait_counters)}")
                    sleep(0.25)
                    continue
                break
            try:
                if len(header_bytes) != HEADER_SIZE:
                    raise ProtocolError(
                        f"short header: {len(header_bytes)} of {HEADER_SIZE} bytes")
                header = parse_header(header_bytes)
            except ProtocolError as exc:
                header_failure = str(exc)
                break
            if (min_capture_id is not None
                    and _capture_id_before(header["capture_id"], min_capture_id)):
                if clock() - start >= timeout:
                    raise NotReady(
                        f"capture not ready after {timeout:g} s: the device still "
                        f"holds capture ID {header['capture_id']}, older than the "
                        f"required {min_capture_id}; "
                        f"{_status_advice(transport, wait_counters)}")
                # A header request renews the hold of the finished capture, so asking
                # for it again and again would keep the next scan from starting.
                # STATUS does not: wait with it until a later capture is ready.
                while clock() - start < timeout:
                    sleep(0.1)
                    st = _read_status_or_none(transport)
                    if st is None or (
                            st["capture_state"] == 2
                            and not _capture_id_before(st["capture_id"], min_capture_id)):
                        break
                continue
            break
        if header_failure is not None:
            failures.append(f"attempt {attempt}: {header_failure}")
            continue

        failure = None
        try:
            id16 = header["capture_id"] & 0xFFFF
            blocks = []
            for n in range(1, BLOCK_COUNT + 1):
                try:
                    blk = transport.control_in(CAPTURE_REQUEST, id16, n, BLOCK_SIZE)
                except Stall:
                    raise ProtocolError(f"data block {n} STALLed (capture changed or not ready)")
                if len(blk) != BLOCK_SIZE:
                    raise ProtocolError(
                        f"short data block {n}: {len(blk)} of {BLOCK_SIZE} bytes")
                blocks.append(blk)
            data = b"".join(blocks)
            try:
                header2 = transport.control_in(CAPTURE_REQUEST, id16, 0, HEADER_SIZE)
            except Stall:
                raise ProtocolError("final header request STALLed")
            if len(header2) != HEADER_SIZE:
                raise ProtocolError(
                    f"short final header: {len(header2)} of {HEADER_SIZE} bytes")
            if header2 != header_bytes:
                raise ProtocolError(
                    "header changed between start and end of read "
                    f"(capture ID {header['capture_id']} -> "
                    f"{struct.unpack_from('<I', header2, 8)[0] if len(header2) >= 12 else '?'})")
            calc = crc32(data)
            if calc != header["data_crc32"]:
                raise ProtocolError(
                    f"data CRC mismatch: header 0x{header['data_crc32']:08x}, "
                    f"calculated 0x{calc:08x}")
            decode_samples(header, data)  # 12-bit range check before returning
            return Capture(header_bytes, data, header)
        except (ProtocolError, IntegrityError, Stall) as exc:
            failure = str(exc)
            failures.append(f"attempt {attempt}: {failure}")
        # Transport errors (disconnect, timeout) propagate immediately.
    raise IntegrityError(
        "capture failed after 3 attempts: " + "; ".join(failures))


# ---------------------------------------------------------------------------
# Decoding and interpretation

FLAG_NAMES = {
    0: "settings_changed_during_capture",
    1: "continuity_unknown",
    2: "trigger_overwritten",
    3: "usb_requests_during_sampling",
    4: "fewer_valid_samples",
}

TRIGGER_KINDS = {
    0: "unknown",
    1: "edge",
    2: "forced_auto",
    3: "hold_scan",
}

SLOPES = {0: "rising", 1: "falling"}

ATTENUATORS = {0: "x1", 1: "x10"}

CALIBRATION_SOURCES = {
    0: "built-in defaults",
    1: "changed in the menu",
    2: "possibly loaded from flash or SD",
}

# Labels from DS0201_APP/source/Menu.c: Item_T and Item_V, whitespace trimmed.
TIME_BASE_LABELS = [
    "1us/Div", "2us/Div", "5us/Div", "10us/Div", "20us/Div", "50us/Div",
    "100us/Div", "200us/Div", "500us/Div", "1ms/Div", "2ms/Div",
    "5ms/Div", "10ms/Div", "20ms/Div", "50ms/Div", "100ms/Div", "200ms/Div",
    "500ms/Div", "1s/Div", "2s/Div", "5s/Div", "10s/Div",
]

VOLTAGE_RANGE_LABELS = [
    "10mV/Div", "20mV/Div", "50mV/Div", "0.1V/Div", "0.2V/Div", "0.5V/Div",
    "1V/Div", "2V/Div", "5V/Div", "10V/Div",
    "0.2V/Div", "0.5V/Div", "1V/Div", "2V/Div", "5V/Div", "10V/Div",
    "20V/Div", "50V/Div", "100V/Div", "-GND-",
]

# Labels and tables from DS0201_APP/source/Menu.c and Function.c.
OUTPUT_FREQUENCY_LABELS = [
    "1MHz", "500kHz", "200kHz", "100kHz", "50kHz", "20kHz", "10kHz", "5kHz",
    "2kHz", "1kHz", "500Hz", "200Hz", "100Hz", "50Hz", "20Hz", "10Hz",
]
MEASURE_LABELS = [
    "Freq", "Duty", "Vrms", "Vavg", "Vpp", "DC V", "Vmin", "Vmax",
]
V_SCALE = [
    400, 800, 2000, 4000, 8000, 20000, 40000, 80000, 200000, 400000,
    8000, 20000, 40000, 80000, 200000, 400000, 800000, 2000000, 4000000, 0,
]
SCAN_PSC = [11, 11, 11, 11, 11, 15, 15, 15, 15, 15, 15,
            31, 63, 63, 127, 255, 255, 255, 511, 511, 511, 1023]
SCAN_ARR = [6, 6, 6, 6, 6, 8, 17, 35, 89, 179, 359,
            449, 449, 899, 1124, 1124, 2249, 5624, 5624, 11249, 28124, 28124]
KS_TABLE = [29860, 14930, 5972, 2986, 1493] + [1024] * 17

# From DS0201_APP/source/Menu.c Km[0..18]: voltage compensating factor K = Km/4096.
KM_TABLE = [2956, 1478, 591, 296, 1114, 446, 223, 1157, 463, 231,
            1452, 581, 290, 1082, 433, 216, 1048, 419, 210]

# DSO Nano V1.3A front end: R1 = R2 = 510k, multiplexer shunts across R2.
_R1_OHM = 510_000.0
_R2_OHM = 510_000.0
_RANGE_SHUNTS = {
    0: None, 1: None, 2: None, 3: None,          # x1 10mV..0.1V
    4: 39_000.0, 5: 39_000.0, 6: 39_000.0,       # x1 0.2/0.5/1V
    7: 3_300.0, 8: 3_300.0, 9: 3_300.0,          # x1 2/5/10V
    10: None, 11: None, 12: None,                # x10 0.2/0.5/1V
    13: 75_000.0, 14: 75_000.0, 15: 75_000.0,    # x10 2/5/10V
    16: 6_800.0, 17: 6_800.0, 18: 6_800.0,       # x10 20/50/100V
}
_AMP_GAIN = 1.0 + 1100.0 / 270.0
_ADC_FULL_SCALE_V = 3.0
_ADC_CODES = 4096.0


def _check_range_index(range_index):
    if not isinstance(range_index, int) or isinstance(range_index, bool) \
            or not 0 <= range_index < len(KM_TABLE):
        raise InvalidSetting(
            f"range_index {range_index!r} is out of range 0..{len(KM_TABLE) - 1}")
    return range_index


def connector_counts_per_volt(range_index):
    """ADC counts per volt AT THE INPUT CONNECTOR (before the probe tip)."""
    ri = _check_range_index(range_index)
    shunt = _RANGE_SHUNTS[ri]
    if shunt is None:
        shunt_total = _R2_OHM
    else:
        shunt_total = _R2_OHM * shunt / (_R2_OHM + shunt)
    divider = shunt_total / (shunt_total + _R1_OHM)
    return divider * _AMP_GAIN * _ADC_CODES / _ADC_FULL_SCALE_V


def zero_adc_code(range_index, ground_px):
    """ADC code at 0 V at the connector for the ground position (pixels)."""
    ri = _check_range_index(range_index)
    return 2048.0 - (ground_px - 120.0) * _ADC_CODES / KM_TABLE[ri]


def input_window_volts(range_index, ground_px):
    """(v_min, v_max) at the input connector keeping the ADC code in 0..4095."""
    cpv = connector_counts_per_volt(range_index)
    zero = zero_adc_code(range_index, ground_px)
    return (zero - 4095.0) / cpv, zero / cpv


def displayed_volts_per_connector_volt(range_index):
    """What the device displays per volt at the input connector."""
    ri = _check_range_index(range_index)
    return (connector_counts_per_volt(ri) * KM_TABLE[ri] * V_SCALE[ri]
            / 4096e6)

MAGIC_SETTINGS = b"SCSE"
MAGIC_CAPS = b"SCPB"
MAGIC_ACK = b"A"
SETTINGS_VERSION = 1
SETTINGS_SIZE = 64
CAPS_SIZE = 64
ACK_SIZE = 16

SYNC_MODE_NAMES = {0: "AUTO", 1: "NORM", 2: "SING", 3: "SCAN", 4: "FIT"}
RUN_NAMES = {0: "RUN", 1: "HOLD"}
SETTING_SOURCES = {0: "start-up", 1: "keys", 2: "remote", 3: "device"}
TRANSACTION_STATES = {0: "none", 1: "pending", 2: "applied", 3: "rejected"}
SETTING_ID_NAMES = {
    1: "mode", 2: "voltage_range", 3: "time_base", 4: "ground_position_px",
    5: "trigger_level_px", 6: "trigger_sensitivity_px", 7: "trigger_slope",
    8: "probe", 9: "run", 10: "trigger_position_px", 11: "output_frequency",
    12: "measure_display", 13: "action",
}
SETTING_NAME_IDS = {v: k for k, v in SETTING_ID_NAMES.items()}
ALLOWED_SETTING_NAMES = [
    "mode", "voltage_range", "time_base", "ground_position_px",
    "trigger_level_px", "trigger_level_v", "trigger_sensitivity_px",
    "trigger_slope", "probe", "run", "trigger_position_px",
    "output_frequency", "measure_display",
]


def time_base_sample_period_ns(index):
    if not isinstance(index, int) or not 0 <= index < len(TIME_BASE_LABELS):
        raise InvalidSetting(f"time base index {index!r} is out of range 0..21")
    if index <= 4:
        return 84.0 / 72e6 * 1e9
    ticks = (SCAN_PSC[index] + 1) * (SCAN_ARR[index] + 1)
    return ticks / 72e6 * 1e9


def time_base_full_buffer_s(index):
    return time_base_sample_period_ns(index) * BUFFER_SIZE / 1e9


def ks_limit(time_base_index):
    k = KS_TABLE[time_base_index]
    return (3050 if k > 3050 else k) // 25 * 25


def settings_to_human(values):
    v = list(values)
    if len(v) != 13:
        raise ProtocolError(f"settings value table has {len(v)} entries, expected 13")
    tbi = v[2]
    vri = v[1]
    vs = v[5]
    v0 = v[3]
    vt = v[4]
    scale = V_SCALE[vri] if 0 <= vri < len(V_SCALE) else 0
    period_ns = time_base_sample_period_ns(tbi) if 0 <= tbi < len(TIME_BASE_LABELS) else None
    tb_label = TIME_BASE_LABELS[tbi] if 0 <= tbi < len(TIME_BASE_LABELS) else None
    range_label = (VOLTAGE_RANGE_LABELS[vri]
                   if 0 <= vri < len(VOLTAGE_RANGE_LABELS) else None)
    return {
        "mode": SYNC_MODE_NAMES.get(v[0], "unknown"),
        "run": RUN_NAMES.get(v[8], "unknown"),
        # same names and values as the settings that can be set
        "time_base": tb_label,
        "voltage_range": range_label,
        "time_base_label": tb_label,
        "time_base_index": tbi,
        "voltage_range_label": range_label,
        "voltage_range_index": vri,
        "probe": ATTENUATORS.get(v[7], "unknown"),
        "trigger_slope": SLOPES.get(v[6], "unknown"),
        "ground_position_px": v0,
        "trigger_level_px": vt,
        "trigger_level_v": (vt - v0) * scale / 1e6 if scale else None,
        "trigger_sensitivity_px": vs,
        "trigger_position_px": v[9] - BUFFER_SIZE,
        "output_frequency": (OUTPUT_FREQUENCY_LABELS[v[10]]
                             if 0 <= v[10] < len(OUTPUT_FREQUENCY_LABELS) else None),
        "measure_display": (MEASURE_LABELS[v[11]]
                            if 0 <= v[11] < len(MEASURE_LABELS) else None),
        "sample_period_ns": period_ns,
        "full_buffer_s": period_ns * BUFFER_SIZE / 1e9 if period_ns is not None else None,
    }


def parse_settings(data):
    if len(data) != SETTINGS_SIZE:
        raise ProtocolError(f"SETTINGS response has {len(data)} bytes, expected 64")
    if data[0:4] != MAGIC_SETTINGS:
        raise ProtocolError(f"SETTINGS magic is {data[0:4]!r}, expected b'SCSE'")
    version, size = struct.unpack_from("<HH", data, 4)
    if version != SETTINGS_VERSION:
        raise ProtocolError(f"unsupported SETTINGS version {version}")
    if size != SETTINGS_SIZE:
        raise ProtocolError(f"SETTINGS size field is {size}, expected 64")
    stored_crc = struct.unpack_from("<I", data, 60)[0]
    calc_crc = crc32(data[0:60])
    if stored_crc != calc_crc:
        raise ProtocolError(
            f"SETTINGS CRC mismatch: stored 0x{stored_crc:08x}, "
            f"calculated 0x{calc_crc:08x}")
    revision = struct.unpack_from("<H", data, 8)[0]
    source = data[10]
    state = data[11]
    sequence = struct.unpack_from("<H", data, 12)[0]
    error = data[14]
    error_parameter = data[15]
    named_mask, changed_mask = struct.unpack_from("<HH", data, 16)
    first_capture_id = struct.unpack_from("<I", data, 20)[0]
    values = list(struct.unpack_from("<13H", data, 24))
    scan_error = data[50]
    recovery_level = data[51]
    settling_ms, reserved = struct.unpack_from("<HH", data, 52)
    last_applied_ms = struct.unpack_from("<I", data, 56)[0]
    return {
        "magic": "SCSE",
        "protocol_version": version,
        "size": size,
        "revision": revision,
        "source": source,
        "source_name": SETTING_SOURCES.get(source, "unknown"),
        "state": state,
        "state_name": TRANSACTION_STATES.get(state, "unknown"),
        "sequence": sequence,
        "error": error,
        "error_reason": SETTINGS_REASONS.get(error) if error else None,
        "error_parameter": error_parameter,
        "error_parameter_name": SETTING_ID_NAMES.get(error_parameter),
        "named_mask": named_mask,
        "changed_mask": changed_mask,
        "first_capture_id": first_capture_id,
        "values": values,
        "scan_error": scan_error,
        "scan_error_name": DIAG_FAULT_KINDS.get(scan_error, "unknown"),
        "recovery_level": recovery_level,
        "settling_ms": settling_ms,
        "reserved": reserved,
        "last_applied_ms": last_applied_ms,
        "crc32": stored_crc,
        "settings": settings_to_human(values),
    }


def parse_caps(data):
    if len(data) != CAPS_SIZE:
        raise ProtocolError(f"CAPS response has {len(data)} bytes, expected 64")
    if data[0:4] != MAGIC_CAPS:
        raise ProtocolError(f"CAPS magic is {data[0:4]!r}, expected b'SCPB'")
    version, size = struct.unpack_from("<HH", data, 4)
    if version != 1:
        raise ProtocolError(f"unsupported CAPS version {version}")
    if size != CAPS_SIZE:
        raise ProtocolError(f"CAPS size field is {size}, expected 64")
    stored_crc = struct.unpack_from("<I", data, 60)[0]
    calc_crc = crc32(data[0:60])
    if stored_crc != calc_crc:
        raise ProtocolError(
            f"CAPS CRC mismatch: stored 0x{stored_crc:08x}, "
            f"calculated 0x{calc_crc:08x}")
    num_params, settling_ms, txn_lifetime_ms, features = struct.unpack_from("<HHHH", data, 8)
    writable_mask, restart_mask = struct.unpack_from("<HH", data, 16)
    maximums = list(struct.unpack_from("<12H", data, 20))
    minimums_tail = list(struct.unpack_from("<6H", data, 44))
    return {
        "magic": "SCPB",
        "protocol_version": version,
        "size": size,
        "parameter_count": num_params,
        "settling_ms": settling_ms,
        "transaction_lifetime_ms": txn_lifetime_ms,
        "features": features,
        "feature_transactions": bool(features & 1),
        "feature_arm": bool(features & 2),
        "feature_restart": bool(features & 4),
        "writable_mask": writable_mask,
        "writable_names": [SETTING_ID_NAMES[i] for i in sorted(SETTING_ID_NAMES)
                           if writable_mask & (1 << i)],
        "restart_mask": restart_mask,
        "restart_names": [SETTING_ID_NAMES[i] for i in sorted(SETTING_ID_NAMES)
                          if restart_mask & (1 << i)],
        "absolute_max": {SETTING_ID_NAMES[i + 1]: maximums[i] for i in range(12)},
        "absolute_min": {
            SETTING_ID_NAMES[4]: minimums_tail[0],
            SETTING_ID_NAMES[5]: minimums_tail[1],
            SETTING_ID_NAMES[6]: minimums_tail[2],
            SETTING_ID_NAMES[10]: minimums_tail[3],
            SETTING_ID_NAMES[11]: minimums_tail[4],
            SETTING_ID_NAMES[12]: minimums_tail[5],
        },
        "reserved": struct.unpack_from("<I", data, 56)[0],
        "crc32": stored_crc,
    }


def parse_ack(data):
    if len(data) != ACK_SIZE:
        raise ProtocolError(f"acknowledgement has {len(data)} bytes, expected 16")
    if data[0:1] != MAGIC_ACK:
        raise ProtocolError(f"acknowledgement magic is {data[0:1]!r}, expected b'A'")
    stored_crc = struct.unpack_from("<I", data, 12)[0]
    calc_crc = crc32(data[0:12])
    if stored_crc != calc_crc:
        raise ProtocolError(
            f"acknowledgement CRC mismatch: stored 0x{stored_crc:08x}, "
            f"calculated 0x{calc_crc:08x}")
    error, token, param_id = struct.unpack_from("<BBB", data, 1)
    value, staged_mask, sequence, revision = struct.unpack_from("<HHHH", data, 4)
    return {
        "error": error,
        "reason": SETTINGS_REASONS.get(error) if error else None,
        "token": token,
        "id": param_id,
        "value": value,
        "staged_mask": staged_mask,
        "sequence": sequence,
        "revision": revision,
        "crc32": stored_crc,
    }


def read_settings(transport):
    try:
        raw = transport.control_in(SETTINGS_REQUEST, 0, 0, SETTINGS_SIZE)
    except Stall:
        return None
    return parse_settings(raw)


def read_settings_required(transport):
    """Read SETTINGS; one retry on STALL/bad packet, then SettingsUnverified.

    Transport errors keep their own code (they are not swallowed here).
    """
    last = "no SETTINGS response (STALL)"
    for _attempt in range(2):
        try:
            st = read_settings(transport)
        except (ProtocolError, IntegrityError) as exc:
            last = str(exc)
            continue
        if st is not None:
            return st
    raise SettingsUnverified(f"SETTINGS could not be verified twice: {last}")


def read_caps(transport):
    try:
        raw = transport.control_in(CAPS_REQUEST, 0, 0, CAPS_SIZE)
    except Stall:
        return None
    return parse_caps(raw)


def _as_int(value, name, allowed=None):
    if isinstance(value, bool):
        raise InvalidSetting(f"{name}: expected an integer, got bool")
    if isinstance(value, int):
        v = value
    elif isinstance(value, str):
        try:
            v = int(value.strip(), 10)
        except ValueError as exc:
            raise InvalidSetting(f"{name}: expected an integer, got {value!r}") from exc
    else:
        raise InvalidSetting(f"{name}: expected an integer, got {type(value).__name__}")
    if allowed is not None and v not in allowed:
        raise InvalidSetting(f"{name}: value {v} is outside allowed {allowed[0]}..{allowed[-1]}")
    return v


def _as_float(value, name):
    if isinstance(value, bool):
        raise InvalidSetting(f"{name}: expected a number, got bool")
    if isinstance(value, (int, float)):
        v = float(value)
    elif isinstance(value, str):
        try:
            v = float(value.strip())
        except ValueError as exc:
            raise InvalidSetting(f"{name}: expected a number, got {value!r}") from exc
    else:
        raise InvalidSetting(f"{name}: expected a number, got {type(value).__name__}")
    if v != v or v in (float("inf"), float("-inf")):
        raise InvalidSetting(f"{name}: expected a finite number")
    return v


def _norm_label(value, labels, name, extra=None):
    if isinstance(value, str):
        text = value.strip()
        if text in labels:
            return labels.index(text)
        lower = {lab.lower(): i for i, lab in enumerate(labels)}
        if text.lower() in lower:
            return lower[text.lower()]
        raise InvalidSetting(
            f"{name}: unknown value {value!r}; allowed labels: "
            + ", ".join(labels) + (f"; {extra}" if extra else ""))
    idx = _as_int(value, name)
    if not 0 <= idx < len(labels):
        raise InvalidSetting(f"{name}: index {idx} is out of range 0..{len(labels) - 1}")
    return idx


def _norm_mode(value):
    if isinstance(value, str):
        up = value.strip().upper()
        if up == "FIT":
            raise InvalidSetting("mode: FIT cannot be set")
        for code, name in SYNC_MODE_NAMES.items():
            if up == name:
                if code == 4:
                    raise InvalidSetting("mode: FIT cannot be set")
                return code
        raise InvalidSetting(f"mode: unknown value {value!r}; allowed: AUTO, NORM, SING, SCAN")
    v = _as_int(value, "mode", (0, 1, 2, 3))
    return v


def _norm_binary(value, name, names):
    if isinstance(value, str):
        up = value.strip().lower()
        for code, label in names.items():
            if up == label.lower():
                return code
        raise InvalidSetting(
            f"{name}: unknown value {value!r}; allowed: "
            + ", ".join(names.values()))
    return _as_int(value, name, tuple(names))


def _range_label_for_probe(label, probe):
    interval = range(0, 10) if probe == 0 else range(10, 19)
    matches = [i for i in interval if VOLTAGE_RANGE_LABELS[i] == label]
    if not matches:
        allowed = [VOLTAGE_RANGE_LABELS[i] for i in interval]
        raise InvalidSetting(
            f"voltage_range: label {label!r} is not available with probe "
            f"{ATTENUATORS[probe]}; allowed: " + ", ".join(allowed))
    return matches[0]


def _coupled_range_for_probe(current_range, probe):
    if probe == 1:
        return max(10, min(18, current_range + 9))
    return max(0, min(9, current_range - 9))


def _round_half_away(x):
    if x >= 0:
        return int(x + 0.5)
    return -int(-x + 0.5)


def normalize_changes(current_values, changes):
    """Validate human changes against current values.

    Returns (raw_changes_by_id, requested_human, resolved) where resolved has
    resulting human fields useful for validation.
    """
    cur = list(current_values)
    if not isinstance(changes, dict):
        raise InvalidSetting("changes must be a mapping of setting name to value")
    unknown = [k for k in changes if k not in ALLOWED_SETTING_NAMES]
    if unknown:
        raise InvalidSetting(
            "unknown setting name(s): " + ", ".join(map(str, unknown))
            + "; allowed: " + ", ".join(ALLOWED_SETTING_NAMES))
    raw = {}
    requested = {}
    # First pass: independent values and probe/time base needed for resolution.
    parsed = {}
    for name, value in changes.items():
        if name == "mode":
            parsed[name] = _norm_mode(value)
        elif name == "run":
            parsed[name] = _norm_binary(value, "run", RUN_NAMES)
        elif name == "probe":
            parsed[name] = _norm_binary(value, "probe", ATTENUATORS)
        elif name == "trigger_slope":
            parsed[name] = _norm_binary(value, "trigger_slope", SLOPES)
        elif name == "time_base":
            parsed[name] = _norm_label(value, TIME_BASE_LABELS, "time_base")
        elif name == "output_frequency":
            parsed[name] = _norm_label(value, OUTPUT_FREQUENCY_LABELS, "output_frequency")
        elif name == "measure_display":
            parsed[name] = _norm_label(value, MEASURE_LABELS, "measure_display")
        elif name == "ground_position_px":
            parsed[name] = _as_int(value, name, tuple(range(21, 219)))
        elif name == "trigger_sensitivity_px":
            parsed[name] = _as_int(value, name, tuple(range(0, 99)))
        elif name == "trigger_level_px":
            parsed[name] = _as_int(value, name, tuple(range(21, 219)))
        elif name == "trigger_position_px":
            parsed[name] = _as_int(value, name)
        elif name == "trigger_level_v":
            parsed[name] = _as_float(value, name)
        elif name == "voltage_range":
            parsed[name] = value  # resolved after probe
    if "trigger_level_px" in changes and "trigger_level_v" in changes:
        raise InvalidSetting(
            "trigger_level_px and trigger_level_v cannot be set together")

    probe = parsed.get("probe", cur[7])
    if probe not in (0, 1):
        raise InvalidSetting(f"probe: current value {probe} is invalid")
    if "voltage_range" in changes:
        value = parsed["voltage_range"]
        if isinstance(value, str):
            label = value.strip()
            idx = _range_label_for_probe(label, probe)
            parsed["voltage_range"] = idx
        else:
            idx = _as_int(value, "voltage_range")
            if probe == 0 and not 0 <= idx <= 9:
                raise InvalidSetting(
                    f"voltage_range: index {idx} is out of range 0..9 with probe x1")
            if probe == 1 and not 10 <= idx <= 18:
                raise InvalidSetting(
                    f"voltage_range: index {idx} is out of range 10..18 with probe x10")
            parsed["voltage_range"] = idx

    tbi = parsed.get("time_base", cur[2])
    if not 0 <= tbi < len(TIME_BASE_LABELS):
        raise InvalidSetting(f"time_base: current index {tbi} is invalid")
    lim = ks_limit(tbi)
    if "trigger_position_px" in changes:
        off = parsed["trigger_position_px"]
        if not -lim <= off <= lim:
            raise InvalidSetting(
                f"trigger_position_px: {off} is outside -{lim}..{lim} "
                f"for time base {TIME_BASE_LABELS[tbi]}")

    v0 = parsed.get("ground_position_px", cur[3])
    vs = parsed.get("trigger_sensitivity_px", cur[5])
    vt_min = 21 + vs
    vt_max = 218 - vs
    if "trigger_level_px" in changes:
        px = parsed["trigger_level_px"]
        if not vt_min <= px <= vt_max:
            raise InvalidSetting(
                f"trigger_level_px: {px} is outside {vt_min}..{vt_max} "
                f"for trigger_sensitivity_px {vs}")

    probe_changed = "probe" in changes and probe != cur[7]
    resolved_range = parsed.get(
        "voltage_range",
        (_coupled_range_for_probe(cur[1], probe) if probe_changed else cur[1]))
    if resolved_range not in range(0, 19):
        raise InvalidSetting(f"voltage_range: resulting index {resolved_range} is invalid")
    scale = V_SCALE[resolved_range]
    if "trigger_level_v" in changes:
        volts = parsed["trigger_level_v"]
        if scale <= 0:
            raise InvalidSetting("trigger_level_v: the resulting range has no voltage scale")
        pixels = _round_half_away(volts * 1e6 / scale)
        vt = v0 + pixels
        if not vt_min <= vt <= vt_max:
            min_v = (vt_min - v0) * scale / 1e6
            max_v = (vt_max - v0) * scale / 1e6
            raise InvalidSetting(
                f"trigger_level_v: {volts:g} V is outside the allowed interval "
                f"{min_v:.6g} V .. {max_v:.6g} V for range "
                f"{VOLTAGE_RANGE_LABELS[resolved_range]} and ground position {v0}")
        parsed["trigger_level_px"] = vt
        del parsed["trigger_level_v"]

    for name, value in parsed.items():
        sid = SETTING_NAME_IDS[name]
        raw[sid] = (BUFFER_SIZE + value) if name == "trigger_position_px" else value
        # Human requested value: keep labels for label-valued fields.
        if name == "mode":
            requested[name] = SYNC_MODE_NAMES[value]
        elif name == "run":
            requested[name] = RUN_NAMES[value]
        elif name == "probe":
            requested[name] = ATTENUATORS[value]
        elif name == "trigger_slope":
            requested[name] = SLOPES[value]
        elif name == "time_base":
            requested[name] = TIME_BASE_LABELS[value]
        elif name == "voltage_range":
            requested[name] = VOLTAGE_RANGE_LABELS[value]
        elif name == "output_frequency":
            requested[name] = OUTPUT_FREQUENCY_LABELS[value]
        elif name == "measure_display":
            requested[name] = MEASURE_LABELS[value]
        else:
            requested[name] = value
    if "trigger_level_v" in changes:
        requested.pop("trigger_level_px", None)
        requested["trigger_level_v"] = _as_float(changes["trigger_level_v"], "trigger_level_v")
    resolved = {
        "probe": probe, "range": resolved_range, "time_base": tbi,
        "ground_position_px": v0, "trigger_sensitivity_px": vs,
    }
    return raw, requested, resolved


def _adc_fault_text(scan_error, recovery_level):
    if not scan_error and not recovery_level:
        return None
    parts = []
    if scan_error:
        parts.append(f"Scan_Error pending: {DIAG_FAULT_KINDS.get(scan_error, 'unknown')} "
                     f"({scan_error})")
    if recovery_level:
        parts.append(f"recovery level {recovery_level}")
    return "; ".join(parts)


INPUT_WINDOW_NOTE = (
    "Voltage window at the input connector (not at the probe tip) that keeps the "
    "ADC input between codes 0 and 4095; above or below it the amplifier drives "
    "the ADC pin outside its range and can overload it. The x10 setting does not "
    "attenuate the signal."
)


def input_window_document(range_index, ground_px):
    v_min, v_max = input_window_volts(range_index, ground_px)
    return {"min": round(v_min, 4), "max": round(v_max, 4),
            "note": INPUT_WINDOW_NOTE}


def not_ready_reasons(scan_error, recovery_level, run_value):
    reasons = []
    if scan_error:
        reasons.append("adc_fault")
    if recovery_level:
        reasons.append("adc_recovery")
    if run_value == 1:
        reasons.append("hold")
    return reasons


def apply_settings(tr, changes, action=None, expected_revision=None, timeout=5.0,
                   sleep=time.sleep, clock=time.monotonic):
    """Apply settings in one transaction and return what the device really uses.

    A level in volts is converted with the ground position and range read just
    before. If a key changes them in between, the device must refuse the stale
    pixel value, so the revision is checked and the conversion is repeated.
    """
    if "trigger_level_v" not in changes or expected_revision:
        return _apply_settings_once(tr, changes, action, expected_revision, timeout,
                                    sleep, clock)
    for attempt in range(3):
        try:
            return _apply_settings_once(tr, changes, action, None, timeout,
                                        sleep, clock, check_revision=True)
        except SettingsRejected as exc:
            if exc.code != 6 or attempt == 2:
                raise


def _apply_settings_once(tr, changes, action, expected_revision, timeout,
                         sleep, clock, check_revision=False):
    current = read_settings(tr)
    if current is None:
        raise UnsupportedFirmware("remote control not supported by firmware")
    raw, requested, _resolved = normalize_changes(current["values"], changes)
    if action is not None:
        action_int = _as_int(action, "action", (1, 2))
        raw[13] = action_int
        requested["action"] = "arm" if action_int == 1 else "restart"
    if not raw:
        raise InvalidSetting("at least one setting change is required")
    if expected_revision is not None:
        expected_revision = _as_int(expected_revision, "expected_revision",
                                    tuple(range(0, 65536)))
    if check_revision:
        expected_revision = current["revision"]

    deadline = clock() + timeout
    # BEGIN: retry while another transaction is pending (error 2).
    while True:
        ack = parse_ack(tr.control_in(STAGE_REQUEST, expected_revision or 0, 0, ACK_SIZE))
        if ack["error"] == 2:
            if clock() >= deadline:
                raise SettingsRejected(2, 0, f"{SETTINGS_REASONS[2]} (still busy after {timeout:g} s)")
            sleep(0.05)
            continue
        if ack["error"] != 0:
            raise SettingsRejected(ack["error"], ack["id"])
        token = ack["token"]
        sequence = ack["sequence"]
        break

    mask = 0
    for sid in sorted(raw):
        val = raw[sid]
        ack = parse_ack(tr.control_in(STAGE_REQUEST, val & 0xFFFF,
                                      (token << 8) | sid, ACK_SIZE))
        if ack["error"] != 0:
            raise SettingsRejected(ack["error"], ack["id"] or sid)
        mask |= 1 << sid

    commit_ack = None
    commit_ack_ok = False
    try:
        commit_ack = parse_ack(tr.control_in(COMMIT_REQUEST, mask, token << 8, ACK_SIZE))
        commit_ack_ok = True
    except (ProtocolError, Stall, IntegrityError):
        commit_ack_ok = False
    except TransportError as exc:
        raise SettingsStateUnknown(
            "settings may or may not have been applied; read scope_get_settings "
            f"(USB error during COMMIT: {exc})") from exc
    if commit_ack_ok and commit_ack["error"] != 0:
        raise SettingsRejected(commit_ack["error"], commit_ack["id"])
    # Never repeat COMMIT: 0x55 with the sequence number decides.

    result_state = None
    while True:
        try:
            st = read_settings(tr)
        except (ProtocolError, IntegrityError):
            st = None
        except TransportError as exc:
            raise SettingsStateUnknown(
                "settings may or may not have been applied; read "
                f"scope_get_settings (USB error after COMMIT: {exc})") from exc
        if st is not None and st["sequence"] == sequence and st["state"] in (2, 3):
            result_state = st
            break
        if clock() >= deadline:
            raise SettingsStateUnknown(
                f"no result for settings transaction sequence {sequence} within "
                f"{timeout:g} s: settings may or may not have been applied; read "
                "scope_get_settings")
        sleep(0.05)
    if result_state["state"] == 3:
        raise SettingsRejected(result_state["error"], result_state["error_parameter"])
    st = result_state
    readback = st["values"]
    overridden = []
    for sid in sorted(raw):
        if sid == 13:
            continue
        if sid - 1 >= len(readback) or readback[sid - 1] != raw[sid]:
            name = SETTING_ID_NAMES.get(sid, f"id{sid}")
            overridden.append(name)
    changed_by_device = [
        SETTING_ID_NAMES[i] for i in sorted(SETTING_ID_NAMES)
        if st["changed_mask"] & (1 << i)
    ]
    reasons = not_ready_reasons(st["scan_error"], st["recovery_level"], readback[8])
    return {
        "applied": True,
        "sequence": st["sequence"],
        "requested": requested,
        "settings": settings_to_human(readback),
        "changed_by_device": changed_by_device,
        "first_capture_id": st["first_capture_id"],
        "revision": st["revision"],
        "settling_ms": st["settling_ms"],
        "adc_fault": _adc_fault_text(st["scan_error"], st["recovery_level"]),
        "overridden_on_device": overridden,
        "measurement_ready": not reasons,
        "not_ready_reasons": reasons,
        "input_window_v": input_window_document(readback[1], readback[3]),
    }


def settings_document(st):
    reasons = not_ready_reasons(st["scan_error"], st["recovery_level"], st["values"][8])
    return {
        "revision": st["revision"],
        "source": st["source_name"],
        "transaction": {
            "state": st["state_name"],
            "state_code": st["state"],
            "sequence": st["sequence"],
            "error": st["error"],
            "error_reason": st["error_reason"],
            "error_parameter": st["error_parameter"],
            "error_parameter_name": st["error_parameter_name"],
            "named_mask": st["named_mask"],
            "changed_mask": st["changed_mask"],
        },
        "settings": st["settings"],
        "first_capture_id": st["first_capture_id"],
        "settling_ms": st["settling_ms"],
        "adc_fault": _adc_fault_text(st["scan_error"], st["recovery_level"]),
        "measurement_ready": not reasons,
        "not_ready_reasons": reasons,
        "input_window_v": input_window_document(st["values"][1], st["values"][3]),
    }


def allowed_values_for(settings_human):
    tbi = settings_human["time_base_index"]
    vri = settings_human["voltage_range_index"]
    v0 = settings_human["ground_position_px"]
    vs = settings_human["trigger_sensitivity_px"]
    lim = ks_limit(tbi)
    scale = V_SCALE[vri] if 0 <= vri < len(V_SCALE) else 0
    vt_min = 21 + vs
    vt_max = 218 - vs
    if scale:
        min_v = (vt_min - v0) * scale / 1e6
        max_v = (vt_max - v0) * scale / 1e6
    else:
        min_v = max_v = None
    return {
        "mode": ["AUTO", "NORM", "SING", "SCAN"],
        "run": ["RUN", "HOLD"],
        "probe": ["x1", "x10"],
        "trigger_slope": ["rising", "falling"],
        "time_base": list(TIME_BASE_LABELS),
        "voltage_range": {
            "x1": list(VOLTAGE_RANGE_LABELS[0:10]),
            "x10": list(VOLTAGE_RANGE_LABELS[10:19]),
        },
        "output_frequency": list(OUTPUT_FREQUENCY_LABELS),
        "measure_display": list(MEASURE_LABELS),
        "ground_position_px": [21, 218],
        "trigger_sensitivity_px": [0, 98],
        "trigger_level_px": [vt_min, vt_max],
        "trigger_level_v": [min_v, max_v] if scale else None,
        "trigger_position_px": [-lim, lim],
        "absolute_trigger_position": [BUFFER_SIZE - lim, BUFFER_SIZE + lim],
    }


def decode_samples(header, data):
    """Validate data and return (chronological_adc, chronological_physical)."""
    if len(data) != BUFFER_SIZE * 2:
        raise IntegrityError(f"capture data has {len(data)} bytes, expected {BUFFER_SIZE * 2}")
    calc = crc32(data)
    if calc != header["data_crc32"]:
        raise IntegrityError(
            f"data CRC mismatch: header 0x{header['data_crc32']:08x}, "
            f"calculated 0x{calc:08x}")
    buffer = struct.unpack("<3072H", data)
    for i, v in enumerate(buffer):
        if v > 4095:
            raise IntegrityError(f"not a 12-bit sample: buffer[{i}] = {v}")
    first = header["first_index"]
    valid = header["valid_samples"]
    adc = []
    phys = []
    for i in range(valid):
        p = (first + i) % BUFFER_SIZE
        phys.append(p)
        adc.append(buffer[p])
    return adc, phys


def volts_estimate(adc, header):
    km = header["km"]
    v0 = header["v0"]
    offset = header["offset_calibration"]
    rng = header["range_calibration"]
    uv_per_px = header["microvolts_per_pixel"]
    y = km * (2048.0 - adc) / 4096.0 + 120.0 + (offset - 100.0)
    y += (y - v0) * (rng - 100.0) / 200.0
    return (y - v0) * uv_per_px / 1e6


# STM32F103 RCC_CFGR helpers
_PLLMUL = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 16]
_HPRE_DIV = {8: 2, 9: 4, 10: 8, 11: 16, 12: 64, 13: 128, 14: 256, 15: 512}
_PPRE_DIV = {4: 2, 5: 4, 6: 8, 7: 16}
_ADCPRE_DIV = [2, 4, 6, 8]
_ADC_SAMPLE_CYCLES = [1.5, 7.5, 13.5, 28.5, 41.5, 55.5, 71.5, 239.5]


def timing_info(header):
    cfgr = header["rcc_cfgr"]
    adc_mode = "continuous" if (header["adc1_cr2"] & 0x2) else "timer"
    sw = cfgr & 0x3
    pllsrc = (cfgr >> 16) & 1
    reason = None
    if sw != 2:
        sw_names = {0: "HSI", 1: "HSE", 2: "PLL", 3: "reserved"}
        reason = f"system clock SW is {sw_names.get(sw, sw)}, not PLL"
    elif pllsrc != 1:
        reason = "PLL source PLLSRC is not HSE"
    out = {
        "assumption": "8 MHz crystal",
        "adc_mode": adc_mode,
        "f_tim1_hz": None,
        "sample_period_ns": None,
        "sample_rate_hz": None,
        "adc_clock_hz": None,
        "conversion_time_ns": None,
        "adc_clock_above_14MHz": None,
        "timer_faster_than_adc": None,
        "reason": reason,
    }
    if reason is not None:
        if adc_mode == "continuous":
            out["timer_faster_than_adc"] = False
        return out

    hse = 8_000_000.0
    pllxtpre = (cfgr >> 17) & 1
    pll_clk = (hse / (2 if pllxtpre else 1)) * _PLLMUL[(cfgr >> 18) & 0xF]
    sysclk = pll_clk
    hpre = (cfgr >> 4) & 0xF
    hclk = sysclk / (_HPRE_DIV.get(hpre, 1) if hpre >= 8 else 1)
    ppre2 = (cfgr >> 11) & 0x7
    apb2_div = _PPRE_DIV.get(ppre2, 1) if ppre2 >= 4 else 1
    pclk2 = hclk / apb2_div
    f_tim1 = pclk2 if apb2_div == 1 else pclk2 * 2

    psc = header["tim1_psc"]
    arr = header["tim1_arr"]
    ticks = (psc + 1) * (arr + 1)
    period_s = ticks / f_tim1

    adcpre = (cfgr >> 14) & 0x3
    adc_clock = pclk2 / _ADCPRE_DIV[adcpre]
    channel = header["adc1_sqr3"] & 0x1F
    if channel < 10:
        smp_code = (header["adc1_smpr2"] >> (channel * 3)) & 0x7
    else:
        smp_code = (header["adc1_smpr1"] >> ((channel - 10) * 3)) & 0x7
    total_cycles = _ADC_SAMPLE_CYCLES[smp_code] + 12.5
    conversion_s = total_cycles / adc_clock
    conversion_ns = conversion_s * 1e9

    if adc_mode == "continuous":
        sample_period_ns = conversion_ns
        sample_rate_hz = adc_clock / total_cycles
        timer_faster = False
    else:
        sample_period_ns = period_s * 1e9
        sample_rate_hz = f_tim1 / ticks
        timer_faster = period_s < conversion_s
    out.update({
        "f_tim1_hz": f_tim1,
        "sample_period_ns": sample_period_ns,
        "sample_rate_hz": sample_rate_hz,
        "adc_clock_hz": adc_clock,
        "conversion_time_ns": conversion_ns,
        "adc_clock_above_14MHz": adc_clock > 14_000_000.0,
        "timer_faster_than_adc": timer_faster,
    })
    return out


def sample_period_cycles(header):
    """Sample period in CPU cycles from header registers, or None if unknown."""
    cfgr = header["rcc_cfgr"]
    sw = cfgr & 0x3
    pllsrc = (cfgr >> 16) & 1
    if sw != 2 or pllsrc != 1:
        return None
    ppre2 = (cfgr >> 11) & 0x7
    apb2_div = _PPRE_DIV.get(ppre2, 1) if ppre2 >= 4 else 1
    adcpre = (cfgr >> 14) & 0x3
    adc_div = _ADCPRE_DIV[adcpre]
    if header["adc1_cr2"] & 0x2:  # continuous mode
        channel = header["adc1_sqr3"] & 0x1F
        if channel < 10:
            smp_code = (header["adc1_smpr2"] >> (channel * 3)) & 0x7
        else:
            smp_code = (header["adc1_smpr1"] >> ((channel - 10) * 3)) & 0x7
        total = _ADC_SAMPLE_CYCLES[smp_code] + 12.5
        if total != int(total):
            return None
        return int(total) * apb2_div * adc_div
    ticks = (header["tim1_psc"] + 1) * (header["tim1_arr"] + 1)
    if apb2_div == 1:
        return ticks
    if apb2_div % 2:
        return None
    return ticks * (apb2_div // 2)


CLOCK_CHECK_SCOPE = (
    "whole scan since its start, including samples overwritten before the trigger")


def clock_check_info(header):
    period = sample_period_cycles(header)
    code = header.get("clock_check", header.get("reserved_119", 0))
    out = {
        "status": "not_measured",
        "missing_samples": None,
        "resolution_samples": None,
        "excess_cycles": None,
        "period_cycles": period,
        "scope": CLOCK_CHECK_SCOPE,
    }
    if code not in (1, 2) or period is None or period <= 0:
        return out
    excess = header.get("clock_excess", 0)
    if code == 1:  # fine
        m = round(excess / period)
        if abs(excess - m * period) > 0.4 * period or m < 0:
            status, missing = "inconsistent", None
        elif m == 0:
            status, missing = "consistent", 0
        else:
            status, missing = "loss_detected", int(m)
        resolution = 0
    else:  # coarse
        if -2 * period <= excess <= period:
            status, missing = "consistent", None
        elif excess > period:
            status, missing = "loss_detected", int(excess // period)
        else:
            status, missing = "inconsistent", None
        resolution = 2
    out.update({
        "status": status,
        "missing_samples": missing,
        "resolution_samples": resolution,
        "excess_cycles": excess,
    })
    return out


def clock_check_text(cc):
    status = cc["status"]
    if status == "consistent":
        return (
            "The sample count agrees with the CPU clock; the measurement method "
            "itself is not yet confirmed on hardware."
        )
    if status == "loss_detected":
        n = cc["missing_samples"]
        return (
            f"The CPU clock check indicates {n} missing sample"
            f"{'' if n == 1 else 's'}, so continuity is not verified."
        )
    if status == "inconsistent":
        return (
            "The sample count does not fit the CPU clock check, so continuity "
            "is not verified."
        )
    return (
        "The sample count against the CPU clock was not measured, so continuity "
        "is not verified."
    )


def clock_check_warning(cc):
    status = cc["status"]
    if status == "loss_detected":
        n = cc["missing_samples"]
        return (
            f"CPU clock check detected {n} missing sample"
            f"{'' if n == 1 else 's'} (excess {cc['excess_cycles']} CPU cycles); "
            "time positions are unreliable."
        )
    if status == "inconsistent":
        return (
            f"CPU clock check is inconsistent: excess {cc['excess_cycles']} CPU "
            f"cycles does not fit the {cc['period_cycles']}-cycle sample period; "
            "time positions are unreliable."
        )
    return None


def possible_gaps(header, phys):
    if not (header["flags"] & (1 << 1)):
        return []
    last = len(phys) - 1
    return [i for i, p in enumerate(phys)
            if p in (1023, 2047, 3071) and i != last]


def continuity_info(header, phys):
    gaps = possible_gaps(header, phys)
    if not (header["flags"] & (1 << 1)):
        cc = clock_check_info(header)
        return {
            "verified": False,
            "architecture": "circular_dma",
            "possible_gaps_after_index": [],
            "lost_samples": None,
            "clock_check": cc,
            "text": clock_check_text(cc),
        }
    return {
        "verified": False,
        "architecture": "software_rearm",
        "possible_gaps_after_index": gaps,
        "lost_samples": None,
        "clock_check": clock_check_info(header),
        "text": (
            "The DMA re-arms after physical indices 1023, 2047 and at the wrap "
            "3071 -> 0; samples may be missing after those indices. The firmware "
            "does not measure this, so continuity is not verified."
        ),
    }


def _edge_confirmed(adc, trigger_index, slope, th1, th2):
    """Return True/False, or None if the arming sample is not in the buffer."""
    if trigger_index < 0 or trigger_index >= len(adc):
        return False
    trigger = adc[trigger_index]
    if slope == 0:  # rising: trigger < th2, arming sample > th1 before it
        if not (trigger < th2):
            return False
        for j in range(trigger_index - 1, -1, -1):
            v = adc[j]
            if v > th1:
                return True
            if v < th2:
                return False  # an earlier crossing: trigger is not the first
            # inside the hysteresis band: skip
        return None
    # falling: trigger >= th1, arming sample <= th2 before it
    if not (trigger >= th1):
        return False
    for j in range(trigger_index - 1, -1, -1):
        v = adc[j]
        if v <= th2:
            return True
        if v >= th1:
            return False  # already high earlier: trigger is not the first crossing
        # inside the hysteresis band: skip
    return None


def analyze_capture(header, data):
    """Return (metadata_parts, adc, phys, volts, timing) for a validated capture."""
    adc, phys = decode_samples(header, data)
    valid = len(adc)
    if valid > 0:
        adc_min = min(adc)
        adc_max = max(adc)
        adc_mean = sum(adc) / valid
        count0 = sum(1 for v in adc if v == 0)
        count4095 = sum(1 for v in adc if v == 4095)
    else:
        adc_min = adc_max = count0 = count4095 = None
        adc_mean = None
    volts = [volts_estimate(v, header) for v in adc]
    timing = timing_info(header)

    trigger_kind = TRIGGER_KINDS.get(header["trigger_kind"], "unknown")
    slope = SLOPES.get(header["trigger_slope"], "unknown")
    if trigger_kind == "edge":
        edge_confirmed = _edge_confirmed(
            adc, header["trigger_index"], header["trigger_slope"],
            header["trigger_threshold1"], header["trigger_threshold2"])
    else:
        edge_confirmed = None
    overrun = bool(header["flags"] & (1 << 2))
    index_reliable = bool(edge_confirmed) and not overrun

    flags = []
    unknown_flags = []
    for bit in range(32):
        if header["flags"] & (1 << bit):
            if bit in FLAG_NAMES:
                flags.append(FLAG_NAMES[bit])
            else:
                unknown_flags.append(bit)

    tbi = header["time_base_index"]
    vri = header["voltage_range_index"]
    time_label = TIME_BASE_LABELS[tbi] if 0 <= tbi < len(TIME_BASE_LABELS) else None
    volt_label = VOLTAGE_RANGE_LABELS[vri] if 0 <= vri < len(VOLTAGE_RANGE_LABELS) else None
    switches = [
        name for bit, name in ((0, "A"), (1, "B"), (2, "C"), (3, "D"))
        if header["range_switches"] & (1 << bit)
    ]
    atten = header["attenuator"]
    cal_src = CALIBRATION_SOURCES.get(header["calibration_source"], "unknown")

    continuity = continuity_info(header, phys)

    ranges = {
        "time_base_index": tbi,
        "time_base_label": time_label,
        "voltage_range_index": vri,
        "voltage_range_label": volt_label,
        "attenuator": atten,
        "attenuator_label": ATTENUATORS.get(atten, "unknown"),
        "range_switches": switches,
        "range_switches_mask": header["range_switches"],
        "nanoseconds_per_pixel": header["nanoseconds_per_pixel"],
        "microvolts_per_pixel": header["microvolts_per_pixel"],
    }

    calibration = {
        "source": cal_src,
        "source_code": header["calibration_source"],
        "offset": header["offset_calibration"],
        "range": header["range_calibration"],
        "trusted": False,
    }

    trigger = {
        "kind": trigger_kind,
        "kind_code": header["trigger_kind"],
        "index": header["trigger_index"],
        "slope": slope,
        "slope_code": header["trigger_slope"],
        "thresholds": {
            "threshold1": header["trigger_threshold1"],
            "threshold2": header["trigger_threshold2"],
        },
        "edge_confirmed_in_data": edge_confirmed,
        "index_reliable": index_reliable,
    }

    samples = {
        "valid_count": valid,
        "buffer_size": header["buffer_size"],
        "first_index": header["first_index"],
        "order": "sample[i] = buffer[(first_index + i) % 3072], oldest valid sample first",
        "adc_min": adc_min,
        "adc_max": adc_max,
        "adc_mean": adc_mean,
        "count_at_0": count0,
        "count_at_4095": count4095,
    }

    warnings = []
    if header["flags"] & (1 << 1):
        warnings.append(
            "Continuity is not verified: samples may be missing after physical indices "
            "1023, 2047 and 3071.")
        gaps = possible_gaps(header, phys)
        if gaps:
            warnings.append(
                "Possible gaps after chronological indices "
                + ", ".join(str(i) for i in gaps) + ".")
    cc_warning = clock_check_warning(continuity["clock_check"])
    if cc_warning:
        warnings.append(cc_warning)
    warnings.append(
        "Voltage values are an uncalibrated estimate; the voltage scale is not "
        f"verified for this device (calibration source: {cal_src}).")
    if flags:
        if "settings_changed_during_capture" in flags:
            warnings.append(
                "A setting changed while the capture ran; the header holds values from its start.")
        if "trigger_overwritten" in flags:
            warnings.append(
                "The trigger was found too late and its neighbourhood was overwritten; "
                "the trigger position is wrong.")
        if "usb_requests_during_sampling" in flags and header["flags"] & (1 << 1):
            warnings.append(
                "USB capture requests arrived while sampling and may have added a gap.")
        if "fewer_valid_samples" in flags:
            warnings.append(
                f"Only {valid} of {header['buffer_size']} samples are valid.")
    if unknown_flags:
        warnings.append(
            "Unknown capture flag bits set: " + ", ".join(str(b) for b in unknown_flags) + ".")
    if trigger_kind == "edge":
        if edge_confirmed is False:
            warnings.append("The edge trigger condition was not confirmed in the captured data.")
        elif edge_confirmed is None:
            warnings.append(
                "The edge trigger could not be confirmed: the arming sample is not in the buffer.")
    if trigger_kind == "edge" and edge_confirmed and overrun:
        warnings.append("Trigger index is not reliable: the trigger was overwritten flag is set.")
    if trigger_kind == "forced_auto":
        warnings.append("Trigger was forced by the AUTO timeout.")
    if trigger_kind == "hold_scan":
        warnings.append("Trigger was set by HOLD in SCAN mode.")
    if 'reason' in timing and timing["reason"] is not None:
        warnings.append(f"Timing could not be derived: {timing['reason']}.")
    if timing["adc_clock_above_14MHz"]:
        warnings.append(
            f"ADC clock {timing['adc_clock_hz'] / 1e6:.2f} MHz is above the 14 MHz limit.")
    if timing["timer_faster_than_adc"]:
        warnings.append(
            f"Timer triggers ({timing['sample_period_ns']:.1f} ns) are faster than the "
            f"ADC conversion ({timing['conversion_time_ns']:.1f} ns); the real sample "
            "rate is lower than nominal.")

    analyses = {
        "samples": samples,
        "timing": timing,
        "continuity": continuity,
        "trigger": trigger,
        "ranges": ranges,
        "calibration": calibration,
        "flags": flags,
        "unknown_flags": unknown_flags,
        "warnings": warnings,
    }
    return analyses, adc, phys, volts


# ---------------------------------------------------------------------------
# File output

def _default_file_mode():
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def write_atomic(directory, filename, data, binary=True):
    target = os.path.join(directory, filename)
    fd, tmp = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=directory)
    try:
        os.fchmod(fd, _default_file_mode())
        mode = "wb" if binary else "w"
        kwargs = {} if binary else {"encoding": "utf-8", "newline": "\n"}
        with os.fdopen(fd, mode, **kwargs) as fh:
            fh.write(data)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def build_json(header, data, info, note, host_time, files, analyses):
    raw_header = {name: header[name] for name in HEADER_NAMES}
    raw_header["flags_hex"] = f"0x{header['flags']:08x}"
    raw_header["registers_hex"] = {
        name: f"0x{header[name]:08x}" if name not in
        ("tim1_psc", "tim1_arr", "tim1_ccr1", "tim1_cr1", "dma_cndtr")
        else f"0x{header[name]:04x}"
        for name in REGISTER_NAMES
    }
    for name, hexval in raw_header["registers_hex"].items():
        raw_header[name + "_hex"] = hexval
    doc = {
        "format": "oscilloagent-capture-1",
        "host_time": host_time,
        "note": note or "",
        "firmware": info,
        "raw_header": raw_header,
        "files": files,
    }
    doc.update(analyses)
    return doc


def build_csv(header, analyses, adc, phys, volts, source_name):
    timing = analyses["timing"]
    period_ns = timing["sample_period_ns"]
    trigger = header["trigger_index"]
    lines = [
        f"# file: {source_name}",
        f"# id: {header['capture_id']}",
        f"# sample_period_ns: {period_ns:.9f}" if period_ns is not None
        else "# sample_period_ns: unknown",
        "# time is nominal",
        "# volts are an uncalibrated estimate",
        "index,physical_index,segment,time_us,adc,volts_est",
    ]
    for i, (v, p, y) in enumerate(zip(adc, phys, volts)):
        if period_ns is not None:
            t_us = (i - trigger) * period_ns / 1000.0
            time_s = f"{t_us:.9f}"
        else:
            time_s = ""
        lines.append(f"{i},{p},{p // BLOCK_SIZE},{time_s},{v},{y:.9f}")
    return "\n".join(lines) + "\n"


def _import_pyplot():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def _adc_inverse(header):
    """Return a volts -> ADC counts function, or None if the scale is constant."""
    if header["km"] == 0 or header["microvolts_per_pixel"] == 0:
        return None
    v0 = volts_estimate(0, header)
    v4095 = volts_estimate(4095, header)
    slope = (v4095 - v0) / 4095.0
    if slope == 0:
        return None
    return lambda v: (v - v0) / slope


def save_png(path, header, analyses, adc, phys, volts, trigger_index):
    plt = _import_pyplot()
    inv = _adc_inverse(header)
    timing = analyses["timing"]
    period_ns = timing["sample_period_ns"]
    valid = len(adc)
    if period_ns is not None:
        x = [(i - trigger_index) * period_ns / 1000.0 for i in range(valid)]
        xlabel = "time from trigger (us, nominal)"
    else:
        x = list(range(valid))
        xlabel = "sample index (time unknown)"

    gaps = possible_gaps(header, phys)
    ranges = analyses["ranges"]
    rate = timing["sample_rate_hz"]
    title_common = (
        f"{ranges['time_base_label']} / {ranges['voltage_range_label']}, "
        f"{rate / 1e6:.6g} MS/s" if rate is not None else
        f"{ranges['time_base_label']} / {ranges['voltage_range_label']}, rate unknown")
    title_common += f", id {header['capture_id']}"

    fig, axes = plt.subplots(2, 1, figsize=(12, 7))
    zoom_lo = max(0, trigger_index - 150)
    zoom_hi = min(valid - 1, trigger_index + 150)
    panels = [
        (axes[0], 0, max(valid - 1, 0), "All valid samples"),
        (axes[1], zoom_lo, zoom_hi, "Zoom +/-150 samples around trigger"),
    ]
    for ax, lo, hi, panel_title in panels:
        is_zoom = panel_title.startswith("Zoom")
        xs = x[lo:hi + 1] if valid else []
        ax.plot(xs, volts[lo:hi + 1] if valid else [], color="tab:blue",
                linewidth=1.0, drawstyle="steps-post",
                marker="." if is_zoom else None, markersize=3.0, label="volts_est")
        if valid and lo <= trigger_index <= hi:
            ax.axvline(x[trigger_index], color="red", linestyle="-",
                       linewidth=1.0, label="trigger")
        gap_labeled = False
        for g in gaps:
            if valid and lo <= g <= hi:
                ax.axvline(x[g], color="gray", linestyle="--",
                           linewidth=0.5, alpha=0.8,
                           label=None if gap_labeled else "possible gap")
                gap_labeled = True
        ax.set_ylabel("volts_est (V, uncalibrated)", color="tab:blue")
        if inv is not None:
            ax2 = ax.twinx()
            vlo, vhi = ax.get_ylim()
            ax2.set_ylim(inv(vlo), inv(vhi))
            ax2.set_ylabel("ADC counts (same trace)", color="tab:blue")
        ax.set_title(f"{panel_title} - {title_common}")
        ax.set_xlabel(xlabel)
        ax.grid(True, alpha=0.25)
        ax.legend(loc="upper right", fontsize=8)
    fig.text(0.5, 0.01, "uncalibrated voltage estimate", ha="center", va="bottom",
             fontsize=9, color="darkred")
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    try:
        fig.savefig(path, format="png", dpi=110)
    finally:
        plt.close(fig)


def _check_no_existing(directory, name, suffixes):
    existing = []
    for suffix in suffixes:
        p = os.path.join(directory, name + suffix)
        if os.path.exists(p):
            existing.append(p)
    if existing:
        raise FileError("refusing to overwrite existing file(s): " + ", ".join(existing))


def _ensure_dir(directory):
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise FileError(f"cannot create output directory {directory}: {exc}") from exc


def _write_outputs(directory, name, header, data, info, note, host_time,
                   want_csv=True, want_png=True, source_bin_bytes=None,
                   bin_to_write=None, source_bin_name=None, warn=print,
                   check_bin=True):
    _ensure_dir(directory)
    suffixes = [".json", ".csv", ".png"]
    if check_bin:
        suffixes.insert(0, ".bin")
    _check_no_existing(directory, name, suffixes)
    analyses, adc, phys, volts = analyze_capture(header, data)

    if bin_to_write is not None:
        write_atomic(directory, name + ".bin", bin_to_write, binary=True)
    if source_bin_bytes is None:
        source_bin_bytes = bin_to_write or b""
    files = {
        "bin": (name + ".bin") if bin_to_write is not None else source_bin_name,
        "json": name + ".json",
        "csv": name + ".csv" if want_csv else None,
        "png": name + ".png" if want_png else None,
        "sha256": hashlib.sha256(source_bin_bytes).hexdigest(),
    }
    doc = build_json(header, data, info, note, host_time, files, analyses)
    write_atomic(directory, name + ".json",
                 json.dumps(doc, indent=2, ensure_ascii=False) + "\n", binary=False)
    written = [os.path.join(directory, name + ".json")]
    if bin_to_write is not None:
        written.insert(0, os.path.join(directory, name + ".bin"))

    if want_csv:
        csv_text = build_csv(header, analyses, adc, phys, volts, files["bin"] or name + ".bin")
        write_atomic(directory, name + ".csv", csv_text, binary=False)
        written.append(os.path.join(directory, name + ".csv"))

    if want_png:
        target = os.path.join(directory, name + ".png")
        fd, tmp = tempfile.mkstemp(prefix=f".{name}.png.", suffix=".tmp", dir=directory)
        os.close(fd)
        os.chmod(tmp, _default_file_mode())
        try:
            save_png(tmp, header, analyses, adc, phys, volts, header["trigger_index"])
            os.replace(tmp, target)
            written.append(target)
        except ImportError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            warn("warning: matplotlib is not available; PNG was not written", file=sys.stderr)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return written


# ---------------------------------------------------------------------------
# Device selection


def _parse_device_spec(spec):
    if spec is None:
        return None
    parts = spec.split(":")
    if len(parts) != 2:
        raise UsageError(f"invalid --device value {spec!r}, expected BUS:DEV")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise UsageError(f"invalid --device value {spec!r}, expected BUS:DEV") from exc


def connect_device(sysfs_root="/sys/bus/usb/devices", dev_root="/dev/bus/usb",
                   device_spec=None):
    """Find and probe OscilloAgent devices; return (transport, info)."""
    spec = _parse_device_spec(device_spec)
    candidates = UsbfsTransport.discover(sysfs_root=sysfs_root, dev_root=dev_root)
    if spec is not None:
        candidates = [c for c in candidates if (c[0], c[1]) == spec]
        if not candidates:
            raise DeviceError(
                f"no matching USB device at {spec[0]}:{spec[1]} "
                "(expected 0483:5720 STM32 Mass Storage)")
    if not candidates:
        raise DeviceError(
            "no OscilloAgent device found (USB 0483:5720 with product 'STM32 Mass Storage')")
    good = []
    foreign = []
    for bus, dev, product, path in candidates:
        tr = UsbfsTransport(path=path, sysfs_root=sysfs_root, dev_root=dev_root,
                            bus=bus, dev=dev)
        tr.open()
        try:
            raw = tr.control_in(INFO_REQUEST, 0, 0, 64)
            info = parse_info(raw)
        except Stall:
            foreign.append((bus, dev, "not OscilloAgent or firmware before 0.2"))
            tr.close()
            continue
        except ProtocolError:
            foreign.append((bus, dev, "not OscilloAgent or firmware before 0.2"))
            tr.close()
            continue
        except BaseException:
            tr.close()
            raise
        good.append((bus, dev, tr, info))
    if not good:
        detail = "; ".join(f"{b}:{d} {reason}" for b, d, reason in foreign)
        raise DeviceError(
            f"matching USB device found but not a OscilloAgent device: {detail}")
    if len(good) > 1 and spec is None:
        addrs = ", ".join(f"{b}:{d}" for b, d, _, _ in good)
        for _, _, tr, _ in good:
            tr.close()
        raise UsageError(
            f"multiple OscilloAgent devices found ({addrs}); select one with --device BUS:DEV")
    bus, dev, tr, info = good[0]
    for _, _, other, _ in good[1:]:
        other.close()
    return tr, info


# ---------------------------------------------------------------------------
# CLI


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def _print_json(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _cmd_list(args):
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        candidates = UsbfsTransport.discover()
        if not candidates:
            print("no matching USB devices (0483:5720 STM32 Mass Storage)")
            return 0
        rc = 0
        for bus, dev, product, path in candidates:
            tr = UsbfsTransport(path=path, bus=bus, dev=dev)
            state = ""
            try:
                tr.open()
                try:
                    raw = tr.control_in(INFO_REQUEST, 0, 0, 64)
                    info = parse_info(raw)
                    state = f"OscilloAgent protocol 1, firmware {info['firmware_version']}"
                except (Stall, ProtocolError):
                    state = "not OscilloAgent or firmware before 0.2"
            except AccessDenied as exc:
                state = f"no permission ({exc})"
                rc = 2
            finally:
                tr.close()
            print(f"{bus}:{dev} {product} - {state}")
        return rc


def _cmd_info(args):
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            if args.json:
                _print_json(info)
            else:
                for k, v in info.items():
                    if k in ("app_signature", "lib_signature"):
                        print(f"{k}: 0x{v:08x}")
                    else:
                        print(f"{k}: {v}")
        finally:
            tr.close()
    return 0


def _cmd_status(args):
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, _info = connect_device(device_spec=args.device)
        try:
            raw = tr.control_in(STATUS_REQUEST, 0, 0, 32)
            st = parse_status(raw)
            if args.json:
                _print_json(st)
            else:
                for k, v in st.items():
                    print(f"{k}: {v}")
        finally:
            tr.close()
    return 0


def _cmd_diag(args):
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            first = read_diag(tr, 0)
            latest = read_diag(tr, 1)
        finally:
            tr.close()
    fw = info.get("firmware_version")
    supported = first is not None or latest is not None
    if args.json:
        _print_json({
            "firmware_version": fw,
            "supported": supported,
            "first": first,
            "latest": latest,
        })
    elif not supported:
        print(f"diagnostics not supported by firmware {fw}")
    else:
        for title, record in (("first episode since power-on", first),
                              ("latest episode", latest)):
            print(f"{title}:")
            if record is None:
                print("  not available")
                continue
            for k, v in record.items():
                print(f"  {k}: {v}")
    return 0


def _host_time():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _cmd_capture(args):
    if args.name is not None and ("/" in args.name or args.name in ("", ".", "..")):
        raise UsageError(f"invalid --name {args.name!r}")
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            capture = read_capture(tr, timeout=args.timeout,
                                   min_capture_id=args.min_id)
        finally:
            tr.close()
    header = capture.header
    name = args.name
    if name is None:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"oscilloagent-{stamp}-id{header['capture_id'] & 0xFFFF}"
    raw = capture.header_bytes + capture.data_bytes
    written = _write_outputs(
        args.out, name, header, capture.data_bytes, info, args.note, _host_time(),
        want_csv=not args.no_csv, want_png=not args.no_png,
        bin_to_write=raw, source_bin_bytes=raw, source_bin_name=name + ".bin")
    for p in written:
        print(p)
    return 0


def _cmd_convert(args):
    if args.name is not None and len(args.files) > 1:
        raise UsageError("--name cannot be used with multiple input files")
    if args.name is not None and ("/" in args.name or args.name in ("", ".", "..")):
        raise UsageError(f"invalid --name {args.name!r}")
    for path in args.files:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise FileError(f"cannot read {path}: {exc.strerror or exc}") from exc
        if len(raw) != HEADER_SIZE + BUFFER_SIZE * 2:
            raise IntegrityError(
                f"{path}: expected {HEADER_SIZE + BUFFER_SIZE * 2} bytes "
                f"(128 header + 6144 data), got {len(raw)}")
        header_bytes = raw[:HEADER_SIZE]
        data = raw[HEADER_SIZE:]
        header = parse_header(header_bytes)
        decode_samples(header, data)  # CRC and 12-bit checks before any output
        if args.name is not None:
            name = args.name
            outdir = args.out
        else:
            base = os.path.basename(path)
            name = base[:-4] if base.lower().endswith(".bin") else base
            outdir = args.out if args.out is not None else (os.path.dirname(path) or ".")
        written = _write_outputs(
            outdir, name, header, data, None, args.note, _host_time(),
            want_csv=not args.no_csv, want_png=not args.no_png,
            source_bin_bytes=raw, source_bin_name=os.path.basename(path),
            check_bin=False)
        for p in written:
            print(p)
    return 0


def _require_control_settings(tr, info):
    st = read_settings(tr)
    if st is None:
        raise UnsupportedFirmware(
            f"remote control not supported by firmware {info.get('firmware_version')}")
    return st


def _cmd_settings(args):
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            st = _require_control_settings(tr, info)
        finally:
            tr.close()
    doc = settings_document(st)
    if args.json:
        _print_json(doc)
    else:
        print(f"revision: {doc['revision']}  source: {doc['source']}  "
              f"transaction: {doc['transaction']['state']} "
              f"(sequence {doc['transaction']['sequence']})")
        for k, v in doc["settings"].items():
            print(f"{k}: {v}")
        if doc["adc_fault"]:
            print(f"adc_fault: {doc['adc_fault']}")
    return 0


def _cmd_limits(args):
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            caps = read_caps(tr)
        finally:
            tr.close()
    if caps is None:
        raise UnsupportedFirmware(
            f"remote control not supported by firmware {info.get('firmware_version')}")
    if args.json:
        _print_json(caps)
    else:
        for k, v in caps.items():
            print(f"{k}: {v}")
    return 0


def _parse_assignments(items):
    changes = {}
    for item in items:
        if "=" not in item:
            raise UsageError(f"invalid setting assignment {item!r}, expected NAME=VALUE")
        name, value = item.split("=", 1)
        name = name.strip()
        if name not in ALLOWED_SETTING_NAMES:
            raise InvalidSetting(
                f"unknown setting name {name!r}; allowed: "
                + ", ".join(ALLOWED_SETTING_NAMES))
        changes[name] = value
    return changes


def _print_apply_result(result, as_json):
    if as_json:
        _print_json(result)
    else:
        print(f"applied: {result['applied']}  sequence: {result['sequence']}  "
              f"revision: {result['revision']}  "
              f"first_capture_id: {result['first_capture_id']}  "
              f"settling_ms: {result['settling_ms']}")
        for k, v in result["settings"].items():
            print(f"{k}: {v}")
        if result["changed_by_device"]:
            print("changed_by_device: " + ", ".join(result["changed_by_device"]))
        if result.get("overridden_on_device"):
            print("overridden_on_device: " + ", ".join(result["overridden_on_device"]))
        if result["adc_fault"]:
            print(f"adc_fault: {result['adc_fault']}")


def _cmd_set(args):
    changes = _parse_assignments(args.items)
    if not changes:
        raise UsageError("set requires at least one NAME=VALUE")
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            if read_settings(tr) is None:
                raise UnsupportedFirmware(
                    f"remote control not supported by firmware "
                    f"{info.get('firmware_version')}")
            result = apply_settings(tr, changes,
                                    expected_revision=args.expect_revision)
        finally:
            tr.close()
    _print_apply_result(result, args.json)
    return 0


def _cmd_arm(args):
    changes = _parse_assignments(args.items)
    with usb_lock(timeout=USB_LOCK_TIMEOUT):
        tr, info = connect_device(device_spec=args.device)
        try:
            if read_settings(tr) is None:
                raise UnsupportedFirmware(
                    f"remote control not supported by firmware "
                    f"{info.get('firmware_version')}")
            result = apply_settings(tr, changes, action=1)
        finally:
            tr.close()
    _print_apply_result(result, args.json)
    return 0


def build_parser():
    lock_help = (
        f"USB lock: list, info, status, diag, capture, settings, limits, set and "
        f"arm share one lock file "
        f"({default_lock_path()}) with the OscilloAgent MCP server. A command that opens "
        f"the device waits up to {USB_LOCK_TIMEOUT:g} s for the lock, then fails "
        f"with exit code {Busy.exit_code}. There is no option to bypass the lock.")
    p = _Parser(prog="oscilloagent.py",
                description="Read captures from the OscilloAgent oscilloscope over USB.",
                epilog=lock_help)
    p.add_argument("--device", metavar="BUS:DEV", default=None,
                   help="select a device by USB bus and device number")

    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("list", help="list matching USB devices", epilog=lock_help)
    sp.set_defaults(func=_cmd_list)

    for cmd, help_text, fn in (
            ("info", "show decoded INFO", _cmd_info),
            ("status", "show decoded STATUS", _cmd_status),
            ("diag", "show recovery diagnostics", _cmd_diag),
            ("settings", "show current settings (firmware 0.4.0+)", _cmd_settings),
            ("limits", "show remote-control limits/caps (firmware 0.4.0+)", _cmd_limits)):
        sp = sub.add_parser(cmd, help=help_text, epilog=lock_help)
        sp.add_argument("--device", metavar="BUS:DEV", default=argparse.SUPPRESS)
        sp.add_argument("--json", action="store_true", help="JSON output")
        sp.set_defaults(func=fn)

    sp = sub.add_parser("set", help="change one or more settings with read-back",
                        epilog=lock_help)
    sp.add_argument("items", nargs="+", metavar="NAME=VALUE")
    sp.add_argument("--device", metavar="BUS:DEV", default=argparse.SUPPRESS)
    sp.add_argument("--expect-revision", type=int, default=None, metavar="N")
    sp.add_argument("--json", action="store_true", help="JSON output")
    sp.set_defaults(func=_cmd_set)

    sp = sub.add_parser("arm", help="arm a single capture (SING + RUN)",
                        epilog=lock_help)
    sp.add_argument("items", nargs="*", metavar="NAME=VALUE")
    sp.add_argument("--device", metavar="BUS:DEV", default=argparse.SUPPRESS)
    sp.add_argument("--json", action="store_true", help="JSON output")
    sp.set_defaults(func=_cmd_arm)

    sp = sub.add_parser("capture", help="read a capture and save bin/json/csv/png",
                        epilog=lock_help)
    sp.add_argument("--device", metavar="BUS:DEV", default=argparse.SUPPRESS)
    sp.add_argument("--out", metavar="DIR", default=".")
    sp.add_argument("--name", metavar="NAME", default=None)
    sp.add_argument("--timeout", type=float, default=10.0)
    sp.add_argument("--min-id", type=int, default=None, metavar="CAPTURE_ID",
                    help="accept only a capture with this or a later device ID")
    sp.add_argument("--no-png", action="store_true")
    sp.add_argument("--no-csv", action="store_true")
    sp.add_argument("--note", default="")
    sp.set_defaults(func=_cmd_capture)

    sp = sub.add_parser("convert", help="rebuild metadata/csv/png from a saved .bin")
    sp.add_argument("files", nargs="+", metavar="FILE.bin")
    sp.add_argument("--out", metavar="DIR", default=None)
    sp.add_argument("--name", metavar="NAME", default=None)
    sp.add_argument("--no-png", action="store_true")
    sp.add_argument("--no-csv", action="store_true")
    sp.add_argument("--note", default="")
    sp.set_defaults(func=_cmd_convert)

    return p


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if not getattr(args, "command", None):
            parser.print_usage(sys.stderr)
            raise UsageError("a command is required")
        if getattr(args, "device", None) is None:
            args.device = parser.get_default("device")
        return args.func(args)
    except SystemExit:
        raise
    except OscilloAgentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
