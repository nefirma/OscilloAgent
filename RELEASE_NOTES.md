# OscilloAgent release notes

## v0.4.1 — Experimental Preview (rename)

ScopeLab is now **OscilloAgent**: repository `nefirma/OscilloAgent`, CLI
`./oscilloagent`, Python modules `oscilloagent` and `oscilloagent_mcp`,
environment variables `OSCILLOAGENT_*`, MCP server name `oscilloagent`. The
reason is that the name ScopeLab is used by several other projects.

- Names only. No functional change in the host tools, the MCP server, the
  gateway or the flash tool; MCP tool names (`scope_*`) and the USB protocol
  are unchanged.
- Firmware: unchanged. The physically tested firmware is **0.4.0**;
  `./oscilloagent build` still produces the accepted image byte for byte
  (BIN `2242cf47...`, LIB+APP DFU `518dbc22...`). The firmware keeps its
  internal ScopeLab names (start screen, version macro).
- Host/MCP server version 0.4.1. No new hardware acceptance: tested with the
  automated tests and with read-only MCP access to the device.
- Compatibility: former `SCOPELAB_*` environment variables are still
  accepted; the USB lock file and the OAuth scope names keep their former
  names (see "Former names" in `README.md`).
- Data directories are now `~/.local/share/oscilloagent` and
  `~/.cache/oscilloagent`.
- All limitations of v0.4.0 below still apply.

## v0.4.0 — Experimental Preview (published as ScopeLab)


First public release. Experimental: tested on one device; the generic write
procedure (`./oscilloagent flash` / `restore`) has not been tested on a physical
device; `./oscilloagent backup` was tested on the device. Supported: Linux x86_64,
DSO201 / DSO Nano v1 with the original bootloader. OscilloAgent replaces LIB and
APP together.

### Features

- Firmware 0.4.0 for the DSO201 with USB control transfers alongside the
  mass-storage interface:
  - read-only capture protocol version 1 (`INFO`, `STATUS`, `GET_CAPTURE`,
    `DIAG`), with header/data CRC and capture-ID consistency checks;
  - recovery diagnostics (`DIAG`, request 0x54) for firmware 0.3.1 and later;
  - settings control requests 0x55-0x58: read settings, change one or more
    settings in one transaction, verified read-back, settings revision,
    first capture ID after a change, and a single-capture arm command;
  - settings safety fields: `input_window_v`, `measurement_ready`,
    `not_ready_reasons`.
- Host CLI `host/oscilloagent.py`: list/info/status/diag/settings/limits/set/arm/
  capture/convert, bin/json/csv/png output, shared USB lock.
- MCP server `host/mcp-server/oscilloagent_mcp.py`: local stdio/HTTP server,
  read-only by default, `--control` for settings tools; tools `scope_info`,
  `scope_status`, `scope_diagnostics`, `scope_capture`, `scope_get_samples`,
  `scope_measure`, plus `scope_get_settings`, `scope_set_settings`,
  `scope_arm` and `since_capture_id` in control mode.
- Optional OAuth gateway `host/mcp-gateway/` for remote MCP access through a
  reverse SSH tunnel (off by default; templates and consent page in English).
- Firmware distribution as changes to the public dso-firmware sources:
  `./oscilloagent build DIR` (or `--download`) takes the pinned upstream commit, verifies every file,
  applies the OscilloAgent changes and confirms a byte-identical build of the
  accepted firmware. No firmware image and no STMicroelectronics file is
  distributed (see `THIRD_PARTY.md`).
- One entry point `./oscilloagent` (`check`, `build`, `backup`, `flash`,
  `restore`, `info`, `mcp`); `tools/oscilloagent_flash.py` writes only LIB and APP (never the bootloader or
  settings) and
  decides PASS by read-back; `make_dfu.py`, `check_image.py`, `check_gaps.py`,
  `archive_captures.sh`.
- Documentation: install, flashing, local MCP, safety, protocol.

### Physical acceptance results

Physical acceptance of firmware 0.4.0 on a DSO201 on 18 December 2026
(reviewer decision: accepted for operation with known limitations; firmware
not changed). Result: **11 PASS, 3 FAIL**. The three FAIL steps remain FAIL.

