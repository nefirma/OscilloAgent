#!/usr/bin/env python3
"""OscilloAgent P3: looks for lost samples in the whole capture (every 512 samples and at the buffer wrap). Signal: the scope's own generator (TIM4), which
runs from the same clock as the ADC timer, so the phase of the edges is exact and a lost sample shifts it.
Copyright (C) 2026 OscilloAgent.
usage: check_gaps.py CAPTURE.bin [--fout HZ] [--external-clock]   default 10000 Hz
The phase method is blind to losses that are a multiple of the signal period.
In --external-clock mode the signal span (hi - lo, counts) is always printed.
A short partial first/last segment next to the physical buffer wrap (fewer than
8 edges) is checked against edges predicted from the measured block on the
other side of the wrap; this prints a LIMITATION line listing the losses k the
phase method cannot see there. A good result in that case needs the fine CPU
clock check and is reported as PASS WITH LIMITATION.
exit 0: PASS / PASS WITH LIMITATION (phase shows no loss and fine clock check is consistent)
exit 1: NOT MEASURABLE (with the reason)
exit 2: loss, jump inside a block, or a clock check that reports loss/inconsistency
exit 3: no loss seen by phase, but absolute loss is unknown (no usable clock check)"""
import argparse
import math
import sys
from pathlib import Path

sys.dont_write_bytecode = True

_ROOT = Path(__file__).resolve().parents[1]
_HOST = _ROOT / 'host'
if not (_HOST / 'oscilloagent.py').is_file():
    print('error: cannot find host/oscilloagent.py', file=sys.stderr)
    raise SystemExit(1)
sys.path.insert(0, str(_HOST))
import oscilloagent as cli

# a sharp edge is seen up to one sample late, so the residuals of a good block spread over almost 1 sample
FIT_TOLERANCE = 1.35
LOSS_THRESHOLD = 0.6
MAX_CLOCK_PPM = 1000.0
# A sample of the short wrap remainder is only compared with `mid` when it is
# farther than this guard from every predicted edge. Real gen10 edges fit the
# fitted period within 0.25 sample (logs/gen10-diagnosis); 0.6 leaves room for
# that plus edge interpolation and noise while still testing most remainder
# samples. Chosen by simulation of the synthetic cases (C4): no false loss and
# enough testable samples.
WRAP_GUARD = 0.6


def _segments(phys):
    segs = []
    first = 0
    for i, p in enumerate(phys):
        if p % 512 == 511 or i == len(phys) - 1:
            segs.append((first, i + 1))
            first = i + 1
    return segs


def _block_edges_both(adc, b, e, up, dn, mid):
    """Both edge polarities with hysteresis and linear interpolation."""
    edges = []
    state = None
    for i in range(b, e):
        v = adc[i]
        if v > up:
            new = 1
        elif v < dn:
            new = 0
        else:
            new = state
        if new is not None and state is not None and new != state:
            j = i - 1
            if new == 1:
                while j >= b and adc[j] >= mid:
                    j -= 1
            else:
                while j >= b and adc[j] <= mid:
                    j -= 1
            if j >= b and adc[j] != adc[j + 1]:
                edges.append((j + (adc[j] - mid) / (adc[j] - adc[j + 1]), new))
        if new is not None:
            state = new
    return edges


def _block_edges(adc, b, e, up, dn, mid):
    edges = []
    high = False
    for i in range(b, e):
        v = adc[i]
        if v > up:
            high = True
        elif v < dn and high:
            j = i - 1
            while j >= b and adc[j] < mid:
                j -= 1
            if j >= b and adc[j] != adc[j + 1]:
                edges.append(j + (adc[j] - mid) / (adc[j] - adc[j + 1]))
            else:
                edges.append(float(i))
            high = False
    return edges


def _not_measurable(reason):
    print(f'NOT MEASURABLE: {reason}')
    return 1



def _fit_period(block_rows):
    """Least squares: one offset per block, common half period, polarity term."""
    snn = snp = spp = snx = spx = 0.0
    for _idx, _b, _e, rows in block_rows:
        mx, mn, mp = (sum(r[i] for r in rows) / len(rows) for i in range(3))
        for x, n, pol in rows:
            snn += (n - mn) ** 2
            snp += (n - mn) * (pol - mp)
            spp += (pol - mp) ** 2
            snx += (n - mn) * (x - mx)
            spx += (pol - mp) * (x - mx)
    det = snn * spp - snp * snp
    if abs(det) < 1e-12:
        return None
    half = (snx * spp - spx * snp) / det
    if half <= 0:
        return None
    return half, (snn * spx - snp * snx) / det


