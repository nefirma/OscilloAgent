# Backing up, flashing and restoring the oscilloscope

## Test status

- `./oscilloagent backup` was tested on a physical DSO201 on 18 December 2026:
  two full reads matched, the bootloader matched an earlier independent
  backup, and LIB and APP matched the OscilloAgent 0.4.0 build byte for byte.
- `./oscilloagent flash` and `./oscilloagent restore` have **not been tested on a
  physical device**. Their checks are covered by automated tests with a
  simulated `dfu-util` only. During development the device was flashed with
  the developer's own tools, which are not part of this repository.

Use `flash` and `restore` at your own risk and keep the backup they create.

## Safety rule

Connect or disconnect the probe, power on, reboot and flash the oscilloscope
only with the probe disconnected from any signal. On power-on the device can
sit on a very sensitive range for several seconds. The battery of the tested
unit is faulty; an interrupted write can leave LIB and APP incomplete. The
bootloader is never written, so DFU mode stays available for `restore`. Keep
the device connected until the tool reports PASS.

## DFU mode

1. Disconnect USB for 10 seconds.
2. Hold the Down button and power on the device.
3. Connect USB while still holding Down until the device enters DFU mode.

Check that `dfu-util -l` lists `0483:df11`. The OscilloAgent flash tool uses
`dfu-util -d 0483:df11 -a 0` and never uses mass erase, unprotect or force
options.

## Checks before any write

`flash` and `restore` write only after all of these hold:

- exactly one DFU device `0483:df11` is connected; it is then addressed by its
  USB path for every transfer, so a second device cannot be written by
  mistake;
- the device reports the DSO201 flash layout
  `@Internal Flash  /0x08000000/12*001Ka,116*001Kg`;
- the bootloader (first 12 KiB) has the SHA256 of the bootloader of the
  tested DSO201. Any other bootloader is refused: OscilloAgent was not tested with
  it;
- a verified backup of the current flash was saved (two matching reads).

`backup` requires the same single device and flash layout.

## Flash map

| Region | Address range | Written by OscilloAgent |
|---|---|---|
| Bootloader | `0x08000000-0x08004000` | never |
| LIB | `0x08004000-0x0800C000` | `flash`, `restore` |
| APP | `0x0800C000-0x0801F000` | `flash`, `restore` |
| Settings | `0x0801F000-0x08020000` | never |

OscilloAgent replaces both LIB and APP: the OscilloAgent APP works only with the
OscilloAgent LIB, and the BenF APP only with the BenF LIB. They are always
written and restored together. The exit code of `dfu-util` is not proof of
success: only a read-back comparison decides PASS or FAIL.

## Backup

With the device in DFU mode:

```sh
./oscilloagent backup
```

The tool reads the full 128 KiB flash twice, each time in two parts
(`0x08000000`, 12 KiB and `0x08003000`, 116 KiB). Every read must succeed
and have the expected length; if a read fails or the two reads differ, the
backup fails and is discarded. A matching backup is stored in
`~/.local/share/oscilloagent/backups/<UTC time>/` with `flash.bin` and
`SHA256SUMS`; the printed SHA256 identifies it.

## Flash OscilloAgent

```sh
./oscilloagent flash
```

This flashes `build/OscilloAgent-0.4.0.dfu` (LIB and APP): run `./oscilloagent build`
first. The flash tool accepts only this image, identified by its SHA256
(`518dbc22...`, see below); any other file, including an APP-only image, is
refused before anything is read or written. The tool also checks that the
image writes only inside LIB+APP (`0x08004000-0x0801F000`), runs the checks
above, makes and verifies a backup, asks you to
type `FLASH`, writes the image, reads the whole flash again and reports PASS
only if the written range matches the image byte for byte and the bootloader
and settings match the pre-write read. On any mismatch it prints FAIL and the
exact `restore` command with the backup directory.

## Restore from a backup

```sh
./oscilloagent restore BACKUP_DIR
```

A backup is meant for the same device it was made on. Restore refuses to
write when:

- `SHA256SUMS` is missing or does not match `flash.bin`;
- the bootloader in the backup is not the tested DSO201 bootloader;
- the bootloader region `0x08000000-0x08004000` of the backup differs from the
  device.

The last check cannot prove that the backup comes from the same unit
(identical units may have identical bootloader regions); restore only
backups you made on this device.

Restore then saves a verified backup of the current flash, asks you to type
`RESTORE`, writes LIB and APP (`0x08004000-0x0801F000`) from the backup, reads
back and requires that range to equal the backup and the bootloader and
settings to match the pre-write read. On failure it reports FAIL and the
directory of the backup taken just before the restore.

## Returning to the previous firmware

Keep the backup made before flashing OscilloAgent (`./oscilloagent flash` makes one
and prints its directory). To return to the previous firmware, for example
BenF v3, run `./oscilloagent restore BACKUP_DIR` with that backup. It restores
LIB and APP together; the bootloader and settings are not written. Wait for
`PASS` before disconnecting.

## Building the firmware

```sh
./oscilloagent build DIR          # DIR: your copy of the dso-firmware sources
./oscilloagent build --download   # or fetch the pinned commit from GitLab
```

The command takes the pinned public dso-firmware commit, checks every file by
SHA256, applies the OscilloAgent changes, builds LIB and APP and writes
`build/OscilloAgent-0.4.0.dfu`. It prints `PASS` only when everything is
byte-identical to the accepted 0.4.0 firmware:

- `dso-app.bin`: `2242cf472be1891f33d2fc5f957c01779d4ad60f7135d8cd69abff2ac5ccc81b`
  (APP accepted in the 0.4.0 acceptance)
- `dso-lib.bin`: `fd38b60d56237e33889d43e3f09750a510236e33f7b744cf9a25004ac44bb949`
  (equal to the LIB read back from the accepted device)
- `OscilloAgent-0.4.0.dfu` (LIB+APP): `518dbc22a9aeff509536b60fd119da3dee8f8ce1085aeb99bd6201d3a066a4fc`
- `OscilloAgent-0.4.0-APP.dfu` (APP only, reference):
  `0c46ce491e3e2a7065bc7f5307ea6fddd81b6f88085c03ef8c565eac9604fc2f`
