# Backing up, flashing and restoring the oscilloscope

## Test status

`./scopelab flash` and `./scopelab restore` have **not been tested on a
physical device**. Their checks are covered by automated tests with a
simulated `dfu-util` only. `./scopelab backup` (read only): BACKUP_STATUS.
Use them at your own risk and keep the backup they create.

## Safety rule

Connect or disconnect the probe, power on, reboot and flash the oscilloscope
only with the probe disconnected from any signal. On power-on the device can
sit on a very sensitive range for several seconds; the battery of the tested
unit is faulty, so an interrupted write can leave the APP region incomplete.
Keep the device connected until the tool reports PASS.

## DFU mode

1. Disconnect USB for 10 seconds.
2. Hold the Down button and power on the device.
3. Connect USB while still holding Down until the device enters DFU mode.

Check that `dfu-util -l` lists `0483:df11`. The ScopeLab flash tool uses
`dfu-util -d 0483:df11 -a 0` and never uses mass erase, unprotect or force
options.

## Flash map

| Region | Address range |
|---|---|
| Bootloader | `0x08000000-0x08004000` |
| LIB | `0x08004000-0x0800C000` |
| APP | `0x0800C000-0x0801F000` |
| Settings | `0x0801F000-0x08020000` |

`tools/scopelab_flash.py` writes only the APP region. Bootloader, LIB and
settings are never written. The exit code of `dfu-util` is not proof of
success: only a read-back comparison decides PASS or FAIL.

## Backup

With the device in DFU mode:

```sh
./scopelab backup
```

The tool reads the full 128 KiB flash twice, each time in two parts
(`0x08000000`, 12 KiB and `0x08003000`, 116 KiB). Every read must succeed
and have the expected length; if a read fails or the two reads differ, the
backup fails and is discarded. A matching backup is stored in
`~/.local/share/scopelab/backups/<UTC time>/` with `flash.bin` and
`SHA256SUMS`; the printed SHA256 identifies it.

## Flash an APP image

```sh
./scopelab flash
```

(`python3 tools/scopelab_flash.py flash IMAGE.dfu` flashes another APP image
with the same checks.)

The tool first checks that the DfuSe image has one target and one element and
that it writes only inside APP (`0x0800C000-0x0801F000`). An image touching
LIB, settings, bootloader or crossing APP end is rejected before any write.
It then makes and verifies a backup, asks you to type `FLASH`, writes the
image, reads the whole flash again and reports PASS only if the APP payload
matches the image byte for byte and everything outside APP matches the
pre-write read. On any mismatch it prints FAIL and the exact `restore`
command to run with the backup directory.

## Restore APP from a backup

```sh
./scopelab restore BACKUP_DIR
```

Restore verifies `flash.bin` and `SHA256SUMS`, reads the current flash, asks
you to type `RESTORE`, writes only the APP region from the backup, reads back
and requires the APP region to equal the backup and everything outside APP to
match the pre-write read. On failure it reports FAIL.

## Building the firmware

```sh
./scopelab build DIR          # DIR: your copy of the dso-firmware sources
./scopelab build --download   # or fetch the pinned commit from GitLab
```

The command takes the pinned public dso-firmware commit, checks every
file by SHA256, applies the ScopeLab changes, builds LIB and APP and writes
`build/ScopeLab-0.4.0-APP.dfu`. It prints `PASS` only when BIN and DFU are
byte-identical to the accepted 0.4.0 firmware:

- BIN `dso-app.bin`: `2242cf472be1891f33d2fc5f957c01779d4ad60f7135d8cd69abff2ac5ccc81b`
- DFU `ScopeLab-0.4.0-APP.dfu`: `0c46ce491e3e2a7065bc7f5307ea6fddd81b6f88085c03ef8c565eac9604fc2f`

`./scopelab flash` flashes only that DFU. Only the APP image is flashed; the
LIB built alongside it is needed for the build and is never written.

## Returning to the previous firmware

Keep the backup made before flashing ScopeLab (`./scopelab flash` makes one
and prints its directory). To return to the previous APP, for example BenF
v3, run `./scopelab restore BACKUP_DIR` with that backup. Bootloader, LIB and
settings are not written; wait for `PASS` before disconnecting.
