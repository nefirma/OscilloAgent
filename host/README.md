# OscilloAgent host CLI

`oscilloagent.py` reads the latest complete oscillogram from the OscilloAgent
oscilloscope over USB (vendor control transfers, protocol
`docs/USB_CAPTURE_PROTOCOL.md`) and saves raw data, metadata, CSV and PNG.
Only Python 3 is required; PNG rendering uses matplotlib (imported lazily).

## Install the udev rule

The rule `70-oscilloagent.rules` gives the user access to device 0483:5720.
Installing it requires root:

```sh
sudo cp host/70-oscilloagent.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Then reconnect the oscilloscope.

## Commands

```sh
python3 host/oscilloagent.py list                  # matching USB devices
python3 host/oscilloagent.py info [--json]         # decoded INFO
python3 host/oscilloagent.py status [--json]       # decoded STATUS
python3 host/oscilloagent.py diag [--json]         # DIAG records: first and latest recovery episode
python3 host/oscilloagent.py settings [--json]     # current settings (firmware 0.4.0+)
python3 host/oscilloagent.py limits [--json]       # remote control capabilities/limits (0.4.0+)
python3 host/oscilloagent.py set NAME=VALUE... [--expect-revision N] [--json]
python3 host/oscilloagent.py arm [NAME=VALUE...] [--json]  # single capture: SING + RUN
python3 host/oscilloagent.py capture [--out DIR] [--name NAME] [--timeout 10] \
        [--min-id CAPTURE_ID] [--no-png] [--no-csv] [--note TEXT]
python3 host/oscilloagent.py convert FILE.bin [...] [--out DIR] [--name NAME] \
        [--no-png] [--no-csv] [--note TEXT]
