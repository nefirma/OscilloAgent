import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "check_gaps.py"
if not TOOL.is_file():
    pytest.skip("check_gaps.py not present", allow_module_level=True)

TESTS_DIR = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "_gaps_test_oscilloagent", TESTS_DIR / "test_oscilloagent.py")
st = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(st)

PERIOD = 20
FOUT = 36000.0  # 720000 S/s / 36000 Hz = 20 samples per period
P_CYCLES = 100  # TIM1 ticks (10 * 10) in CPU cycles


def waveform(length=3072, loss_pos=None, loss_len=0, phase=0):
    out = []
    for i in range(length):
        t = i + (loss_len if loss_pos is not None and i >= loss_pos else 0)
        out.append(1000 if (t + phase) % PERIOD >= PERIOD // 2 else 3000)
    return out


def run_tool(tmp_path, samples, *, first_index=0, flags=0, clock_check=1,
             clock_excess=0, valid=3072, trigger_index=100, fout=FOUT):
    hb, data, raw = st.make_capture(
        valid=valid, first_index=first_index, trigger_index=trigger_index,
        samples=samples, flags=flags, clock_check=clock_check,
        clock_excess=clock_excess, tim1_psc=9, tim1_arr=9)
    path = tmp_path / "cap.bin"
    path.write_bytes(raw)
    res = subprocess.run(
        [sys.executable, "-B", str(TOOL), str(path), "--fout", str(fout)],
        capture_output=True, text=True, timeout=30)
    return res, res.returncode, res.stdout + res.stderr


def assert_phase_blind(output):
    assert "phase method: blind to losses that are multiples of" in output


@pytest.mark.parametrize("first_index", [0, 777])
def test_no_loss_pass_with_fine_clock_check(tmp_path, first_index):
    res, rc, out = run_tool(tmp_path, waveform(), first_index=first_index,
                            clock_check=1, clock_excess=0)
    assert rc == 0, out
    assert "PASS" in out
    assert_phase_blind(out)


@pytest.mark.parametrize("first_index", [1, 3071])
def test_no_loss_wrap_not_between_measured_blocks(tmp_path, first_index):
    res, rc, out = run_tool(tmp_path, waveform(), first_index=first_index,
                            clock_check=1, clock_excess=0)
    assert rc == 1, out
    assert "NOT MEASURABLE" in out
    assert "buffer wrap" in out
    assert "LOSS" not in out


@pytest.mark.parametrize("loss", [1, 3])
def test_loss_at_block_border(tmp_path, loss):
    samples = waveform(loss_pos=1024, loss_len=loss)
    res, rc, out = run_tool(tmp_path, samples, clock_check=1,
                            clock_excess=loss * P_CYCLES)
    assert rc == 2, out
    assert "LOSS" in out


@pytest.mark.parametrize("periods", [1, 2])
def test_loss_of_whole_signal_periods_clock_check_catches(tmp_path, periods):
    loss = periods * PERIOD
    samples = waveform(loss_pos=1024, loss_len=loss)
    res, rc, out = run_tool(tmp_path, samples, clock_check=1,
                            clock_excess=loss * P_CYCLES)
    assert rc == 2, out
    assert "LOSS" in out
    assert_phase_blind(out)


def test_loss_inside_block_is_jump_inside_block(tmp_path):
    samples = waveform(loss_pos=768, loss_len=1)
    res, rc, out = run_tool(tmp_path, samples, clock_check=1,
                            clock_excess=P_CYCLES)
    assert rc == 2, out
    assert "RESULT: LOSS" in out or "jump inside block" in out
    assert "NOT MEASURABLE" not in out


def test_loss_at_buffer_wrap(tmp_path):
    first_index = 777
    wrap_pos = 3072 - first_index
    samples = waveform(loss_pos=wrap_pos, loss_len=3)
    res, rc, out = run_tool(tmp_path, samples, first_index=first_index,
                            clock_check=1, clock_excess=3 * P_CYCLES)
    assert rc == 2, out
    assert "LOSS" in out
    assert "<- buffer wrap" in out


def test_flat_signal_not_measurable(tmp_path):
    res, rc, out = run_tool(tmp_path, [2048] * 3072)
    assert rc == 1, out
    assert "NOT MEASURABLE" in out


def test_signal_only_in_half_not_measurable(tmp_path):
    wave = waveform()
    samples = [2048] * 1536 + wave[1536:]
    res, rc, out = run_tool(tmp_path, samples)
    assert rc == 1, out
    assert "NOT MEASURABLE" in out


def test_0_2_0_capture_without_clock_check_exit3(tmp_path):
    res, rc, out = run_tool(tmp_path, waveform(), flags=1 << 1,
                            clock_check=0, clock_excess=0)
    assert rc == 3, out
    assert "NO LOSS SEEN modulo" in out
    assert "absolute loss unknown" in out
    assert_phase_blind(out)


def test_0_2_0_capture_phase_detects_loss(tmp_path):
    samples = waveform(loss_pos=1024, loss_len=3)
    res, rc, out = run_tool(tmp_path, samples, flags=1 << 1,
                            clock_check=0, clock_excess=0)
    assert rc == 2, out
    assert "LOSS" in out


def test_coarse_consistent_is_not_pass(tmp_path):
    res, rc, out = run_tool(tmp_path, waveform(), clock_check=2, clock_excess=0)
    assert rc == 3, out
    assert "NO LOSS SEEN modulo" in out
    assert "absolute loss unknown" in out
