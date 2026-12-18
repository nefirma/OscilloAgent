# OscilloAgent v0.4.1 — Experimental Preview

Open-source oscilloscope control for AI agents. Formerly **ScopeLab**
(renamed in v0.4.1; see `RELEASE_NOTES.md` and "Former names" below).

OscilloAgent turns the DSO201 (DSO Nano v1) pocket oscilloscope into an
instrument that AI agents and scripts can use over USB. Version 0.4.0 adds a
read-only USB capture protocol, recovery diagnostics and remote control of the
oscilloscope settings with verified read-back to the firmware, plus a host
CLI, a local MCP server for any MCP client and an optional OAuth gateway for
remote access. Everything runs locally: no server, cloud service or cloud LLM
is required.

## Status: Experimental Preview

This is **v0.4.1 — Experimental Preview**, the rename release of v0.4.0. It
changes names only; the firmware is unchanged.

- Physically tested firmware: **0.4.0** (accepted on one DSO201 on 18 December
  2026 under the former name ScopeLab). `./oscilloagent build` reproduces that
  image byte for byte; results in `RELEASE_NOTES.md`. Host tools 0.4.1 were
  tested with automated tests and with the device's read-only MCP access, not
  in a new hardware acceptance.
- `./oscilloagent backup` (read only) was tested on the device. The write
  procedure (`./oscilloagent flash`, `./oscilloagent restore`) has **not been tested
  on a physical device**; during development the device was flashed with the
  developer's own tools, which are not part of this repository.
- Supported platform: Linux on x86_64 with a recent glibc (tested on Arch
  Linux based CachyOS). Windows and macOS are not supported. Other Linux
  distributions are expected to work but are not tested.
- Supported hardware: DSO201 / DSO Nano v1 (STM32F103, 128 KiB flash) with
  the original bootloader. OscilloAgent replaces both LIB and APP (they work only
  together); the bootloader and settings are never written. Other models are
  not supported.

## Quick start (Linux)

```sh
./oscilloagent check     # what is installed and what is missing
./oscilloagent build DIR # build from your copy of the dso-firmware sources and verify
./oscilloagent flash     # back up the oscilloscope, then flash firmware 0.4.0
./oscilloagent info      # show the firmware running on the oscilloscope
./oscilloagent mcp       # MCP client configuration for this checkout
```

Read `docs/SAFETY.md` first. `docs/INSTALL.md` explains each step,
`docs/FLASHING.md` covers DFU mode, backup and restore, `docs/LOCAL_MCP.md`
connects agents.

Get the firmware sources yourself (`git clone
https://gitlab.com/dsonano/dso-firmware.git` and check out the commit named in
`firmware/upstream.json`) or let `./oscilloagent build --download` fetch that
commit from GitLab. Nothing is downloaded from the upstream project without
`--download`. The ARM compiler (GCC, binutils, newlib: free software) is
downloaded automatically unless you give your own.

## Why the firmware is built, not downloaded