```

The `settings`, `limits`, `set` and `arm` commands use remote control from
firmware 0.4.0 (requests 0x55..0x58, see `docs/USB_CAPTURE_PROTOCOL.md`). With
older firmware they report `remote control not supported by firmware X` and
exit with a non-zero code. Setting names for `set`/`arm`: `mode`,
`voltage_range`, `time_base`, `ground_position_px`, `trigger_level_px`,
`trigger_level_v`, `trigger_sensitivity_px`, `trigger_slope`, `probe`, `run`,
`trigger_position_px`, `output_frequency`, `measure_display`; an unknown name
prints the allowed list. Label values (`mode`, `voltage_range`, `time_base`,
`trigger_slope`, `probe`, `run`, `output_frequency`, `measure_display`) are
accepted as strings or indices. `trigger_level_v` is set in volts relative to
ground (uncalibrated estimate) and cannot be combined with `trigger_level_px`;
an out-of-range value reports the allowed volt interval. A change is applied
in one transaction (BEGIN, STAGE..., COMMIT) with a verified read-back; after
`COMMIT` a lost or corrupt reply is not repeated — the result is determined by
polling 0x55 with the sequence number. A device rejection (codes 1..8) prints
the code, parameter and reason and exits with a non-zero code.
`--expect-revision N` rejects a change if the device revision has already
changed. `capture --min-id` accepts only a capture with this or a newer device
ID (comparison modulo 2^32).

The MCP server is read-only by default; control tools (`scope_get_settings`,
`scope_set_settings`, `scope_arm`, and `since_capture_id` on `scope_capture`)
are enabled only by the `--control` flag.

The results of `settings`, `set` and `arm` also include `input_window_v`
(`min`/`max` in volts at the input connector and an explanation),
`measurement_ready` and `not_ready_reasons` (`adc_fault`, `adc_recovery`,
`hold`); `next_step` in `set`/`arm` names both `since_capture_id` and
`expected_revision`. If the transaction result after `COMMIT` is unknown
(timeout, transport error, unreadable SETTINGS before the deadline),
`set`/`arm` report `SETTINGS_STATE_UNKNOWN`: settings may have been applied —
check them with the `settings` command.

The input-window functions in `host/oscilloagent.py` are the single source of
truth for the input: `connector_counts_per_volt`, `zero_adc_code`,
`input_window_volts` and `displayed_volts_per_connector_volt` from `KM_TABLE`
in `Menu.c`. The window is defined at the input connector (not at the probe);
the x10 setting does not attenuate, and beyond the window the amplifier drives
the ADC input out of range and can overload it.

If several OscilloAgent devices are found, specify `--device BUS:DEV`.

Commands that open the device (`list`, `info`, `status`, `diag`, `capture`,
`settings`, `limits`, `set`, `arm`) use the same USB lock file as the MCP
server (`/run/user/<uid>/.scopelab-mcp.lock`, otherwise
`~/.scopelab-mcp.lock`) for the whole USB session. They wait up to 10 s for
the lock, then exit with a message and exit code 5. There is no way to bypass
the lock (details in `--help`).

## Files

- `NAME.bin` — 128-byte header and 6144 bytes of data, exactly as received.
- `NAME.json` — `format: oscilloagent-capture-1`: raw header (fields and register
  hex), host time with UTC offset, firmware (`null` in `convert`), SHA-256 of
  the `.bin` file, ADC statistics, timing, continuity, trigger, ranges,
  calibration, flags and warnings.
- `NAME.csv` — chronological samples: `index,physical_index,segment,time_us,adc,volts_est`.
  Time is nominal, sample 0 is at the trigger position; 9 digits after the
  decimal point in microseconds (1 ps resolution). If the sample rate is
  unknown, the time column is empty.
- `NAME.png` — two plots: all valid samples and a ±150 sample zoom around the
  trigger; each has one step line `volts_est` on the left axis (dots on every
  sample in the zoom), the right axis is only a scale of the same samples in
  ADC codes (not drawn for a constant function); vertical trigger line,
  dashed lines at possible gaps, legend "trigger" / "possible gap", label
  "uncalibrated".

Existing files are never overwritten. Files are written under a temporary
name and renamed. `.bin` and `.json` are saved first; if matplotlib is
missing, PNG is skipped with a warning (exit code 0).

## Data limitations

- Voltage is an uncalibrated estimate (`calibration.trusted` is always false).
- Sample continuity is never considered proven: `continuity.verified` is
  always false, `continuity.lost_samples` is always null.
- Firmware 0.2.0: flag bit 1 is always set, `continuity.architecture` is
  `software_rearm`, continuity at DMA segment boundaries is not checked:
  gaps are possible after physical indices 1023, 2047 and 3071
  (`possible_gaps_after_index`), `clock_check.status` is `not_measured`.
- Firmware 0.3.0: DMA is circular in hardware, flag bit 1 is clear,
  `continuity.architecture` is `circular_dma`, `possible_gaps_after_index` is
  empty. This removes software gaps but does not prove the absence of lost
  samples. The `clock_check` fields (`status`: `consistent`, `loss_detected`,
  `inconsistent`, `not_measured`, `missing_samples`, `resolution_samples`: 0
  for fine and 2 for coarse, `excess_cycles`, `period_cycles`, `scope`) give a
  check by CPU cycle count; for `loss_detected` and `inconsistent`, `warnings`
  contains a warning that time positions are unreliable. With `consistent` the
  sample count matches the CPU clock, but the method itself is not yet
  confirmed on hardware. For a short capture (flag bit 4) `first_index` may be
  1.
- The tool computes frequencies (`f_TIM1`, sample period and rate, ADC clock,
  conversion time) from header registers and the assumption of an 8 MHz
  crystal. These are nominal, not measured values. In `adc_mode: continuous`
  (CONT=1, firmware 0.3.0 on bases 0..4) the sample period equals the ADC
  conversion time; in `adc_mode: timer` it equals the TIM1 period. Warnings
  appear for an ADC clock > 14 MHz (from header registers), when the TIM1
  trigger period is shorter than the ADC conversion time (actual sample rate
  below nominal), and for an unknown clock source.
- After a `GET_CAPTURE` request (including a rejected one) the device does not
  start a new capture for up to 1 s; in HOLD mode new captures do not start.
- The trigger is checked from data only for `edge`; with the trigger overwrite
  flag set, `index_reliable` is false.

## Recovery diagnostics (firmware 0.3.1)

Request 0x54 returns two DIAG records: the first episode after power-on
(`wIndex=0`) and the latest episode (`wIndex=1`). The `diag` command prints
both records (human-readable or `--json`), including the derived field
`finding` (`dma_not_fetching` — ADC converts, DMA does not fetch;
`adc_not_converting` — ADC produces no conversions; `adc_calibration_failed` —
ADC calibration did not complete, measurement did not start; `undetermined`),
outcome names (`outcome_name`) and place names (`place_name`). Firmware 0.3.0
and older answers 0x54 with STALL: the command reports that diagnostics are
not supported by the firmware and exits with code 0. Error counters for DMA,
scan stalls and calibration timeouts accumulate since power-on, saturate and
are never cleared, even after a successful recovery. Recovery levels
(1 — power cycle ADC1, 2 — full ADC1 reset via RCC, 3 — repeated full reset
with a 1000 ms pause) and the record format are described in
`docs/USB_CAPTURE_PROTOCOL.md`.

## Exit codes

- `0` — success.
- `1` — usage or file error.
- `2` — device not found or no access permission.
- `3` — capture not ready (the error text includes STATUS and a hint; if the
  `dma_errors`/`scan_stalls` counters are non-zero or grew during the wait,
  the message says so, together with a pointer to `diag`).
- `4` — transport or data integrity error.
- `5` — the USB lock file is held by another process for more than 10 s.

For `set`/`arm`, a settings protocol rejection (for example a revision
conflict or an invalid value combination) is a non-zero code with the reason;
wrong types and out-of-range values are rejected before COMMIT is sent to the
device.
