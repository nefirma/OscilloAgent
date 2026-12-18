"""Fake OscilloAgent 0.4.0 device implementing requests 0x51..0x58.

Reusable by host and MCP tests.  It follows the binding interface rules from
2026-12-17_p4.0-interface.md for settings transactions, coupling rules and
capture reads.
"""
from __future__ import annotations

import struct
import threading
import zlib

import oscilloagent

OUTPUT_FREQUENCY_LABELS = oscilloagent.OUTPUT_FREQUENCY_LABELS
SCAN_PSC = oscilloagent.SCAN_PSC
SCAN_ARR = oscilloagent.SCAN_ARR

CAPS_MAX = [3, 18, 21, 218, 218, 98, 1, 1, 1, 6122, 15, 7]
CAPS_MIN_TAIL = [21, 21, 0, 22, 0, 0]  # ids 4,5,6,10,11,12
ABS_MAX = {i: CAPS_MAX[i - 1] for i in range(1, 13)}
ABS_MIN = {i: 0 for i in range(1, 13)}
for _sid, _v in zip((4, 5, 6, 10, 11, 12), CAPS_MIN_TAIL):
    ABS_MIN[_sid] = _v


def crc32(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def _coupled_range(current_range, probe):
    if probe == 1:
        return max(10, min(18, current_range + 9))
    return max(0, min(9, current_range - 9))


def _ks_limit(tbi):
    return oscilloagent.ks_limit(tbi)


def make_info(fw="0.4.0", readonly=0):
    data = bytearray(64)
    data[0:4] = b"SCLP"
    struct.pack_into("<HH", data, 4, 1, 64)
    fb = fw.encode("ascii")[:16]
    data[8:8 + len(fb)] = fb
    struct.pack_into("<II", data, 24, 0x11111111, 0x22222222)
    struct.pack_into("<HHHH", data, 32, 128, 3072, 1024, 6)
    data[40] = readonly
    return bytes(data)


def make_status(capture_state=0, scan_mode=0, sync_mode=0, run_hold=0,
                capture_id=0x10001, time_base_index=0, voltage_range_index=0,
                dma_errors=0, scan_stalls=0):
    data = bytearray(32)
    data[0:4] = b"SCST"
    struct.pack_into("<HB", data, 4, 1, capture_state)
    data[7] = scan_mode
    struct.pack_into("<I", data, 8, capture_id)
    data[12] = run_hold
    data[13] = sync_mode
    data[14] = time_base_index
    data[15] = voltage_range_index
    struct.pack_into("<HHH", data, 16, 100, 0, 20)
    data[22] = 0
    data[23] = 0
    struct.pack_into("<HH", data, 24, dma_errors, scan_stalls)
    return bytes(data)


def make_ack(error=0, token=0, param_id=0, value=0, staged_mask=0,
             sequence=0, revision=0):
    body = struct.pack("<cBBBHHHH", b"A", error & 0xFF, token & 0xFF,
                       param_id & 0xFF, value & 0xFFFF, staged_mask & 0xFFFF,
                       sequence & 0xFFFF, revision & 0xFFFF)
    return body + struct.pack("<I", crc32(body))


def make_caps(num_params=13, settling_ms=200, lifetime_ms=3000, features=7,
              writable_mask=0x3FFE, restart_mask=0x23FE,
              maximums=None, minimums=None):
    if maximums is None:
        maximums = CAPS_MAX
    if minimums is None:
        minimums = CAPS_MIN_TAIL
    data = bytearray(64)
    data[0:4] = b"SCPB"
    struct.pack_into("<HH", data, 4, 1, 64)
    struct.pack_into("<HHHH", data, 8, num_params, settling_ms, lifetime_ms,
                     features)
    struct.pack_into("<HH", data, 16, writable_mask, restart_mask)
    struct.pack_into("<12H", data, 20, *maximums)
    struct.pack_into("<6H", data, 44, *minimums)
    struct.pack_into("<I", data, 56, 0)
    struct.pack_into("<I", data, 60, crc32(bytes(data[:60])))
    return bytes(data)


def _rcc_cfgr(adcpre=2):
    v = 2  # PLL
    v |= (1 << 16)  # PLLSRC HSE
    v |= (7 << 18)  # PLLMUL x9 -> 72 MHz
    v |= (adcpre & 3) << 14
    return v


def make_capture(capture_id, values=None, samples=None, header_overrides=None):
    if values is None:
        values = [0, 0, 0, 128, 128, 0, 0, 0, 0, 3072, 0, 0, 0]
    if samples is None:
        samples = [2000] * 3072
    data = bytearray(3072 * 2)
    for i, v in enumerate(samples[:3072]):
        struct.pack_into("<H", data, i * 2, v & 0xFFFF)
    data = bytes(data)
    tbi = values[2] if 0 <= values[2] < 22 else 0
    psc = SCAN_PSC[tbi]
    arr = SCAN_ARR[tbi]
    h = {
        "protocol_version": 1,
        "header_size": 128,
        "capture_id": capture_id,
        "data_crc32": crc32(data),
        "buffer_size": 3072,
        "valid_samples": 3072,
        "first_index": 0,
        "trigger_index": 100,
        "segment_size": 1024,
        "significant_bits": 12,
        "trigger_kind": 1,
        "flags": 0,
        "rcc_cfgr": _rcc_cfgr(2),
        "tim1_psc": psc,
        "tim1_arr": arr,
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
        "v0": values[3],
        "vt": values[4],
        "vs": values[5],
        "km": 2956,
        "y_posm": 0,
        "y_posn": 0,
        "offset_calibration": 100,
        "range_calibration": 100,
        "time_base_index": values[2],
        "voltage_range_index": values[1],
        "attenuator": values[7],
        "sync_mode": values[0],
        "trigger_slope": values[6],
        "calibration_source": 0,
        "microvolts_per_pixel": oscilloagent.V_SCALE[values[1]],
        "nanoseconds_per_pixel": 1000,
        "trigger_threshold1": 3000,
        "trigger_threshold2": 1000,
        "dma_ccr1": 0,
        "dma_cndtr": 0,
        "usb_requests": 0,
        "trigger_position_menu": values[9],
        "run_hold": values[8],
        "clock_check": 0,
        "clock_excess": 0,
    }
    h.update(header_overrides or {})
    hb = bytearray(128)
    hb[0:4] = b"SCAP"
    struct.pack_into("<HH", hb, 4, h["protocol_version"], h["header_size"])
    struct.pack_into("<II", hb, 8, h["capture_id"], h["data_crc32"])
    struct.pack_into("<HHHHH", hb, 16, h["buffer_size"], h["valid_samples"],
                     h["first_index"], h["trigger_index"], h["segment_size"])
    struct.pack_into("<BB", hb, 26, h["significant_bits"], h["trigger_kind"])
    struct.pack_into("<II", hb, 28, h["flags"], h["rcc_cfgr"])
    struct.pack_into("<HHHH", hb, 36, h["tim1_psc"], h["tim1_arr"],
                     h["tim1_ccr1"], h["tim1_cr1"])
    struct.pack_into("<6I", hb, 44, h["adc1_cr1"], h["adc1_cr2"],
                     h["adc1_smpr1"], h["adc1_smpr2"], h["adc1_sqr1"], h["adc1_sqr3"])
    struct.pack_into("<8H", hb, 68, h["range_switches"], h["tim2_ccr4"],
                     h["tim2_arr"], h["v0"], h["vt"], h["vs"], h["km"], h["y_posm"])
    struct.pack_into("<h", hb, 84, h["y_posn"])
    struct.pack_into("<HH", hb, 86, h["offset_calibration"], h["range_calibration"])
    struct.pack_into("<6B", hb, 90, h["time_base_index"], h["voltage_range_index"],
                     h["attenuator"], h["sync_mode"], h["trigger_slope"],
                     h["calibration_source"])
    struct.pack_into("<II", hb, 96, h["microvolts_per_pixel"], h["nanoseconds_per_pixel"])
    struct.pack_into("<hh", hb, 104, h["trigger_threshold1"], h["trigger_threshold2"])
    struct.pack_into("<I", hb, 108, h["dma_ccr1"])
    struct.pack_into("<HHH", hb, 112, h["dma_cndtr"], h["usb_requests"],
                     h["trigger_position_menu"])
    struct.pack_into("<BB", hb, 118, h["run_hold"], h["clock_check"])
    struct.pack_into("<i", hb, 120, h["clock_excess"])
    struct.pack_into("<I", hb, 124, crc32(bytes(hb[:124])))
    return bytes(hb), data


class FakeScope040:
    def __init__(self, firmware="0.4.0", values=None, capture_id=0x10000):
        self.firmware = firmware
        self.control_enabled = firmware >= "0.4.0"
        self.values = list(values) if values is not None else [
            0, 0, 0, 128, 128, 0, 0, 0, 0, 3072, 0, 0, 0]
        self.values[12] = 0
        self.revision = 1
        self.source = 0
        self.state = 0
        self.sequence = 0
        self.error = 0
        self.error_parameter = 0
        self.named_mask = 0
        self.changed_mask = 0
        self.first_capture_id = 0
        self.scan_error = 0
        self.recovery_level = 0
        self.settling_ms = 0
        self.last_applied_ms = 0
        self.token = 0
        self.staged = {}
        self.staged_mask = 0
        self.expected_revision = 0
        self.pending = None
        self.pending_polls = 0
        self.apply_after_polls = 0
        self.corrupt_commit_ack = 0
        self.stall_commit_ack = False
        self.corrupt_settings_reads = 0
        self.couple_range_without_range = True
        self.calls = []
        self.hook = None
        self._lock = threading.Lock()
        self.capture_id = capture_id
        self.capture_state = 0
        self.scan_mode = 0
        self._capture_header = None
        self._capture_data = None
        self.caps = make_caps()
        self.info = make_info(firmware)

    # -- introspection helpers ------------------------------------------
    def settings_raw(self):
        return oscilloagent.parse_settings(self._settings_bytes())

    def values_dict(self):
        return {sid: self.values[sid - 1] for sid in range(1, 13)}

    def calls_for(self, request):
        return [c for c in self.calls if c[0] == request]

    def set_ready_capture(self, capture_id=None, values=None, samples=None,
                          header_overrides=None):
        cid = self.capture_id + 1 if capture_id is None else capture_id
        hb, data = make_capture(cid, values if values is not None else self.values,
                                samples, header_overrides)
        self._capture_header = hb
        self._capture_data = data
        self.capture_id = cid
        self.capture_state = 2
        self.scan_mode = 0
        return hb, data

    def complete_single_capture(self, capture_id=None):
        cid = capture_id
        if cid is None:
            cid = (self.first_capture_id if self.first_capture_id
                   else self.capture_id + 1)
        if self.values[8] != 1:
            self.values[8] = 1
            self.revision = self.revision + 1 if self.revision < 65535 else 1
            self.source = 3
        self.set_ready_capture(capture_id=cid)
        return cid

    def press_key(self, sid, value):
        values = list(self.values)
        values[sid - 1] = value
        if sid in range(1, 9) and values[sid - 1] != self.values[sid - 1]:
            self.first_capture_id = self.capture_id + 1
            self.capture_state = 0
            self.scan_mode = 0
            self._capture_header = None
            self._capture_data = None
        self.values = values
        if sid <= 12:
            self.revision = self.revision + 1 if self.revision < 65535 else 1
            self.source = 1

    # -- 0x55 / 0x56 / 0x57 / 0x58 -------------------------------------
    def _settings_bytes(self):
        data = bytearray(64)
        data[0:4] = b"SCSE"
        struct.pack_into("<HH", data, 4, 1, 64)
        struct.pack_into("<H", data, 8, self.revision)
        data[10] = self.source
        data[11] = self.state
        struct.pack_into("<H", data, 12, self.sequence)
        data[14] = self.error
        data[15] = self.error_parameter
        struct.pack_into("<HH", data, 16, self.named_mask, self.changed_mask)
        struct.pack_into("<I", data, 20, self.first_capture_id)
        vals = list(self.values)
        vals[12] = 0
        struct.pack_into("<13H", data, 24, *vals)
        data[50] = self.scan_error
        data[51] = self.recovery_level
        struct.pack_into("<HH", data, 52, self.settling_ms, 0)
        struct.pack_into("<I", data, 56, self.last_applied_ms)
        struct.pack_into("<I", data, 60, crc32(bytes(data[:60])))
        return bytes(data)

    def _reject(self, code, param):
        self.state = 3
        self.sequence = self.pending_seq
        self.error = code
        self.error_parameter = param
        self.named_mask = 0
        self.changed_mask = 0
        self.settling_ms = 0
        self.pending = None
        self.pending_polls = 0
        self.last_applied_ms += 100

    def _apply_pending(self):
        txn = self.pending
        expected = self.expected_revision
        old = list(self.values)
        new = list(old)
        for sid in range(1, 13):
            if sid in txn:
                new[sid - 1] = txn[sid]
        if expected not in (0, None) and expected != self.revision:
            self._reject(6, 0)
            return
        named_mode = 1 in txn
        named_run = 9 in txn
        named_range = 2 in txn
        named_probe = 8 in txn
        named_tb = 3 in txn
        named_v0 = 4 in txn
        named_vt = 5 in txn
        named_vs = 6 in txn
        named_tp = 10 in txn
        action = txn.get(13)

        # 2. FIT requires mode or action 1.
        if old[0] == 4 and not named_mode and action != 1:
            self._reject(8, 0)
            return

        # 3. Probe / range.
        if named_probe:
            probe = txn[8]
            if not named_range:
                if probe != old[7]:
                    new[1] = _coupled_range(old[1], probe) if self.couple_range_without_range else new[1]
            else:
                r = txn[2]
                if (probe == 0 and not 0 <= r <= 9) or (probe == 1 and not 10 <= r <= 18):
                    self._reject(7, 2)
                    return
                new[1] = r
            new[7] = probe
        elif named_range:
            r = txn[2]
            probe = new[7]
            if (probe == 0 and not 0 <= r <= 9) or (probe == 1 and not 10 <= r <= 18):
                self._reject(7, 2)
                return
            new[1] = r

        # 4. Mode / time base.
        mode = txn[1] if named_mode else new[0]
        tb = txn[3] if named_tb else new[2]
        if not named_mode:
            if mode == 0 and tb >= 15:
                new[0] = 3
            elif mode == 3 and tb < 15:
                new[0] = 0
        else:
            if (mode == 0 and tb >= 15) or (mode == 3 and tb < 15):
                self._reject(7, 1)
                return
            new[0] = mode
        new[2] = tb

        # run named value before action/mode rules
        if named_run:
            new[8] = txn[9]

        # 5. Action.
        if action == 1:
            if named_mode and txn[1] != 2:
                self._reject(7, 13)
                return
            if named_run and txn[9] == 1:
                self._reject(7, 13)
                return
            new[0] = 2
            new[8] = 0
        elif action == 2:
            if named_run and txn[9] == 1:
                self._reject(7, 13)
                return
            new[8] = 0

        # 6. V0 / VT / VS.
        if named_v0:
            new[3] = txn[4]
        if named_vs:
            new[5] = txn[6]
        vs = new[5]
        vt_min = 21 + vs
        vt_max = 218 - vs
        if named_v0 and not named_vt:
            delta = new[3] - old[3]
            vt = old[4] + delta
            vt = max(vt_min, min(vt_max, vt))
            new[4] = vt
        if named_vt:
            new[4] = txn[5]
        if named_vt:
            if not vt_min <= new[4] <= vt_max:
                self._reject(7, 5)
                return
        elif named_vs:
            if not vt_min <= new[4] <= vt_max:
                self._reject(7, 6)
                return

        # 7. TP.
        if named_tp:
            tp = txn[10]
            lim = _ks_limit(new[2])
            if not 3072 - lim <= tp <= 3072 + lim:
                self._reject(7, 10)
                return
            new[9] = tp
        elif new[2] != old[2] or new[1] != old[1]:
            new[9] = 3072

        # 8. Mode change without run named -> RUN.
        if new[0] != old[0] and not named_run:
            new[8] = 0

        changed = [sid for sid in range(1, 13)
                   if new[sid - 1] != old[sid - 1]]
        acquisition_change = (
            any(sid in range(1, 9) for sid in changed)
            or (old[8] == 0 and new[8] == 1)
            or action is not None)
        changed_by_device_mask = 0
        for sid in changed:
            if not (self.pending_mask & (1 << sid)):
                changed_by_device_mask |= 1 << sid
        if changed:
            self.revision = self.revision + 1 if self.revision < 65535 else 1
            self.source = 2
        if acquisition_change:
            self.first_capture_id = (self.capture_id + 1) & 0xFFFFFFFF
            self._capture_header = None
            self._capture_data = None
            self.capture_state = 0
            self.scan_mode = 0
        self.settling_ms = (200 if any(sid in (2, 4, 8) for sid in changed)
                            else 0)
        self.values = new
        self.values[12] = 0
        self.state = 2
        self.sequence = self.pending_seq
        self.error = 0
        self.error_parameter = 0
        self.named_mask = self.pending_mask
        self.changed_mask = changed_by_device_mask
        self.last_applied_ms += 100
        self.pending = None
        self.pending_polls = 0
        self.token = 0

    def _handle_stage(self, value, index):
        if self.state == 1:
            return make_ack(error=2, token=0, param_id=index & 0xFF,
                            sequence=self.pending_seq, revision=self.revision)
        token_in = (index >> 8) & 0xFF
        sid = index & 0xFF
        if sid == 0:
            if token_in != 0:
                return make_ack(error=1, token=0, param_id=0,
                                sequence=self.sequence, revision=self.revision)
            self.staged = {}
            self.staged_mask = 0
            self.expected_revision = value
            self.token = (self.token % 255) + 1
            self.pending_seq = (self.sequence + 1) & 0xFFFF
            return make_ack(error=0, token=self.token, param_id=0,
                            value=0, staged_mask=0,
                            sequence=self.pending_seq, revision=self.revision)
        if self.token == 0 or token_in != self.token:
            return make_ack(error=1, token=token_in, param_id=sid,
                            sequence=self.sequence, revision=self.revision)
        if sid > 13:
            return make_ack(error=3, token=token_in, param_id=sid,
                            sequence=self.sequence, revision=self.revision)
        if sid == 13:
            if value > 2:
                return make_ack(error=4, token=token_in, param_id=sid,
                                value=value, staged_mask=self.staged_mask,
                                sequence=self.sequence, revision=self.revision)
        else:
            if not ABS_MIN[sid] <= value <= ABS_MAX[sid]:
                return make_ack(error=4, token=token_in, param_id=sid,
                                value=value, staged_mask=self.staged_mask,
                                sequence=self.sequence, revision=self.revision)
        self.staged[sid] = value
        self.staged_mask |= 1 << sid
        return make_ack(error=0, token=token_in, param_id=sid, value=value,
                        staged_mask=self.staged_mask,
                        sequence=self.sequence, revision=self.revision)

    def _handle_commit(self, value, index):
        if self.state == 1:
            return make_ack(error=2, token=0, param_id=0,
                            sequence=self.pending_seq, revision=self.revision)
        token_in = (index >> 8) & 0xFF
        low = index & 0xFF
        if self.token == 0 or token_in != self.token or low != 0:
            return make_ack(error=1, token=token_in, param_id=0,
                            sequence=self.sequence, revision=self.revision)
        self.token = 0
        if value == 0 or value != self.staged_mask:
            self.staged = {}
            self.staged_mask = 0
            return make_ack(error=5, token=token_in, param_id=0, value=value,
                            staged_mask=0, sequence=self.sequence,
                            revision=self.revision)
        mask = value
        self.pending = dict(self.staged)
        self.pending_mask = mask
        self.pending_polls = self.apply_after_polls
        self.state = 1
        self.staged = {}
        self.staged_mask = 0
        ack = make_ack(error=0, token=token_in, param_id=0, value=mask,
                       staged_mask=mask, sequence=self.pending_seq,
                       revision=self.revision)
        if self.corrupt_commit_ack > 0:
            self.corrupt_commit_ack -= 1
            return b"\x00" * 16
        if self.stall_commit_ack:
            self.stall_commit_ack = False
            raise oscilloagent.Stall()
        return ack

    def _handle_settings(self):
        if self.state == 1:
            if self.pending_polls > 0:
                self.pending_polls -= 1
            else:
                self._apply_pending()
        raw = self._settings_bytes()
        if self.corrupt_settings_reads > 0:
            self.corrupt_settings_reads -= 1
            bad = bytearray(raw)
            bad[20] ^= 0xFF
            return bytes(bad)
        return raw

    def _handle_capture(self, value, index, length):
        if self._capture_header is None or self.capture_state != 2:
            raise oscilloagent.Stall()
        hb = self._capture_header
        data = self._capture_data
        id16 = struct.unpack_from("<I", hb, 8)[0] & 0xFFFF
        if value == 0 and index == 0:
            return hb
        if value == id16 and index == 0:
            return hb
        if value == id16 and 1 <= index <= 6:
            return data[(index - 1) * 1024:index * 1024]
        raise oscilloagent.Stall()

    def control_in(self, request, value=0, index=0, length=0, timeout_ms=2000):
        with self._lock:
            self.calls.append((request, value, index, length))
        if self.hook is not None:
            result = self.hook(request, value, index, length)
            if result is not None:
                return result
        if request == 0x51:
            if length != 64:
                raise oscilloagent.Stall()
            return self.info
        if request == 0x52:
            if length != 32:
                raise oscilloagent.Stall()
            last_id = self.capture_id if self.capture_id is not None else 0x10001
            return make_status(
                capture_state=self.capture_state, scan_mode=self.scan_mode,
                sync_mode=self.values[0], run_hold=self.values[8],
                capture_id=last_id, time_base_index=self.values[2],
                voltage_range_index=self.values[1])
        if request == 0x53:
            return self._handle_capture(value, index, length)
        if request == 0x54:
            raise oscilloagent.Stall()
        if request == 0x55:
            if length != 64 or not self.control_enabled:
                raise oscilloagent.Stall()
            return self._handle_settings()
        if request == 0x56:
            if length != 64 or value != 0 or index != 0 or not self.control_enabled:
                raise oscilloagent.Stall()
            return self.caps
        if request == 0x57:
            if length != 16 or not self.control_enabled:
                raise oscilloagent.Stall()
            return self._handle_stage(value, index)
        if request == 0x58:
            if length != 16 or not self.control_enabled:
                raise oscilloagent.Stall()
            return self._handle_commit(value, index)
        raise oscilloagent.Stall()

    def close(self):
        pass
