#!/usr/bin/env python3
"""OscilloAgent: back up, flash and restore the DSO201 LIB and APP regions over DFU.

usage:
  oscilloagent_flash.py backup
  oscilloagent_flash.py flash IMAGE.dfu
  oscilloagent_flash.py restore BACKUP_DIR

Only the LIB and APP regions 0x08004000..0x0801F000 are ever written (APP and
LIB of different versions do not work together). The bootloader and the
settings region are never written. flash writes only the verified OscilloAgent
0.4.0 LIB+APP image. Before any write the tool requires exactly one DFU
device, the DSO201 flash layout and a known bootloader, and saves a verified
backup of the current flash. No mass erase, unprotect or force
option is used. The exit code of dfu-util is not evidence: only a read-back
comparison decides the result.
"""
import argparse
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_dfu import build as build_dfu  # noqa: E402
from build_firmware import ACCEPTED, FLASH_DFU  # noqa: E402

# The only images flash accepts: SHA256 of the verified LIB+APP DFU.
ALLOWED_IMAGES = {ACCEPTED[FLASH_DFU]: "OscilloAgent 0.4.0 LIB+APP"}
# DfuSe layout of the DSO201 bootloader (alt 0): 12 read-only and 116
# writable 1 KiB pages from 0x08000000.
FLASH_LAYOUT = "@Internal Flash  /0x08000000/12*001Ka,116*001Kg"
# SHA256 of the first 12 KiB (bootloader) of the DSO201 on which OscilloAgent
# 0.4.0 was accepted. Other bootloaders are refused: not tested.
KNOWN_BOOTLOADERS = {
    "bf16d9950e7cf24d0c5b5cbca3e2e0fa5aac7eb579acc266593e8fcc0a01a6eb": "DSO201 bootloader (tested unit)",
}
BOOT_CHECK_SIZE = 12288
BOOT_REGION = 0x4000      # bytes before LIB, never written
DEVICE_PATH = None                             # USB path of the one selected DFU device

FULL_BASE, FULL_SIZE = 0x08000000, 131072
# Read in the two parts proven on the device: bootloader, then the rest.
READ_PARTS = ((0x08000000, 12288), (0x08003000, 118784))
APP_BASE, APP_END = 0x0800C000, 0x0801F000
LIB_BASE = 0x08004000
WRITE_BASE, WRITE_END = LIB_BASE, APP_END      # the only range ever written
WRITE_OFFSET = WRITE_BASE - FULL_BASE
WRITE_SIZE = WRITE_END - WRITE_BASE
DFU_SUFFIX = bytes.fromhex("ffff11df83041a01")
DFU_TIMEOUT = 120


class FlashError(Exception):
    pass


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def dfu_command():
    return os.environ.get("OSCILLOAGENT_DFU_UTIL") or os.environ.get("SCOPELAB_DFU_UTIL") or "dfu-util"


def dfu_run(args):
    cmd = [dfu_command(), "-d", "0483:df11", "-a", "0", *args]
    if DEVICE_PATH and args != ["-l"]:
        cmd[1:1] = ["-p", DEVICE_PATH]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=DFU_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FlashError(f"cannot run dfu-util: {exc}")


