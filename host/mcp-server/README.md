# OscilloAgent MCP server

Minimal MCP server (mcp 2.x, Python >= 3.12) for the physical DSO201
oscilloscope. It reuses `host/oscilloagent.py` and has no other transport or
device-selection option: only Python code (tests) can inject a fake `connect`.

## Install and run

```sh
cd host/mcp-server
uv sync
uv run oscilloagent_mcp.py [--transport stdio|http] [--host 127.0.0.1] \
        [--port 8765] [--store DIR] [--control]
```

Default transport is stdio (logs go to stderr, stdout carries only MCP).
`--control` enables device settings control (firmware 0.4.0 or later):
`scope_get_settings`, `scope_set_settings`, `scope_arm`, and the
`since_capture_id` parameter of `scope_capture`. The flag is off by default and
in both transports; without it the tool list is exactly the 0.3.1 read-only
set and `scope_set_settings` is absent (the public path through the tunnel uses
the server without the flag). With `--control`, `scope_info` reports
`capabilities.read_only: false` and `settings_change_over_mcp: true`; the
instructions and tool texts describe control mode.
`--transport http` serves stateless Streamable HTTP with JSON responses at
`/mcp`; `--host` accepts only `127.0.0.1`, `localhost` or `::1` (there is no
authentication; use the OpenAI tunnel for remote access). Refuses to run as
root.

## Tools

- `scope_info()`: connection, decoded INFO, capabilities and limitations.
  `limitations` depends on the INFO firmware version: below 0.3.0 (and
  unknown/unparsable versions) include the 0.2.0 notes about DMA segment
  borders, 18 MHz ADC clock and the shifted screen waveform; 0.3.0 and above
  include notes that continuity is not verified, the CPU clock check is not
  yet confirmed on hardware, uncalibrated voltages, 1-20 us/div rate and
  inverted ADC counts.
- `scope_status()`: full STATUS plus time base/voltage range labels, `read_at`
  UTC time and source.
- `scope_diagnostics()`: recovery diagnostics for firmware 0.3.1 and later:
  the first episode since power-on and the latest episode (`DIAG` request
  0x54), with fault counters, outcomes, places, registers and the derived
  `finding` (`dma_not_fetching`, `adc_not_converting`, `adc_calibration_failed` or `undetermined`).
  Read-only, counters are never cleared. Firmware without 0x54 returns
  `supported: false` and `message: "DIAG is not supported by firmware X"`,
  not an error.
- `scope_get_settings()` (only with `--control`): current settings in human form
  (labels and derived `sample_period_ns`/`full_buffer_s`/`trigger_level_v`),
  revision, `allowed` values (labels, pixel limits for the current state, volt
  interval for the trigger level), transaction state, `adc_fault` and
  `input_window_v` (`min`/`max` at the input connector, rounded to 4 digits, with
  a note), `measurement_ready` and `not_ready_reasons` (`adc_fault`,
  `adc_recovery`, `hold`). Firmware before 0.4.0 returns `UNSUPPORTED_FIRMWARE`.
  Before choosing a range check `input_window_v`: the window is at the
  connector, x10 does not attenuate, and above it the amplifier drives the ADC
  pin outside its range and can overload it.
