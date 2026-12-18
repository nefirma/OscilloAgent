"""Deterministic measurements for stored OscilloAgent captures.

Pure standard library, no I/O. ADC counts FALL when voltage RISES;
volts are uncalibrated estimates.
"""

import math

STANDARD_BAUDS = (300, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200,
                  230400, 250000, 460800, 500000, 921600)


def _median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return None
    m = n // 2
    return s[m] if n % 2 else (s[m - 1] + s[m]) / 2.0


def _levels(adc, volts):
    lo, hi = min(adc), max(adc)
    mid = (lo + hi) / 2.0
    high_adc = _median([v for v in adc if v < mid])  # high V = low counts
    low_adc = _median([v for v in adc if v >= mid])
    return {"adc_min": lo, "adc_max": hi, "adc_mean": sum(adc) / len(adc),
            "high_adc": high_adc, "low_adc": low_adc,
            "high_volts_est": round(volts(high_adc), 4),
            "low_volts_est": round(volts(low_adc), 4)}


def _edges(adc, levels):
    """Hysteresis edges; state 'high' means high voltage (low counts)."""
    thr = (levels["high_adc"] + levels["low_adc"]) / 2.0
    band = 0.1 * abs(levels["low_adc"] - levels["high_adc"])
    out, state = [], None
    for i, v in enumerate(adc):
        new = "high" if v < thr - band else "low" if v > thr + band else state
        if state is not None and new != state:
            for j in range(i - 1, -1, -1):  # exact thr crossing before i
                a, b = adc[j], adc[j + 1]
                if a != b and min(a, b) <= thr <= max(a, b):
                    out.append((j + (a - thr) / (a - b),
                                "rising" if new == "high" else "falling"))
                    break
        state = new
    return out


def _gap_between(gaps, p1, p2):
    return any(p1 < g + 1 and g < p2 for g in gaps)


def _periodic(edges, gaps, period_us):
    if period_us is None:
        return None
    rising = [p for p, d in edges if d == "rising"]
    intervals = [(p2 - p1) * period_us
                 for p1, p2 in zip(rising, rising[1:])
                 if not _gap_between(gaps, p1, p2)]
    if len(intervals) < 3:
        return None
    med = _median(intervals)
    spread = (max(intervals) - min(intervals)) / med
    # An edge is known to about one sample, so two intervals of an exact square
    # wave differ by up to two samples: allow that, but never more than 50 %.
    periodic = spread < max(0.05, min(0.5, 2.0 * period_us / med) + 1e-6)
    # The mean over all periods removes the rounding of one interval to samples.
    period = sum(intervals) / len(intervals) if periodic else med
    return {"period_us": round(period, 4), "frequency_hz": 1e6 / period,
            "is_periodic": periodic, "spread": round(spread, 4),
            "intervals": len(intervals)}


def _estimate_bit(edges, gaps):
    """Bit time in samples from neighbouring edge distances, or a reason."""
    dists = [p2 - p1 for (p1, _), (p2, _) in zip(edges, edges[1:])
             if not _gap_between(gaps, p1, p2)]
    if len(dists) < 4:
        return None, None, "too few edges to estimate the bit time"
    b = _median([d for d in dists if d < 1.5 * min(dists)])
    for _ in range(10):
        used = [d for d in dists if d < 9.5 * b]
        ns = [max(1, round(d / b)) for d in used]
        b = sum(d * n for d, n in zip(used, ns)) / sum(n * n for n in ns)
    used = [d for d in dists if d < 9.5 * b]
    ns = [max(1, round(d / b)) for d in used]
    residual = math.sqrt(sum((d - n * b) ** 2 for d, n in zip(used, ns))
                         / len(used)) / b
    if residual > 0.2:
        return None, None, "edge distances are not multiples of one bit time"
    return b, residual, None


def _char(byte):
    return chr(byte) if 32 <= byte <= 126 else "\\x%02x" % byte


