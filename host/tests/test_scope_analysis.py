import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scope_analysis  # noqa: E402


def uart_wave(text, bit_samples, start=50.0, n=3072, high=500, low=2800):
    """Synthetic 8N1 UART waveform; the sample at index i shows the level at
    time i, idle high, with exact float edge positions."""
    levels = []
    for ch in text.encode("ascii"):
        levels.append(0)  # start bit, low voltage
        levels.extend((ch >> i) & 1 for i in range(8))  # data, LSB first
        levels.append(1)  # stop bit, high voltage
    wave = []
    for i in range(n):
        t = i - start
        if t < 0:
            wave.append(high)
        else:
            k = int(t / bit_samples)
            wave.append(high if k >= len(levels) or levels[k] == 1 else low)
    return wave


def run(adc, period_us=1.1666667, trigger_index=0, gaps=None, baud=None,
        volts=lambda a: (2048 - a) / 400):
    return scope_analysis.measure(adc, period_us, trigger_index,
                                  gaps or [], volts, baud)


TEXT = "STATUS BITRATE\\x0d\\x0a"  # printable chars as-is, \r \n escaped


def test_uart_decode_estimated_bit():
    adc = uart_wave("STATUS BITRATE\r\n", 7.44)
    r = run(adc)
    assert r["signal"] == "changing"
    u = r["uart"]
    assert u is not None, r["uart_reason"]
    assert u["text"] == TEXT
    assert u["framing_errors"] == 0
    assert u["bit_source"] == "estimated"
    expected_baud = 1e6 / (7.44 * 1.1666667)
    assert u["baud_estimate"] == pytest.approx(expected_baud, rel=0.01)
    assert u["samples_per_bit"] == pytest.approx(7.44, abs=0.1)
    assert u["frames"][0]["time_us"] == pytest.approx(50 * 1.1666667, abs=1.0)


def test_uart_decode_given_baud():
    adc = uart_wave("STATUS BITRATE\r\n", 7.44)
    r = run(adc, baud=115200)
    u = r["uart"]
    assert u is not None, r["uart_reason"]
    assert u["bit_source"] == "given"
    assert u["text"] == TEXT
    assert u["framing_errors"] == 0
    assert u["bit_residual"] is None
    assert u["nearest_standard_baud"] == 115200


def test_uart_wrong_given_baud_differs():
    adc = uart_wave("STATUS BITRATE\r\n", 7.44)
    r = run(adc, baud=19200)
    u = r["uart"]
    assert u is None or u["text"] != TEXT


def test_constant_signal():
    r = run([500] * 100)
    assert r["signal"] == "constant"
    assert r["uart"] is None
    assert r["edges"] is None and r["periodic"] is None
    assert r["uart_reason"] == "no edges: the level is constant"
    assert r["levels"]["adc_min"] == 500 and r["levels"]["adc_max"] == 500


def test_square_wave_periodic():
    adc = [500 if (i % 20) < 10 else 2800 for i in range(3072)]
    r = run(adc, period_us=1.0)
    p = r["periodic"]
    assert p is not None and p["is_periodic"]
    assert p["frequency_hz"] == pytest.approx(1e6 / 20.0, rel=0.005)
    # the uart path runs without crashing on this signal too
    assert r["uart"] is None or isinstance(r["uart"], dict)


def test_fast_square_wave_frequency_is_not_rounded_to_samples():
    """Few samples per period: one interval is wrong by up to one sample."""
    for per in (15.1, 8.57, 5.3, 4.093):
        adc = [500 if (i / per) % 1.0 < 0.5 else 2800 for i in range(3072)]
        p = run(adc)["periodic"]
        assert p["is_periodic"]
        assert abs(p["frequency_hz"] * per * 1.1666667e-6 - 1) < 5e-4


def test_uneven_pulses_are_not_periodic():
    """Alternating long and short periods, also with few samples in each."""
    for a, b in ((10, 14), (4, 8), (100, 110)):
        adc = []
        while len(adc) < 3072:
            for n in (a, b):
                adc += [500] * (n // 2) + [2800] * (n - n // 2)
        assert not run(adc[:3072])["periodic"]["is_periodic"]


def test_frame_crossing_gap():
    adc = uart_wave("STATUS BITRATE\r\n", 7.44)
    gap = round(50.0 + 3 * 7.44)  # inside the first frame
    r = run(adc, gaps=[gap])
    u = r["uart"]
    assert u is not None, r["uart_reason"]
    assert any(f["crosses_gap"] for f in u["frames"])
    assert u["frames_crossing_gap"] >= 1


def test_voltage_polarity():
    adc = uart_wave("STATUS BITRATE\r\n", 7.44)
    r = run(adc, volts=lambda a: (2048 - a) / 400)
    edges = scope_analysis._edges(adc, r["levels"])
    assert edges[0][1] == "falling"  # idle high -> start bit is low voltage
    assert r["levels"]["high_volts_est"] > r["levels"]["low_volts_est"]


def test_empty_capture():
    r = run([])
    assert r["signal"] == "constant"
    assert r["levels"] == {"adc_min": None, "adc_max": None,
                           "adc_mean": None, "volts_mean": None}
    assert r["edges"] is None and r["periodic"] is None and r["uart"] is None
    assert r["uart_reason"] == "no edges: the level is constant"


def test_unknown_sample_period():
    adc = [500 if (i % 20) < 10 else 2800 for i in range(3072)]
    r = run(adc, period_us=None)
    assert r["signal"] == "changing"
    assert r["edges"]["count"] > 0
    assert r["edges"]["first_us"] is None
    assert r["periodic"] is None
    assert r["uart"] is None
    assert r["uart_reason"] == "sample period is unknown"


def test_too_few_samples_per_bit():
    adc = uart_wave("STATUS BITRATE\r\n", 2.0)
    r = run(adc)
    assert r["uart"] is None
    assert r["uart_reason"] == "fewer than 3 samples per bit"