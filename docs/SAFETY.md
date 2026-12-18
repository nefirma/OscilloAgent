# Analog input safety

The DSO201 input amplifier is powered from +/-5 V. When the input signal
exceeds the selected range window, the amplifier tries to drive the ADC pin
outside 0-3 V through a 22 ohm resistor. This is not display clipping: it can
overload the ADC pin of the microcontroller.

**No input voltage limit in this document is guaranteed safe.** The windows
below are calculated, and only a 0-5 V signal was applied on the device.
OscilloAgent and its authors give no rated maximum input voltage for any range.

## Input voltages confirmed on the device

Physical acceptance on one DSO201 on 18 December 2026 applied only a 0/5 V
square wave (about 1.36 kHz) through a x1 probe. No other amplitude, no
negative voltage and no voltage above 5 V was tested.

| Range | 0/5 V signal applied | Ground position |
|---|---|---|
| x1 0.5 V/Div | yes | 40 px |
| x1 1 V/Div | yes | 80 px |
| x1 2, 5, 10 V/Div | yes | acceptance default |
| x10 20, 50, 100 V/Div | yes | acceptance default |
| the other 11 ranges | **no** (`NOT_MEASURED`) | - |

No damage or ADC fault was observed on these ranges. This shows only that
0/5 V worked on one unit under these settings; it is not a rated limit.

## Calculated measurement windows (not safety limits)

These windows are calculated from the firmware gain tables and the input
circuit (`input_window_v` reports the same calculation). A window is the
connector voltage range that the ADC can measure on that range and ground
position. It is **not** a confirmed safe input voltage: values above 5 V were
never applied, and the calculation does not cover component tolerances,
protection or long-term stress. Use a window only to decide that a signal is
too large for a range, never to decide that it is safe.

| Range | Calculated window (connector) | 0-5 V signal |
|---|---|---|
| x1 10, 20, 50 mV/Div, 0.1 V/Div | up to 0.6-0.75 V | Forbidden |
| x1 0.2 V/Div | up to 4.78 V | Forbidden |
| x1 0.5 V/Div | up to 5.26 V | Only with ground 30-56 px; acceptance used 40 |
| x1 1 V/Div | up to 6.06 V | Only with ground 30-88 px; acceptance used 80 |
| x1 2, 5, 10 V/Div | up to 49 V and above (calculated) | Confirmed with 0/5 V |
| x10 0.2, 0.5, 1 V/Div | up to 0.6-0.75 V | Forbidden |
| x10 2, 5, 10 V/Div | up to 2.8-3.6 V | Forbidden |
| x10 20, 50, 100 V/Div | up to 24 V and above (calculated) | Confirmed with 0/5 V; the device shows about 92 V instead of 5 V |

**x10 does not attenuate.** The x10 setting on the device does not weaken the
signal at the connector; with a x1 probe the x10 ranges from 0.2 to 10 V/Div
are even more sensitive than x1 1 V/Div. Do not rely on x10 to make a signal
safe.

## 11 unmeasured sensitive ranges

Never apply 5 V to these 11 ranges: x1 10, 20, 50 mV/Div, 0.1, 0.2 V/Div, and
x10 0.2, 0.5, 1, 2, 5, 10 V/Div. Their signal levels are `NOT_MEASURED` in
acceptance and are checked only for switching and key codes with the probe
disconnected.

## Unknown signal procedure

1. Start with x1, 10V/Div.
2. Read `input_window_v` from `scope_get_settings` (firmware 0.4.0+).
3. Move to a more sensitive range only when the measured peaks fit its
   `input_window_v`.
4. The MCP server does not know what is connected and does not block a
   dangerous range; the operator and agent must check the window.

## Faulty battery and probe rule

The battery of the tested unit is faulty. Power on, reboot and flash the
oscilloscope only with the probe disconnected from any signal. At power-on the
device can sit on its most sensitive range for a few seconds; if the device
reboots with a probe connected to a live signal, 5 V can reach a sensitive
range. Disconnect USB only after a completed operation, and use
`./oscilloagent restore` with a backup if a write was interrupted.

## Measured device limitations

From physical acceptance on 18 December 2026: x1 0.5 and 1 V/Div are accurate;
x1 2-10 V/Div and x10 20-100 V/Div read about 0.3-0.6 V high and about 5% high
in amplitude; x1 2-10 V/Div shows a 2-3 V edge overshoot. A trigger level of
6.5 V above a signal fired on the edge overshoot at x1 2 V/Div, so the
"trigger above signal" check is not proven on that range. Voltages are not
calibrated.