def _uart(adc, edges, levels, gaps, period_us, baud, trigger_index):
    if period_us is None:
        return None, "sample period is unknown"
    residual = None
    if baud is not None:
        bit, bit_source = 1e6 / baud / period_us, "given"
    else:
        bit, residual, reason = _estimate_bit(edges, gaps)
        bit_source = "estimated"
        if bit is None:
            return None, reason
    if bit < 3:
        return None, "fewer than 3 samples per bit"
    thr = (levels["high_adc"] + levels["low_adc"]) / 2.0
    frames, incomplete, busy_until = [], 0, 0.0
    for start in [p for p, d in edges if d == "falling"]:
        if start < busy_until:
            continue
        centre9 = start + 9.5 * bit
        if round(centre9) >= len(adc):
            incomplete += 1
            break
        if adc[round(start + 0.5 * bit)] < thr:  # start bit must be low
            continue
        byte = 0
        for k in range(1, 9):
            if adc[round(start + (k + 0.5) * bit)] < thr:
                byte |= 1 << (k - 1)
        ok = adc[round(centre9)] < thr
        frames.append({"time_us": round((start - trigger_index) * period_us, 4),
                       "byte": byte, "char": _char(byte), "framing_ok": ok,
                       "crosses_gap": any(start - 0.5 <= g + 0.5 <= start + 10 * bit
                                          for g in gaps)})
        busy_until = start + 9.5 * bit
    if not frames:
        return None, "no complete UART frame"
    return ({"frames": frames, "incomplete": incomplete, "bit": bit,
             "bit_source": bit_source, "residual": residual,
             "period_us": period_us}, None)


def _uart_result(u):
    frames, bit, period_us = u["frames"], u["bit"], u["period_us"]
    bit_us = bit * period_us
    baud_estimate = round(1e6 / bit_us)
    nearest = min(STANDARD_BAUDS, key=lambda s: abs(s - baud_estimate))
    return {
        "format": "8N1",
        "bit_us": bit_us,
        "bit_source": u["bit_source"],
        "baud_estimate": baud_estimate,
        "nearest_standard_baud": nearest,
        "standard_error_percent": round((baud_estimate / nearest - 1) * 100, 2),
        "bit_residual": u["residual"],
        "samples_per_bit": bit,
        "text": "".join(f["char"] for f in frames if f["framing_ok"]),
        "frames": frames,
        "framing_errors": sum(1 for f in frames if not f["framing_ok"]),
        "frames_crossing_gap": sum(1 for f in frames if f["crosses_gap"]),
        "incomplete_frames": u["incomplete"],
    }


def _constant(levels):
    return {"signal": "constant", "levels": levels, "edges": None,
            "periodic": None, "uart": None,
            "uart_reason": "no edges: the level is constant"}


def measure(adc, period_us, trigger_index, gaps, volts, baud=None):
    """Measure stored ADC samples; see the module docstring for the contract."""
    if not adc:
        return _constant({"adc_min": None, "adc_max": None,
                          "adc_mean": None, "volts_mean": None})
    lo, hi = min(adc), max(adc)
    if hi - lo < 40:
        return _constant({"adc_min": lo, "adc_max": hi,
                          "adc_mean": sum(adc) / len(adc),
                          "volts_mean": round(sum(volts(v) for v in adc)
                                              / len(adc), 4)})
    levels = _levels(adc, volts)
    edges = _edges(adc, levels)
    times = [round((p - trigger_index) * period_us, 4) for p, _ in edges] \
        if period_us is not None else []
    diffs = [b - a for a, b in zip(times, times[1:])]
    edge_summary = {"count": len(edges),
                    "rising": sum(1 for _, d in edges if d == "rising"),
                    "falling": sum(1 for _, d in edges if d == "falling"),
                    "min_interval_us": round(min(diffs), 4) if diffs else None,
                    "first_us": times[0] if times else None,
                    "last_us": times[-1] if times else None}
    uart, reason = _uart(adc, edges, levels, gaps, period_us, baud, trigger_index)
    return {"signal": "changing", "levels": levels, "edges": edge_summary,
            "periodic": _periodic(edges, gaps, period_us),
            "uart": _uart_result(uart) if uart is not None else None,
            "uart_reason": reason}