def parse_dfu_list(text):
    """Return {path: {alt: name}} for 0483:df11 devices in dfu-util -l output."""
    devices = {}
    for line in text.splitlines():
        if not line.startswith("Found DFU: [0483:df11]"):
            continue
        fields = dict(re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', line))
        path = fields.get("path", "").strip('"')
        alt = fields.get("alt", "")
        devices.setdefault(path, {})[alt] = fields.get("name", "").strip('"')
    return devices


def check_device():
    """Exactly one DSO201 in DFU mode with the expected flash layout; select it by path."""
    global DEVICE_PATH
    DEVICE_PATH = None
    res = dfu_run(["-l"])
    devices = parse_dfu_list(res.stdout + res.stderr)
    if not devices:
        raise FlashError(
            "device not found in DFU mode. Disconnect USB for 10 seconds while "
            "holding the Down button, power on the device and try again")
    if len(devices) != 1 or "" in devices:
        raise FlashError(f"{len(devices)} DFU devices 0483:df11 found or no USB path; "
                         "connect only the oscilloscope")
    path, alts = next(iter(devices.items()))
    if alts.get("0") != FLASH_LAYOUT:
        raise FlashError(f"unexpected flash layout {alts.get('0')!r}; expected {FLASH_LAYOUT!r}. "
                         "Not a supported DSO201 bootloader")
    DEVICE_PATH = path


def check_bootloader(flash, what="device"):
    digest = sha256_hex(flash[:BOOT_CHECK_SIZE])
    if digest not in KNOWN_BOOTLOADERS:
        raise FlashError(f"{what} bootloader SHA256 {digest} is not a tested DSO201 bootloader; "
                         "nothing written")


def read_flash(path):
    """Whole flash; every part must be read successfully (a failed read proves nothing)."""
    path = Path(path)
    data = b""
    for i, (base, size) in enumerate(READ_PARTS):
        part = path.with_name(f"{path.name}.part{i}")
        if part.exists():
            part.unlink()
        res = dfu_run(["-s", f"0x{base:08x}:{size}", "-U", str(part)])
        if res.returncode != 0 or not part.is_file():
            raise FlashError(f"flash read of {base:#010x} failed (dfu-util exit {res.returncode})")
        chunk = part.read_bytes()
        part.unlink()
        if len(chunk) != size:
            raise FlashError(f"flash read of {base:#010x} returned {len(chunk)} bytes, expected {size}")
        data += chunk
    if len(data) != FULL_SIZE:
        raise FlashError(f"flash read returned {len(data)} bytes, expected {FULL_SIZE}")
    path.write_bytes(data)
    return data


def read_flash_retry(path):
    try:
        return read_flash(path)
    except FlashError:
        return read_flash(Path(str(path) + ".retry"))


def parse_dfu_image(path):
    """Parse a single-target, single-element DfuSe 1.1 image inside LIB+APP."""
    try:
        d = Path(path).read_bytes()
    except OSError as exc:
        raise FlashError(f"{path}: cannot read: {exc}")
    if len(d) < 16 + 11 + 271 + 8:
        raise FlashError(f"{path}: file is too short")
    if d[-8:-5] != b"UFD" or d[-5] != 16:
        raise FlashError(f"{path}: bad DFU suffix signature")
    if int.from_bytes(d[-4:], "little") ^ 0xFFFFFFFF != zlib.crc32(d[:-4]):
        raise FlashError(f"{path}: bad DfuSe CRC")
    if d[-16:-8] != DFU_SUFFIX:
        raise FlashError(f"{path}: VID/PID is not 0483:df11 or bad DFU version")
    if d[:6] != b"DfuSe\x01":
        raise FlashError(f"{path}: not DfuSe 1.1")
    if int.from_bytes(d[6:10], "little") != len(d) - 16 or d[10] != 1:
        raise FlashError(f"{path}: must have exactly one DfuSe target")
    if d[11:17] != b"Target" or d[17] != 0:
        raise FlashError(f"{path}: bad target or alt setting is not 0")
    try:
        size, count = struct.unpack_from("<II", d, 277)
        addr, n = struct.unpack_from("<II", d, 285)
    except struct.error:
        raise FlashError(f"{path}: truncated element table")
    if count != 1 or size < 8 or 285 + size != len(d) - 16 or 293 + n != len(d) - 16 or 8 + n != size:
        raise FlashError(f"{path}: must have exactly one valid element")
    if addr < WRITE_BASE or addr + n > WRITE_END:
        raise FlashError(
            f"{path}: writes {addr:#010x}..{addr + n:#010x}, outside LIB+APP "
            f"{WRITE_BASE:#010x}..{WRITE_END:#010x}; nothing written")
    return addr, d[293:293 + n]


def backup_root():
    return Path.home() / ".local" / "share" / "oscilloagent" / "backups"


def do_backup(announce=True):
    root = backup_root()
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=root))
    try:
        os.chmod(tmp, 0o700)
        first = read_flash(tmp / "first.bin")
        second = read_flash(tmp / "second.bin")
        if first != second:
            raise FlashError("two flash reads differ; backup rejected")
        (tmp / "flash.bin").write_bytes(first)
        digest = sha256_hex(first)
        (tmp / "SHA256SUMS").write_text(f"{digest}  flash.bin\n")
        (tmp / "first.bin").unlink()
        (tmp / "second.bin").unlink()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        final = root / stamp
        n = 1
        while final.exists():
            final = root / f"{stamp}-{n}"
            n += 1
        tmp.rename(final)
        if announce:
            print(f"BACKUP: {final}")
            print(f"SHA256: {digest}")
        return final, first
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def load_backup(backup_dir):
    backup_dir = Path(backup_dir)
    flash_path = backup_dir / "flash.bin"
    if not flash_path.is_file():
        raise FlashError(f"{backup_dir}: flash.bin not found")
    data = flash_path.read_bytes()
    if len(data) != FULL_SIZE:
        raise FlashError(f"{backup_dir}: flash.bin is {len(data)} bytes, expected {FULL_SIZE}")
    sums = backup_dir / "SHA256SUMS"
    if not sums.is_file():
        raise FlashError(f"{backup_dir}: SHA256SUMS missing; not a verified backup")
    expected = None
    for line in sums.read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "flash.bin":
            expected = parts[0].lower()
            break
    if expected is None or expected != sha256_hex(data):
        raise FlashError(f"{backup_dir}: SHA256SUMS does not match flash.bin")
    return data


def write_image(image_path):
    res = dfu_run(["-D", str(image_path)])
    if res.returncode != 0:
        print(f"dfu-util exited with {res.returncode}; read-back decides the result")