def _predict_wrap_edges(phase, half, pol_term, x_lo, x_hi):
    """Edges of the fitted signal around [x_lo, x_hi] from the neighbour block."""
    n_lo = int(math.floor((x_lo - phase) / half)) - 3
    n_hi = int(math.ceil((x_hi - phase) / half)) + 3
    edges = []
    for n in range(n_lo, n_hi + 1):
        pol = 1 if n % 2 else 0
        edges.append((phase + n * half + (pol - 0.5) * pol_term, pol))
    edges.sort()
    return edges


def _predicted_side(x, pred):
    """Side of `mid` at position x, or None closer than WRAP_GUARD to an edge."""
    if min(abs(x - edge) for edge, _pol in pred) <= WRAP_GUARD:
        return None
    return [pol for edge, pol in pred if edge < x][-1]


def _wrap_remainder(adc, mid, seg, phase, half, pol_term, period, direction):
    """Test the short partial segment next to the wrap against predicted edges."""
    b, e = seg
    ks = range(1, math.ceil(period) + 1)
    pred = _predict_wrap_edges(phase, half, pol_term, b - ks[-1], e + ks[-1])
    sides = [(i, _predicted_side(i, pred)) for i in range(b, e)]
    testable = [(i, side) for i, side in sides if side is not None]
    mismatches = sum((adc[i] > mid) != bool(side) for i, side in testable)
    # After a loss of k the samples of a tail are k later; before the wrap (head)
    # they are k earlier. A loss counts as visible only if it surely changes a
    # sample: one that lands near an edge may still read the old level.
    sign = 1 if direction == 'after' else -1
    blind = [k for k in ks
             if all(_predicted_side(i + sign * k, pred) in (None, side)
                    for i, side in testable)]
    return {"samples": e - b, "testable": len(testable),
            "mismatches": mismatches, "blind": blind}


