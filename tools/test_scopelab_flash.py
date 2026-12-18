import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import make_dfu  # noqa: E402

TOOL = TOOLS / "scopelab_flash.py"
FULL_BASE, FULL_SIZE = 0x08000000, 131072
APP_BASE, APP_END = 0x0800C000, 0x0801F000
LIB_BASE = 0x08004000

FAKE_DFU = r'''#!/usr/bin/env python3
import os, struct, sys, zlib
from pathlib import Path
FULL_BASE = 0x08000000

state = Path(os.environ["FAKE_DFU_DIR"])
flash_path = state / "flash.bin"

def load():
    return bytearray(flash_path.read_bytes())

def save(data):
    flash_path.write_bytes(bytes(data))

args = sys.argv[1:]
if "-l" in args:
    print("Found DFU: [0483:df11] ver=011a, devnum=4, cfg=1, intf=0, alt=0")
    sys.exit(0)
if "-U" in args:
    path = Path(args[args.index("-U") + 1])
    span = args[args.index("-s") + 1]
    start, size = (int(x, 0) for x in span.split(":"))
    data = load()
    out = data[start - FULL_BASE:start - FULL_BASE + size]
    if os.environ.get("FAKE_DFU_ALT_READ"):
        n = int((state / "reads.count").read_text()) if (state / "reads.count").exists() else 0
        (state / "reads.count").write_text(str(n + 1))
        if (n // 2) % 2 == 1:      # every second whole-flash read (two parts each)
            out[0] ^= 0x01
    with (state / "reads.log").open("a") as f:
        f.write(span + "\n")
    if os.environ.get("FAKE_DFU_READ_EXIT"):
        sys.exit(int(os.environ["FAKE_DFU_READ_EXIT"]))
    path.write_bytes(bytes(out))
    sys.exit(0)
if "-D" in args:
    dfu = Path(args[args.index("-D") + 1]).read_bytes()
    with (state / "writes.log").open("a") as f:
        f.write(str(args[args.index("-D") + 1]) + "\n")
    addr, n = struct.unpack_from("<II", dfu, 285)
    payload = bytearray(dfu[293:293 + n])
    data = load()
    off = addr - FULL_BASE
    data[off:off + n] = payload
    if os.environ.get("FAKE_DFU_CORRUPT_APP"):
        data[off] ^= 0x01
    if os.environ.get("FAKE_DFU_CORRUPT_OUTSIDE"):
        data[0x1F000] ^= 0x01      # settings region, never written
    save(data)
    print("Download done.")
    sys.exit(int(os.environ.get("FAKE_DFU_WRITE_EXIT", "0")))
print("unsupported fake dfu-util invocation", file=sys.stderr)
sys.exit(2)
'''


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    flash = bytes((i * 37 + 11) % 256 for i in range(FULL_SIZE))
    (state / "flash.bin").write_bytes(flash)
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake = fakebin / "dfu-util"
    fake.write_text(FAKE_DFU.lstrip())
    fake.chmod(0o755)
    e = {
        "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(home),
        "FAKE_DFU_DIR": str(state),
    }
    return {"tmp": tmp_path, "home": home, "state": state, "env": e, "flash": flash}


def run(env, args, input_text="", extra=None):
    e = dict(env["env"])
    if extra:
        e.update(extra)
    return subprocess.run(
        [sys.executable, str(TOOL), *map(str, args)],
        input=input_text, capture_output=True, text=True, timeout=60, env=e)


def make_image(tmp_path, addr, payload, name="app.dfu"):
    path = tmp_path / name
    path.write_bytes(make_dfu.build(addr, payload))
    return path


def backups(env):
    root = env["home"] / ".local/share/scopelab/backups"
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []


def writes(env):
    p = env["state"] / "writes.log"
    return p.read_text().splitlines() if p.exists() else []


def test_backup_reads_full_flash_twice_with_sha256(env):
    res = run(env, ["backup"])
    assert res.returncode == 0, res.stdout + res.stderr
    dirs = backups(env)
    assert len(dirs) == 1
    data = (dirs[0] / "flash.bin").read_bytes()
    assert data == env["flash"]
    digest = hashlib.sha256(data).hexdigest()
    assert (dirs[0] / "SHA256SUMS").read_text() == f"{digest}  flash.bin\n"
    assert writes(env) == []


def test_backup_reads_the_two_proven_parts(env):
    res = run(env, ["backup"])
    assert res.returncode == 0, res.stdout + res.stderr
    spans = (env["state"] / "reads.log").read_text().split()
    assert spans == ["0x08000000:12288", "0x08003000:118784"] * 2


def test_failed_read_is_not_a_backup(env):
    res = run(env, ["backup"], extra={"FAKE_DFU_READ_EXIT": "74"})
    assert res.returncode == 1, res.stdout
    assert "failed" in res.stdout
    assert backups(env) == []