| Step | Status |
|---|---|
| 0. Open input, 19 ranges | PASS |
| USB disconnect/connect, with device restart | PASS |
| 1. Signal and generator timing (-289 ppm) | PASS |
| 2. Reference captures, `check_gaps` | PASS |
| 3. Duty cycle, 4 frequencies | PASS |
| 4. 500 changes of 20/50 us/Div, 0 deviations | PASS |
| 5. Modes | PASS |
| 6. HOLD and read-back | PASS |
| 7. Trigger | **FAIL** |
| 8. Volts | **FAIL** |
| 9. Rejected settings | PASS |
| 10. All 22 time bases | PASS |
| 11. 60-minute endurance | **FAIL** |
| 12. Settings restore | PASS |

In all steps the ADC and DMA fault counters, capture stalls and recovery
episodes were 0.

#### The three FAIL steps

- **7. Trigger.** A 6.5 V trigger level, above the signal, fired on the edge
  overshoot at x1 2 V/Div. The "trigger level above the signal" check is not
  proven on that range.
- **8. Volts.** x1 0.5 and 1 V/Div were accurate. x1 2-10 V/Div and x10
  20-100 V/Div read about 0.3-0.6 V high and about 5% high in amplitude; x1
  2-10 V/Div has a 2-3 V edge overshoot. The step threshold was not relaxed.
- **11. Endurance.** After 1654 iterations without deviations the capture
  store reached 2000 entries, then 801 further attempts returned
  `STORE_FULL`. Captures covered about 30 minutes; the second half was checked
  by state polling only.

### Known limitations

- Voltages are uncalibrated estimates (`calibration.trusted` is always false).
  Only x1 0.5 and 1 V/Div were accurate in acceptance; x1 2-10 V/Div and x10
  20-100 V/Div have the offset and amplitude error above.
- Trigger verification is incomplete; the trigger level is stored in screen
  pixels, so changing the range changes the effective voltage level. With the
  trigger overwrite flag, `index_reliable` is false.
- The capture store limit is 2000 entries, then `STORE_FULL`. Use
  `tools/archive_captures.sh check` and `archive`; archive moves old captures
  and deletes nothing.
- Sample continuity is not proven. Circular DMA removes software gaps, but the
  CPU clock check is not proven on hardware and `continuity.verified` is always
  false.
- 11 sensitive ranges are `NOT_MEASURED`: x1 10/20/50 mV/Div, 0.1/0.2 V/Div
  and x10 0.2/0.5/1/2/5/10 V/Div. Never apply 5 V to them. The x10 setting
  does not attenuate. See `docs/SAFETY.md`.
- `scope_measure` does not report duty cycle; an agent computes it from samples.
- Two clients or a key press can change settings between operations; captures
  do not mix, and the change is visible in `settings_check`. Pass
  `expected_revision` to detect conflicts.
- FIT, cursors, SD card, calibration and flash writes over USB are not
  available.
- On 2, 5 and 10 s/Div acceptance checks capture and levels only, not frequency.
- The tested unit's battery is faulty: power on, reboot and flash only with the
  probe disconnected from any signal. An interrupted write can leave LIB and APP
  incomplete; restore from backup (`./oscilloagent restore`).
- The MCP server does not know what is connected to the input and does not
  forbid a dangerous range; check `input_window_v` before choosing a range.

### Two-LLM experiment facts

On 18 December 2026 the same known signal was measured by two agents in
separate runs. Signal: an Arduino-based reference generator, 0/5 V square wave, nominal
8 MHz / 5871 = 1362.63 Hz, corrected for the generator clock (-289 ppm) to
1362.24 Hz. Probe x1; 5 V signal. The frequency was not given to the agents;
both followed the rule to start at x1 10V/Div.

| Agent | Sequence | Frequency | Levels | Duty | ADC codes |
|---|---|---|---|---|---|
| OpenCode `engineer` (cloud model) | 10V/Div -> 1V/Div, ground 80 px | 1362.3 Hz | 0.02 / 4.89 V | 50.0% | 436..2904; 0 and 4095 not reached |
| OpenCode `engineer-local` (local Qwen4-35B-A3B model, all 11 answers) | 10V/Div -> 1V/Div, ground 80 px | 1362.3 Hz | 0.02 / 4.89 V | 50.0% | 436..2899; 0 and 4095 not reached |

Both agents read `scope_info.limitations`, identified the 10V/Div edge
overshoot as a range artifact and made the final measurement at 1V/Div. They
did not choose 0.5V/Div because 5 V does not fit its input window. Frequency
deviation from the expected value was 0.005%.

Notes: the Qwen4 report contained a wrong explanation of the 0.5V/Div window
(the decision itself was correct) and fragments in other languages. Claude
Code with a new connection was not tested on the device.
