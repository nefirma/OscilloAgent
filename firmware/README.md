# OscilloAgent firmware changes

OscilloAgent ships its firmware as changes to the public
[dso-firmware](https://gitlab.com/dsonano/dso-firmware) repository (BenF v3
firmware for the DSO Nano / DSO201 with the GNU toolchain port by Tormod
Volden). `./oscilloagent build DIR` takes the pinned upstream commit from your own
copy of the sources in `DIR`; only `./oscilloagent build --download` downloads it
from GitLab. In both cases it checks every upstream file, applies these
changes, builds, and compares the result with the accepted 0.4.0 firmware.

| File | Content |
|---|---|
| `upstream.json` | Upstream URL, pinned commit `27c16b6777d2`, SHA256 of every upstream file |
| `patches/firmware-0.4.0.patch` | Unified diff for the BenF/Tormod Volden files (LGPL-2.1-or-later) |
| `src/` | New OscilloAgent source files (complete) |
| `restricted-edits.json` | Line edits for seven files that carry no explicit license (STMicroelectronics and Raisonance). Only line numbers, line counts and OscilloAgent's own replacement lines are stored, never the original text, guarded by SHA256 of the file before and after |
| `result-sha256.json` | SHA256 of every changed file after the changes |

The changes were written by Denis Philippov in December 2026, when the project
was called ScopeLab, in these commits (date and subject of the original
history, unchanged):

- 2026-12-15 gcc: Build with modern arm-none-eabi GCC and newlib
- 2026-12-15 Enlarge the shared stack and make startup deterministic (P0.1)
- 2026-12-15 Separate ScopeLab ABI, read-only settings, clear system exceptions (P0.1.1)
- 2026-12-15 Read raw ADC captures over USB (P1, 0.2.0)
- 2026-12-15 Add an MCP server for the physical oscilloscope (P2)
- 2026-12-15 Add an OAuth gateway for remote access to the oscilloscope MCP (P2.1)
- 2026-12-16 Measure stored captures deterministically: levels, edges, period, UART
- 2026-12-16 MCP: accept a trigger that comes after the request, add scope_measure
- 2026-12-16 Host: support circular DMA and continuous ADC mode of firmware 0.3.0
- 2026-12-16 APP 0.3.0: circular DMA, in-spec ADC clock, exact stop, display position
- 2026-12-16 APP: read DMA position and sample count together in Index_Of
- 2026-12-16 Merge host support for firmware 0.3.0 (P2.2 and P3.1)
- 2026-12-16 Host: do not claim continuity, report the CPU clock check, share one USB lock
- 2026-12-16 APP 0.3.0 RC2: DMA errors, clock check, verified trigger search, own ADC2 readings
- 2026-12-16 Merge host support for 0.3.0 RC2
- 2026-12-17 ScopeLab 0.3.1 RC3: recover a stuck ADC1, record the first fault
- 2026-12-17 ScopeLab 0.3.1 RC3: never measure with an uncalibrated ADC1
- 2026-12-17 Gateway: optional separate scope and upstream for oscilloscope control (not deployed)
- 2026-12-17 Host CLI and MCP: settings control for firmware 0.4.0
- 2026-12-17 Host: read-back names equal the names that can be set, clearer refusals
- 2026-12-17 MCP: a finished SING is not a changed setting
- 2026-12-17 ScopeLab 0.4.0: remote control of the settings over USB
- 2026-12-17 Host: wait for a later capture without renewing the hold, exact frequency
- 2026-12-17 scope_measure: periodic signals with 4 to 8 samples per period
- 2026-12-17 Protocol: wait for a later capture with STATUS
- 2026-12-17 MCP: a capture is a measurement only when its settings and the ADC are verified
- 2026-12-17 MCP: tell agents to start an unknown signal on the least sensitive range
- 2026-12-18 MCP: report the analog limits measured in the 0.4.0 acceptance
