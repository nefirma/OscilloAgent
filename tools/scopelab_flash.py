#!/usr/bin/env python3
"""ScopeLab: back up, flash and restore the DSO201 LIB and APP regions over DFU.

usage:
  scopelab_flash.py backup
  scopelab_flash.py flash IMAGE.dfu
  scopelab_flash.py restore BACKUP_DIR

Only the LIB and APP regions 0x08004000..0x0801F000 are ever written (APP and
LIB of different versions do not work together). The bootloader and the
settings region are never written. No mass erase, unprotect or force
option is used. The exit code of dfu-util is not evidence: only a read-back
comparison decides the result.
"""
import argparse
import hashlib
import os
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
    return os.environ.get("SCOPELAB_DFU_UTIL", "dfu-util")


def dfu_run(args):
    cmd = [dfu_command(), "-d", "0483:df11", "-a", "0", *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=DFU_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FlashError(f"cannot run dfu-util: {exc}")


def check_device():
    res = dfu_run(["-l"])
    if "0483:df11" not in (res.stdout + res.stderr):
        raise FlashError(
            "device not found in DFU mode. Disconnect USB for 10 seconds while "
            "holding the Down button, power on the device and try again")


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
    return Path.home() / ".local" / "share" / "scopelab" / "backups"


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
    if sums.is_file():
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
    check_device()
    try:
        do_backup()
    except FlashError as exc:
        print(f"FAIL: {exc}")
        return 1
    return 0


def cmd_flash(args):
    try:
        addr, payload = parse_dfu_image(args.image)
        check_device()
        backup_dir, pre = do_backup()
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
        with tempfile.TemporaryDirectory(prefix="scopelab-readback-") as tmp:
            post = read_flash_retry(Path(tmp) / "post.bin")
    except FlashError as exc:
        print(f"FAIL: {exc}. Run: scopelab_flash.py restore {backup_dir}")
        return 1
    ok, message = compare_flash("flash", pre, post, addr, payload)
    print(message)
    if ok:
        return 0
    print(f"Run: scopelab_flash.py restore {backup_dir}")
    return 1


def cmd_restore(args):
    backup_dir = Path(args.backup_dir)
    try:
        backup = load_backup(backup_dir)
        check_device()
        with tempfile.TemporaryDirectory(prefix="scopelab-restore-") as tmp:
            tmp = Path(tmp)
            pre = read_flash_retry(tmp / "pre.bin")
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
        return 1
    ok, message = compare_flash("restore", pre, post, WRITE_BASE, app_slice)
    print(message)
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("backup", help="read the whole flash twice into a backup")
    p_flash = sub.add_parser("flash", help="flash a DFU image inside LIB+APP")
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