def _external_clock(adc, phys, fout, nominal_period, header):
    sc = sorted(adc)
    lo = sc[len(adc) // 20]
    hi = sc[-len(adc) // 20]
    print(f'signal span: {hi - lo} counts')
    if hi - lo < 100:
        return _not_measurable('no usable signal')
    up = hi - (hi - lo) / 4
    dn = lo + (hi - lo) / 4
    mid = (hi + lo) / 2
    half_nom = nominal_period / 2.0
    segs = _segments(phys)
    block_rows = []
    missing_full = []
    short_partials = {}
    for idx, (b, e) in enumerate(segs):
        is_partial_end = (e - b) < 512 and (idx == 0 or idx == len(segs) - 1)
        edges = _block_edges_both(adc, b, e, up, dn, mid)
        if len(edges) < 8:
            if not is_partial_end:
                missing_full.append((b, e, len(edges)))
            else:
                short_partials[idx] = len(edges)
            continue
        n = edges[0][1]          # parity of n matches edge polarity
        prev = edges[0][0]
        rows = []
        for x, pol in edges:
            n += round((x - prev) / half_nom)
            prev = x
            rows.append((x, float(n), float(pol) - 0.5))
        block_rows.append((idx, b, e, rows))
    if missing_full:
        b, e, n = missing_full[0]
        return _not_measurable(
            f'samples {b}..{e - 1}: only {n} edges; every 512-sample block must be measured')
    if not block_rows:
        return _not_measurable('too few measured blocks')

    fit = _fit_period(block_rows)
    if fit is None:
        return _not_measurable('edges do not determine the period')
    half_fit, pol_term = fit
    period_fit = 2.0 * half_fit
    ppm = (nominal_period / period_fit - 1.0) * 1e6
    if abs(ppm) > MAX_CLOCK_PPM and len(block_rows) > 2:
        # a jump inside one block distorts the common period: fit without that block
        for k in range(len(block_rows)):
            part = _fit_period(block_rows[:k] + block_rows[k + 1:])
            if part is None or abs(nominal_period / (2.0 * part[0]) - 1.0) * 1e6 > MAX_CLOCK_PPM:
                continue
            idx, b, e, rows = block_rows[k]
            rs = [x - n * part[0] - pol * part[1] for x, n, pol in rows]
            if max(rs) - min(rs) > FIT_TOLERANCE:
                print(f'jump inside block: samples {b}..{e - 1} '
                      f'(edge phase spread {max(rs) - min(rs):.2f} samples)')
                print('RESULT: jump inside block')
                return 2
    print(f'fitted period: {period_fit:.6f} samples')
    print(f'clock difference: {ppm:+.1f} ppm')
    if abs(ppm) > MAX_CLOCK_PPM:
        print(f'NOT MEASURABLE: fitted clock difference {ppm:+.1f} ppm exceeds 1000 ppm')
        print('limitation: wrong frequency or an even loss that this method '
              'cannot tell from a clock difference')
        return 1

    measured = {}
    bad_fit = []
    for idx, b, e, rows in block_rows:
        rs = []
        for x, n, pol in rows:
            rs.append(x - n * half_fit - pol * pol_term)
        c = sum(rs) / len(rs)
        spread = max(rs) - min(rs)
        if spread > FIT_TOLERANCE:
            bad_fit.append((idx, b, e, spread))
        else:
            measured[idx] = c
    if bad_fit:
        bad_ids = {item[0] for item in bad_fit}
        neighbours_ok = True
        for idx, _b, _e, _spread in bad_fit:
            for nidx in (idx - 1, idx + 1):
                if not (0 <= nidx < len(segs)):
                    continue
                if nidx in measured:
                    continue
                if nidx in bad_ids:
                    neighbours_ok = False
                    continue
                b2, e2 = segs[nidx]
                if (e2 - b2) < 512 and (nidx == 0 or nidx == len(segs) - 1):
                    continue
                neighbours_ok = False
        if not neighbours_ok:
            return _not_measurable('edges do not fit the signal period and neighbours do not fit')
        for _idx, b, e, spread in bad_fit:
            print(f'jump inside block: samples {b}..{e - 1} '
                  f'(edge phase spread {spread:.2f} samples)')
        print('RESULT: jump inside block')
        return 2

    if len(measured) < 2:
        return _not_measurable('too few measured blocks')

    seg_of = []
    for idx, (b, e) in enumerate(segs):
        seg_of.extend([idx] * (e - b))
    wrap_index = None
    for i in range(1, len(phys)):
        if phys[i] == 0 and phys[i - 1] == 3071:
            wrap_index = i
            break
    short = None
    if wrap_index is not None:
        before, after = seg_of[wrap_index - 1], seg_of[wrap_index]
        if before in measured and after in measured:
            pass
        elif (before in measured) != (after in measured):
            missing_idx = after if before in measured else before
            neighbor_idx = before if before in measured else after
            b, e = segs[missing_idx]
            is_partial_end = (e - b) < 512 and (
                missing_idx == 0 or missing_idx == len(segs) - 1)
            if not (is_partial_end and missing_idx in short_partials):
                return _not_measurable('buffer wrap is not between two measured blocks')
            direction = 'after' if missing_idx == after else 'before'
            short = (missing_idx, neighbor_idx, direction)
        else:
            return _not_measurable('buffer wrap is not between two measured blocks')
    elif len(phys) == 3072:
        if 0 not in measured or (len(segs) - 1) not in measured:
            return _not_measurable('buffer wrap is not between two measured blocks')

    kept = sorted(measured)
    worst = 0.0
    loss_phase = False
    total = low = high = 0.0
    for i1, i2 in zip(kept, kept[1:]):
        p, q = measured[i1], measured[i2]
        b, _e = segs[i2]
        lost = -((q - p + period_fit / 2) % period_fit - period_fit / 2)
        print(f'between samples {b - 1} and {b}: lost {lost:+.2f} samples '
              f'(uncertainty about 0.5, modulo {period_fit:.1f})'
              f'{"  <- buffer wrap" if phys[b] == 0 else ""}')
        total += lost
        low, high = min(low, total), max(high, total)
        worst = max(worst, abs(lost), high - low)
        if worst >= LOSS_THRESHOLD:
            loss_phase = True

    if hasattr(cli, 'clock_check_info'):
        cc = cli.clock_check_info(header)
    else:
        cc = {'status': 'not_measured', 'missing_samples': None,
              'resolution_samples': None}
    status = cc['status']
    if status == 'loss_detected':
        print(f'clock check: loss_detected, missing samples {cc["missing_samples"]}')
    else:
        print(f'clock check: {status}')

    remainder = None
    if short is not None:
        missing_idx, neighbor_idx, direction = short
        remainder = _wrap_remainder(
            adc, mid, segs[missing_idx], measured[neighbor_idx],
            half_fit, pol_term, period_fit, direction)
        ks = ', '.join(str(k) for k in remainder['blind'])
        print(f'LIMITATION: only {remainder["samples"]} samples {direction} the buffer wrap '
              f'({remainder["testable"]} testable); the phase method there cannot see a loss '
              f'of k = {ks} samples; only the CPU clock check covers them')

    if loss_phase:
        print(f'RESULT: LOSS, largest phase shift {worst:.2f} samples')
        return 2
    if remainder is not None and remainder['mismatches'] > 0:
        print(f'RESULT: LOSS at the buffer wrap: {remainder["mismatches"]} of '
              f'{remainder["testable"]} testable samples are on the wrong side of mid')
        return 2
    if status == 'loss_detected':
        print(f'RESULT: LOSS by clock check: {cc["missing_samples"]} missing samples')
        return 2
    if status == 'inconsistent':
        print('RESULT: clock check inconsistent; time positions unreliable')
        return 2
    if remainder is not None:
        fine_clock = (status == 'consistent'
                      and cc.get('resolution_samples') == 0
                      and cc.get('missing_samples') == 0)
        if not fine_clock:
            extra = (' with 0 testable samples' if remainder['testable'] == 0 else '')
            return _not_measurable(
                'short remainder at the buffer wrap' + extra +
                f' needs the fine clock check (clock check: {status})')
        if remainder['testable'] == 0:
            return _not_measurable(
                'short remainder at the buffer wrap has 0 testable samples')
        print(f'RESULT: PASS WITH LIMITATION, no loss by phase and clock check, '
              f'largest phase shift {worst:.2f} samples')
        return 0
    if status == 'consistent' and cc.get('resolution_samples') == 0:
        print(f'RESULT: PASS, no loss by phase and clock check, '
              f'largest phase shift {worst:.2f} samples')
        return 0
    print(f'RESULT: NO LOSS SEEN modulo {period_fit:.3f} samples, absolute loss unknown')
    return 3



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('file')
    ap.add_argument('--fout', type=float, default=10000)
    ap.add_argument('--external-clock', action='store_true')
    a = ap.parse_args()
    try:
        raw = Path(a.file).read_bytes()
    except OSError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    try:
        if len(raw) != 6272:
            raise cli.IntegrityError('wrong file size')
        h = cli.parse_header(raw[:128])
        adc, phys = cli.decode_samples(h, raw[128:])
        t = cli.timing_info(h)
    except cli.OscilloAgentError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    if t['sample_rate_hz'] is None:
        return _not_measurable('unknown sample rate')
    period = t['sample_rate_hz'] / a.fout
    if period < 8:
        return _not_measurable(
            f'only {period:.1f} samples per period, choose a faster time base or a lower frequency')
    print(f'{a.file}: id {h["capture_id"]}, {t["sample_rate_hz"]:.1f} S/s, '
          f'{period:.3f} samples per period')
    print(f'phase method: blind to losses that are multiples of {period:.3f} samples')
    if a.external_clock:
        return _external_clock(adc, phys, a.fout, period, h)
    sorted_adc = sorted(adc)
    lo = sorted_adc[len(adc) // 20]
    hi = sorted_adc[-len(adc) // 20]
    if hi - lo < 100:
        return _not_measurable('no usable signal')
    up = hi - (hi - lo) / 4
    dn = lo + (hi - lo) / 4
    mid = (hi + lo) / 2

    segs = _segments(phys)
    measured = {}
    bad_fit = []
    missing_full = []
    for idx, (b, e) in enumerate(segs):
        is_partial_end = (e - b) < 512 and (idx == 0 or idx == len(segs) - 1)
        edges = _block_edges(adc, b, e, up, dn, mid)
        if len(edges) < 4:
            if not is_partial_end:
                missing_full.append((b, e, len(edges)))
            continue
        ref = edges[0]
        d = [((x - ref + period / 2) % period) - period / 2 for x in edges]
        spread = max(d) - min(d)
        if spread > FIT_TOLERANCE:
            bad_fit.append((idx, b, e, spread))
            continue
        measured[idx] = ref + (max(d) + min(d)) / 2

    if missing_full:
        b, e, n = missing_full[0]
        return _not_measurable(
            f'samples {b}..{e - 1}: only {n} edges; every 512-sample block must be measured')

    if bad_fit:
        bad_ids = {item[0] for item in bad_fit}
        neighbours_ok = True
        for idx, _b, _e, _spread in bad_fit:
            for nidx in (idx - 1, idx + 1):
                if not (0 <= nidx < len(segs)):
                    continue
                if nidx in measured:
                    continue
                if nidx in bad_ids:
                    neighbours_ok = False
                    continue
                b2, e2 = segs[nidx]
                if (e2 - b2) < 512 and (nidx == 0 or nidx == len(segs) - 1):
                    continue  # a short partial block at an end is exempt
                neighbours_ok = False
        if not neighbours_ok:
            return _not_measurable('edges do not fit the signal period and neighbours do not fit')
        for _idx, b, e, spread in bad_fit:
            print(f'jump inside block: samples {b}..{e - 1} '
                  f'(edge phase spread {spread:.2f} samples)')
        print('RESULT: jump inside block')
        return 2

    if len(measured) < 2:
        return _not_measurable('too few measured blocks')

    seg_of = []
    for idx, (b, e) in enumerate(segs):
        seg_of.extend([idx] * (e - b))
    wrap_index = None
    for i in range(1, len(phys)):
        if phys[i] == 0 and phys[i - 1] == 3071:
            wrap_index = i
            break
    if wrap_index is not None:
        before, after = seg_of[wrap_index - 1], seg_of[wrap_index]
        if before not in measured or after not in measured:
            return _not_measurable('buffer wrap is not between two measured blocks')
    elif len(phys) == 3072:
        if 0 not in measured or (len(segs) - 1) not in measured:
            return _not_measurable('buffer wrap is not between two measured blocks')

    kept = sorted(measured)
    worst = 0.0
    loss_phase = False
    total = low = high = 0.0   # a loss inside a block shows up as two small steps: look at the sum
    for i1, i2 in zip(kept, kept[1:]):
        p, q = measured[i1], measured[i2]
        b, _e = segs[i2]
        lost = -((q - p + period / 2) % period - period / 2)
        print(f'between samples {b - 1} and {b}: lost {lost:+.2f} samples '
              f'(uncertainty about 0.5, modulo {period:.1f})'
              f'{"  <- buffer wrap" if phys[b] == 0 else ""}')
        total += lost
        low, high = min(low, total), max(high, total)
        worst = max(worst, abs(lost), high - low)
        if worst >= LOSS_THRESHOLD:
            loss_phase = True

    if hasattr(cli, 'clock_check_info'):
        cc = cli.clock_check_info(h)
    else:
        cc = {'status': 'not_measured', 'missing_samples': None,
              'resolution_samples': None}
    status = cc['status']
    if status == 'loss_detected':
        print(f'clock check: loss_detected, missing samples {cc["missing_samples"]}')
    else:
        print(f'clock check: {status}')

    if loss_phase:
        print(f'RESULT: LOSS, largest phase shift {worst:.2f} samples')
        return 2
    if status == 'loss_detected':
        print(f'RESULT: LOSS by clock check: {cc["missing_samples"]} missing samples')
        return 2
    if status == 'inconsistent':
        print('RESULT: clock check inconsistent; time positions unreliable')
        return 2
    if status == 'consistent' and cc.get('resolution_samples') == 0:
        print(f'RESULT: PASS, no loss by phase and clock check, '
              f'largest phase shift {worst:.2f} samples')
        return 0
    print(f'RESULT: NO LOSS SEEN modulo {period:.3f} samples, absolute loss unknown')
    return 3


if __name__ == '__main__':
    sys.exit(main())