- `scope_set_settings(...)` (only with `--control`): changes one or more typed
  settings in one transaction and returns the result dict plus `input_window_v`,
  `measurement_ready`, `not_ready_reasons`, `next_step` (normal case names
  `since_capture_id=<first_capture_id>` AND `expected_revision=<revision>`;
  fault case says settings are applied but there is no measurement yet) and
  `expected_capture_seconds` (settling + full buffer; in SCAN mode the next step
  says to stop with run=HOLD). Labels are Literal enums; at least one parameter
  is required. `expected_revision` rejects with `SETTINGS_CONFLICT` if settings
  changed meanwhile. Out-of-range values and wrong types never reach COMMIT.
  Unknown result after COMMIT (timeout, transport error, unreadable SETTINGS
  until the deadline) returns `SETTINGS_STATE_UNKNOWN` ("settings may or may not
  have been applied; read scope_get_settings"); transport errors before COMMIT
  keep their USB code.
- `scope_arm(...)` (only with `--control`): optional settings plus action 1
  (SING + RUN, fresh capture); returns the same result fields.
- `scope_capture(cycle="any"|"new", timeout_s=10, note="", since_capture_id=None)`:
  opens the device, reads STATUS, reads one consistent capture, closes, stores
  it and returns JSON metadata plus a PNG image. `cycle="new"` waits for an ADC
  cycle that started after the request, or whose capture ID is unchanged but
  whose trigger came after it (NORM/SING sampling before the trigger). A failed
  read is an error; stored captures are never returned as a fallback.
  With `--control`, optional `since_capture_id` (device capture ID from
  `scope_set_settings`/`scope_arm`) accepts only a capture with this or a later
  ID, works in HOLD after a completed SING, sets
  `acquisition.adc_cycle="started_after_settings"`; `timeout_s` may be up to 60
  only with `since_capture_id` (otherwise up to 30), and when a full buffer needs
  longer than the timeout the NOT_READY hint says how long and what to do.
  Optional `expected_revision` (control mode only) must match the settings
  revision before the capture (the only accepted difference is a finished SING:
  revision = expected + 1, source device, mode SING, run HOLD), otherwise
  `SETTINGS_CONFLICT` and nothing is captured.
  With firmware >= 0.4.0 the server reads SETTINGS (0x55) before and after the
  capture in the same USB session (one retry on STALL/short/bad CRC; then
  `SETTINGS_UNVERIFIED`, transport errors keep their USB code) and STATUS once
  more at the end, and adds `settings_check` (`revision_before`,
  `revision_after`, `first_capture_id`, `capture_after_last_remote_change`,
  `changed_during_capture`). A capture is a measurement only when
  `measurement_valid` is true; `measurement_valid` and `invalid_reasons` (stable
  codes `settings_changed_during_capture`, `settings_changed_since_request`,
  `capture_settings_mismatch`, `adc_fault`, `adc_recovery`, `samples_lost`,
  `clock_inconsistent`) appear at top level and in `acquisition` (also in
  `record.json`). `new_measurement` is true only when the ADC cycle is new AND
  `measurement_valid` is true; `new_adc_cycle` keeps the plain ADC-cycle fact.
  An invalid capture is stored and shown with the flag, its summary starts with
  `NOT A VALID MEASUREMENT: <reasons>` and `next_step` tells to repeat with
  `since_capture_id = device_capture_id + 1` and the current revision. NotReady
  with SETTINGS showing scan_error or recovery_level returns `ADC_FAULT` with
  both values (run `scope_diagnostics`, wait, retry). A HOLD capture that
  finished earlier and whose header differs from present settings stays valid
  (the header holds its own scale) with a warning sentence.
  Older firmware returns `settings_check: null` and works as before with
  `measurement_valid` from the available checks (header flag, clock check);
  read-only mode keeps the same `scope_capture` parameters.
  A capture older than `first_capture_id` is reported in
  `acquisition.summary` as belonging to the earlier settings and has
  `new_measurement: false`.
  `acquisition.summary` is a plain-language sentence about the ADC cycle age
  (prefixed `NOT FROM THE PHYSICAL DEVICE (origin: ...)` for non-USB sources).
  `acquisition.adc_cycle` is `started_after_request`, `triggered_after_request`,
  `running_at_request`, `finished_before_request` or `unknown`.
  `statistics.edges` reports complete `voltage_rising_count` and
  `voltage_falling_count`, `first_edges` (first 100 as `[index, "rising"|"falling"]`)
  and `edges_truncated`; interval statistics use all edges. If PNG rendering
  fails (or the saved PNG cannot be read), the capture is still saved and
  returned without an image, with one warning; `capture.json` has `files.png: null`
  when no PNG was written.
- `scope_get_samples(capture_id, start=0, count=512, columns=["adc","time_us","volts_est"])`:
  exact stored samples in chunks, chronological order, nominal time from
  trigger, uncalibrated voltage estimates. `possible_gaps_after_index` lists
  segment-boundary gaps for 0.2.0 and is empty for 0.3.0. `gap_note` carries
  `clock_check` status: for 0.2.0 and missing clock check the samples are not
  proven continuous; for 0.3.0 it reports `consistent`/`loss_detected`/
  `inconsistent`/`not_measured` (never claims continuity is proved).
  `clock_check` and `clock_check_status` are returned too. Timing uses
  `adc_mode` (`continuous` conversion time or `timer` TIM1 period).
  Both `scope_get_samples` and `scope_measure` return `measurement_valid` and
  `invalid_reasons` from `record.json`; records made before this change or with a
  non-bool flag return null (never true). `scope_measure` adds one warning
  sentence when `measurement_valid` is not true.
- `scope_measure(capture_id, baud=None)`: deterministic measurements over all
  samples of a stored capture: logic levels, edges, period/frequency and UART
  8N1 decoding (text, bit time, baud estimate). `baud` is an optional known
  UART speed (50..1000000); omit it to estimate the bit time from the edges.
  The answer carries `clock_check`/`clock_check_status` and `warnings`; a
  `loss_detected` or `inconsistent` clock check adds a warning that time
  positions are unreliable.

## Errors

Tool failures return `is_error=true` with JSON
`{"code","message","hint"}`. Codes: `DEVICE_NOT_FOUND`, `ACCESS_DENIED`,
`MULTIPLE_DEVICES`, `USB_DISCONNECTED_OR_TIMEOUT`, `INTEGRITY`, `NOT_READY`,
`DEVICE_IN_HOLD`, `BUSY`, `STORE_FULL`, `STORE_ERROR`, `CAPTURE_NOT_FOUND`,
`STORED_CAPTURE_CORRUPT`, `INVALID_RANGE`, `PROTOCOL`, `SETTINGS_REJECTED`
(with `parameter`, `reason`, `rejection_code`), `SETTINGS_CONFLICT` (error 6),
`SETTINGS_UNVERIFIED`, `SETTINGS_STATE_UNKNOWN`, `ADC_FAULT` (with `scan_error`
and `recovery_level`), `UNSUPPORTED_FIRMWARE`, `INVALID_SETTING`.

## Storage

Default store: `$XDG_DATA_HOME/oscilloagent/captures` (or
`~/.local/share/oscilloagent/captures`), mode 0700. Each capture is a directory
`YYYYMMDDTHHMMSSZ-<8 random hex>` with `capture.bin/.json/.csv/.png` and
`record.json`. Captures are written in a temporary sibling directory and
renamed atomically. At 2000 captures the tool returns `STORE_FULL`; nothing is
deleted automatically. A lock file `.scopelab-mcp.lock` serialises USB
sessions across processes, independent of the environment and the store:
`/run/user/<uid>/.scopelab-mcp.lock` if `/run/user/<uid>` is an existing
directory owned by the current uid, otherwise `~/.scopelab-mcp.lock` (home
directory from `pwd.getpwuid(getuid()).pw_dir`). The lock path function and
flock context manager live in `host/oscilloagent.py` and are shared with the CLI
(`list`, `info`, `status`, `diag`, `capture` wait up to 10 s, then fail with exit code
5), so CLI and MCP sessions exclude each other. The file is opened with
`O_NOFOLLOW` and `O_CLOEXEC`, so a stdio server (reduced environment) and an
HTTP server, or servers with different `--store`, exclude each other.
