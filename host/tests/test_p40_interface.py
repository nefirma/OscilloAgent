"""P4.0 review 1: input-window functions from the shared interface."""
import re
import sys
from pathlib import Path

import pytest

HOST_DIR = Path(__file__).resolve().parents[1]
ROOT = HOST_DIR.parent
sys.path.insert(0, str(HOST_DIR))
import oscilloagent  # noqa: E402


# Menu.c exists after ./oscilloagent build (build/src) or in a full firmware checkout.
MENU_C = [ROOT / "build" / "src" / "DS0201_APP" / "source" / "Menu.c",
          ROOT / "DS0201_APP" / "source" / "Menu.c"]


def test_km_table_matches_menu_c():
    found = [p for p in MENU_C if p.is_file()]
    if not found:
        pytest.skip("firmware sources not present; run ./oscilloagent build first")
    text = found[0].read_text(encoding="utf-8")
    m = re.search(r"Km\s*\[\s*20\s*\]\s*=[^{]*\{(.*?)\};", text, re.S)
    assert m, "Km array not found in Menu.c"
    body = re.sub(r"//[^\n]*", "", m.group(1))
    nums = [int(x) for x in re.findall(r"\d+", body)]
    assert nums[:19] == oscilloagent.KM_TABLE
    assert len(oscilloagent.KM_TABLE) == 19


def test_connector_counts_per_volt_expected_groups():
    # The handoff gives approximate values (about 0.1%); the exact formula is
    # evaluated in oscilloagent.
    for idx in (0, 1, 2, 3):
        assert oscilloagent.connector_counts_per_volt(idx) == pytest.approx(3464, rel=2e-3)
    for idx in (4, 5, 6):
        assert oscilloagent.connector_counts_per_volt(idx) == pytest.approx(459.4, rel=2e-3)
    for idx in (7, 8, 9):
        assert oscilloagent.connector_counts_per_volt(idx) == pytest.approx(44.2, rel=2e-3)
    for idx in (10, 11, 12):
        assert oscilloagent.connector_counts_per_volt(idx) == pytest.approx(3464, rel=2e-3)
    for idx in (13, 14, 15):
        assert oscilloagent.connector_counts_per_volt(idx) == pytest.approx(787, rel=2e-3)
    for idx in (16, 17, 18):
        assert oscilloagent.connector_counts_per_volt(idx) == pytest.approx(89.9, rel=2e-3)


def test_zero_adc_code_and_input_window():
    assert oscilloagent.zero_adc_code(0, 120) == pytest.approx(2048.0)
    zero = oscilloagent.zero_adc_code(0, 220)
    assert zero == pytest.approx(2048.0 - 100 * 4096 / 2956)
    cpv = oscilloagent.connector_counts_per_volt(0)
    vmin, vmax = oscilloagent.input_window_volts(0, 120)
    assert vmax == pytest.approx(2048.0 / cpv)
    assert vmin == pytest.approx((2048.0 - 4095.0) / cpv)
    assert vmin < 0 < vmax
    # higher voltage -> lower ADC code: vmax maps to 0, vmin maps to 4095
    vmin2, vmax2 = oscilloagent.input_window_volts(0, 220)
    assert vmax2 == pytest.approx(zero / cpv)
    assert vmin2 == pytest.approx((zero - 4095.0) / cpv)
    assert (zero - vmax2 * cpv) == pytest.approx(0.0)
    assert (zero - vmin2 * cpv) == pytest.approx(4095.0)


def test_displayed_volts_per_connector_volt_groups():
    for idx in range(0, 10):
        assert oscilloagent.displayed_volts_per_connector_volt(idx) == pytest.approx(1.0, rel=5e-3)
    for idx in (10, 11, 12):
        assert oscilloagent.displayed_volts_per_connector_volt(idx) == pytest.approx(9.8, rel=5e-3)
    for idx in (13, 14, 15):
        assert oscilloagent.displayed_volts_per_connector_volt(idx) == pytest.approx(16.6, rel=5e-3)
    for idx in (16, 17, 18):
        assert oscilloagent.displayed_volts_per_connector_volt(idx) == pytest.approx(18.4, rel=5e-3)


def test_invalid_range_index_rejected():
    for bad in (-1, 19, True, "0"):
        with pytest.raises(oscilloagent.InvalidSetting):
            oscilloagent.connector_counts_per_volt(bad)