def compare_flash(names, pre, post, expected_addr, expected):
    """Check that nothing outside LIB+APP changed and the written payload is exact."""
    for name, pre_part, post_part, base in (
        ("bootloader", pre[:WRITE_OFFSET], post[:WRITE_OFFSET], FULL_BASE),
        ("settings", pre[WRITE_OFFSET + WRITE_SIZE:], post[WRITE_OFFSET + WRITE_SIZE:],
         WRITE_END),
    ):
        if pre_part != post_part:
            for i, (a, b) in enumerate(zip(pre_part, post_part)):
                if a != b:
                    return False, f"FAIL: {name} differs from pre-write read at {base + i:#010x}"
    off = expected_addr - FULL_BASE
    got = post[off:off + len(expected)]
    if got != expected:
        for i, (a, b) in enumerate(zip(got, expected)):
            if a != b:
                return False, f"FAIL: flash differs from image at {expected_addr + i:#010x}"
        return False, "FAIL: read-back length differs from image"
    return True, (f"PASS: flash equal to image at {expected_addr:#010x}.."
                  f"{expected_addr + len(expected):#010x}; bootloader and settings unchanged")


def cmd_backup(args):
    try:
        check_device()
        do_backup()
    except FlashError as exc:
        print(f"FAIL: {exc}")
        return 1
    return 0


def cmd_flash(args):
    try:
        image_sha = sha256_hex(Path(args.image).read_bytes())
    except OSError as exc:
        print(f"FAIL: {args.image}: {exc}")
        return 1
    if image_sha not in ALLOWED_IMAGES:
        print(f"FAIL: {args.image} (SHA256 {image_sha}) is not the verified OscilloAgent 0.4.0 "
              "LIB+APP image; run ./oscilloagent build. Nothing written")
        return 1
    try:
        addr, payload = parse_dfu_image(args.image)
        check_device()
        backup_dir, pre = do_backup()
        check_bootloader(pre)
    except FlashError as exc:
        print(f"FAIL: {exc}")
        return 1
    print(f"About to write {addr:#010x}..{addr + len(payload):#010x} "
          f"({len(payload)} bytes). Bootloader and settings are not written.")
    try:
        answer = input("Type FLASH to continue: ").strip()
    except EOFError:
        answer = ""
    if answer != "FLASH":
        print("FAIL: confirmation not given; nothing written")
        return 1
    print("Writing; do not disconnect USB or power off.")
    try:
        write_image(args.image)
        with tempfile.TemporaryDirectory(prefix="oscilloagent-readback-") as tmp:
            post = read_flash_retry(Path(tmp) / "post.bin")
    except FlashError as exc:
        print(f"FAIL: {exc}. Run: oscilloagent_flash.py restore {backup_dir}")
        return 1
    ok, message = compare_flash("flash", pre, post, addr, payload)
    print(message)
    if ok:
        return 0
    print(f"Run: oscilloagent_flash.py restore {backup_dir}")
    return 1


def cmd_restore(args):
    backup_dir = Path(args.backup_dir)
    try:
        backup = load_backup(backup_dir)
        check_bootloader(backup, "backup")
        check_device()
        current_dir, pre = do_backup()
        check_bootloader(pre)
        if backup[:BOOT_REGION] != pre[:BOOT_REGION]:
            raise FlashError(f"{backup_dir} was not made on this device: bootloader region "
                             "0x08000000..0x08004000 differs; nothing written")
        with tempfile.TemporaryDirectory(prefix="oscilloagent-restore-") as tmp:
            tmp = Path(tmp)
            app_slice = backup[WRITE_OFFSET:WRITE_OFFSET + WRITE_SIZE]
            dfu_path = tmp / "restore.dfu"
            dfu_path.write_bytes(build_dfu(WRITE_BASE, app_slice))
            parse_dfu_image(dfu_path)
            print(f"About to restore LIB and APP {WRITE_BASE:#010x}..{WRITE_END:#010x} from {backup_dir}.")
            try:
                answer = input("Type RESTORE to continue: ").strip()
            except EOFError:
                answer = ""
            if answer != "RESTORE":
                print("FAIL: confirmation not given; nothing written")
                return 1
            print("Writing; do not disconnect USB or power off.")
            write_image(dfu_path)
            post = read_flash_retry(tmp / "post.bin")
    except FlashError as exc:
        print(f"FAIL: {exc}")
        if "current_dir" in locals():
            print(f"The state before this restore is saved in {current_dir}")
        return 1
    ok, message = compare_flash("restore", pre, post, WRITE_BASE, app_slice)
    print(message)
    if ok:
        return 0
    print(f"The state before this restore is saved in {current_dir}")
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("backup", help="read the whole flash twice into a backup")
    p_flash = sub.add_parser("flash", help="flash the verified OscilloAgent 0.4.0 LIB+APP image")
    p_flash.add_argument("image")
    p_restore = sub.add_parser("restore", help="restore LIB and APP from a backup")
    p_restore.add_argument("backup_dir")
    args = ap.parse_args(argv)
    if args.command == "backup":
        return cmd_backup(args)
    if args.command == "flash":
        return cmd_flash(args)
    return cmd_restore(args)


if __name__ == "__main__":
    sys.exit(main())