def test_backup_rejects_different_reads(env):
    res = run(env, ["backup"], extra={"FAKE_DFU_ALT_READ": "1"})
    assert res.returncode == 1, res.stdout
    assert "differ" in res.stdout
    assert backups(env) == []


def test_flash_success(env):
    payload = bytes((i * 7 + 3) % 256 for i in range(4096))
    image = make_image(env["tmp"], APP_BASE, payload)
    res = run(env, ["flash", image], input_text="FLASH\n")
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(writes(env)) == 1
    after = (env["state"] / "flash.bin").read_bytes()
    off = APP_BASE - FULL_BASE
    assert after[off:off + len(payload)] == payload
    assert after[:off] == env["flash"][:off]
    assert after[off + len(payload):] == env["flash"][off + len(payload):]
    assert len(backups(env)) == 1


def test_flash_lib_and_app_together(env):
    lib = bytes((i * 5 + 1) % 256 for i in range(3000))
    app = bytes((i * 11 + 7) % 256 for i in range(5000))
    payload = lib + b"\xff" * (APP_BASE - LIB_BASE - len(lib)) + app
    image = make_image(env["tmp"], LIB_BASE, payload)
    res = run(env, ["flash", image], input_text="FLASH\n")
    assert res.returncode == 0, res.stdout + res.stderr
    after = (env["state"] / "flash.bin").read_bytes()
    off = LIB_BASE - FULL_BASE
    assert after[off:off + len(payload)] == payload
    assert after[:off] == env["flash"][:off]
    assert after[APP_END - FULL_BASE:] == env["flash"][APP_END - FULL_BASE:]


@pytest.mark.parametrize("addr,size", [
    (0x08003000, 1024),  # bootloader
    (LIB_BASE - 16, 32),  # crosses into the bootloader
    (0x0801F000, 1024),  # settings
    (APP_END - 16, 32),  # crosses APP end into settings
])
def test_flash_rejects_image_outside_lib_app_without_write(env, addr, size):
    image = make_image(env["tmp"], addr, bytes(size))
    res = run(env, ["flash", image], input_text="FLASH\n")
    assert res.returncode != 0
    assert "outside LIB+APP" in res.stdout, res.stdout
    assert writes(env) == []
    assert (env["state"] / "flash.bin").read_bytes() == env["flash"]


def test_flash_fails_when_outside_app_changed(env):
    image = make_image(env["tmp"], APP_BASE, b"\x5a" * 1024)
    res = run(env, ["flash", image], input_text="FLASH\n",
              extra={"FAKE_DFU_CORRUPT_OUTSIDE": "1"})
    assert res.returncode == 1, res.stdout
    assert "FAIL" in res.stdout and "restore" in res.stdout
    assert len(writes(env)) == 1


def test_flash_fails_when_app_readback_differs(env):
    image = make_image(env["tmp"], APP_BASE, b"\x5a" * 1024)
    res = run(env, ["flash", image], input_text="FLASH\n",
              extra={"FAKE_DFU_CORRUPT_APP": "1"})
    assert res.returncode == 1, res.stdout
    assert "FAIL" in res.stdout and "restore" in res.stdout
    assert len(writes(env)) == 1


def test_flash_without_confirmation_writes_nothing(env):
    image = make_image(env["tmp"], APP_BASE, b"\x5a" * 1024)
    res = run(env, ["flash", image], input_text="no\n")
    assert res.returncode == 1, res.stdout
    assert "confirmation not given" in res.stdout
    assert writes(env) == []
    assert (env["state"] / "flash.bin").read_bytes() == env["flash"]
    assert len(backups(env)) == 1


def test_restore_writes_lib_and_app_from_backup(env):
    res = run(env, ["backup"])
    assert res.returncode == 0, res.stdout
    backup_dir = backups(env)[0]
    modified = bytearray(env["flash"])
    modified[LIB_BASE - FULL_BASE:APP_END - FULL_BASE] = b"\x11" * (APP_END - LIB_BASE)
    (env["state"] / "flash.bin").write_bytes(bytes(modified))
    res = run(env, ["restore", backup_dir], input_text="RESTORE\n")
    assert res.returncode == 0, res.stdout + res.stderr
    after = (env["state"] / "flash.bin").read_bytes()
    assert after == env["flash"]
    assert len(writes(env)) == 1


def test_restore_without_confirmation_writes_nothing(env):
    res = run(env, ["backup"])
    assert res.returncode == 0, res.stdout
    backup_dir = backups(env)[0]
    res = run(env, ["restore", backup_dir], input_text="\n")
    assert res.returncode == 1
    assert writes(env) == []