The firmware is based on the BenF v3 firmware (LGPL-2.1-or-later) from the
public [dso-firmware](https://gitlab.com/dsonano/dso-firmware) repository. That
source tree also contains STMicroelectronics library files that carry no
explicit license. OscilloAgent does not redistribute those files, their text, or
firmware binaries that contain them. Instead `./oscilloagent build` takes the pinned
upstream commit from a local copy you obtained (or, with `--download`, from its
public location), checks every file by SHA256,
applies the OscilloAgent changes from `firmware/`, builds, and confirms the result
is byte-identical to the firmware accepted on the device. See
`firmware/README.md` and `THIRD_PARTY.md`.

## What is confirmed on the device

Physical acceptance of firmware 0.4.0 on one DSO201 on 18 December 2026
(`RELEASE_NOTES.md` records the results) gave 11 PASS and 3 FAIL out of
the acceptance steps. PASS: open input on 19 ranges, USB disconnect/connect
with device restart, generator signal/timing, reference captures with
`check_gaps`, duty cycle at four frequencies, 500 switches of 20/50 us/Div with
zero deviations, operating modes, HOLD and read-back, rejected settings, all 22
time bases, and settings restore. FAIL: volts (step 8), trigger (step 7) and
the 60-minute endurance run (step 11). All ADC/DMA fault counters, capture
stalls and recovery episodes stayed at 0 during the tested steps. The FAIL
steps remain FAIL; see `RELEASE_NOTES.md` for details.

## Limitations

- Voltages are uncalibrated estimates. On x1 0.5 and 1 V/Div they were accurate
  in acceptance; on x1 2-10 V/Div and x10 20-100 V/Div the reading is about
  0.3-0.6 V high and the amplitude about 5% high, and x1 2-10 V/Div shows a
  2-3 V edge overshoot. Trigger level near the signal peak can fire on that
  overshoot.
- 11 sensitive ranges were not measured with a 5 V signal (`NOT_MEASURED`) and
  must not be given 5 V. The x10 setting does not attenuate; check
  `input_window_v` before choosing a range. See `docs/SAFETY.md`.
- Sample continuity is not proven, even though no losses were found in the
  checks; the CPU clock check is not a proof of continuity.
- The MCP capture store holds up to 2000 captures, then refuses new ones with
  `STORE_FULL`; `tools/archive_captures.sh` moves old captures aside without
  deleting them.
- FIT, cursors, SD card, calibration and flash writing over USB are not
  available.
- Power on, reboot and flash only with the probe disconnected from any signal.
  The battery of the tested unit is faulty; an interrupted write can leave LIB and APP
  incomplete (use `restore` from a backup).

## Documents

- `docs/SAFETY.md` — analog input windows, x10, unmeasured ranges, probe rule.
- `docs/INSTALL.md` — requirements, compiler, udev rule, host CLI, MCP server.
- `docs/FLASHING.md` — DFU mode, backup, flash, restore, returning to the
  previous firmware.
- `docs/LOCAL_MCP.md` — local MCP over stdio for Claude Code, OpenCode and
  other clients, `--control`, local models, capture archive.
- `RELEASE_NOTES.md` — 0.4.0 features, physical acceptance, limitations.
- `docs/USB_CAPTURE_PROTOCOL.md` — USB capture and settings protocol.
- `firmware/README.md` — how the firmware changes are stored and applied.
- `THIRD_PARTY.md` — upstream components and their licenses.
- `host/README.md`, `host/mcp-server/README.md`, `host/mcp-gateway/README.md`.

## Former names (kept for compatibility)

The project was published as ScopeLab v0.4.0. These identifiers keep the old
name on purpose, because changing them would break the tested firmware, running
installations or issued access tokens:

| Identifier | Why it is kept |
|---|---|
| Firmware 0.4.0 sources and image: start screen text `ScopeLab 0.2.0` (LIB), macro `SCOPELAB_VERSION`, comments | Renaming changes the tested binary; renamed firmware needs its own release and device check |
| DfuSe target name `ScopeLab 0.3.1` inside the DFU file | Part of the accepted DFU image hash |
| USB lock file `.scopelab-mcp.lock` | CLI and MCP servers of 0.4.0 and 0.4.1 must exclude each other on the same device |
| OAuth scopes `scopelab_read`, `scopelab_control` | Issued tokens and the published permission names |
| Environment variables `SCOPELAB_*` | Still accepted when the matching `OSCILLOAGENT_*` variable is not set |

Data directories moved from `~/.local/share/scopelab` and `~/.cache/scopelab`
to `~/.local/share/oscilloagent` and `~/.cache/oscilloagent`. To keep earlier
captures and backups, move the old directory to the new name.

## License

OscilloAgent is distributed under the GNU Lesser General Public License version
2.1 or later (`COPYING`), the license of the BenF v3 firmware it modifies.
