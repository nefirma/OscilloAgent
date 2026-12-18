#!/usr/bin/env python3
# OscilloAgent: build the OscilloAgent firmware from the public upstream sources.
# Copyright (C) 2026 OscilloAgent. Distributed under the terms in COPYING.
"""Build OscilloAgent firmware from the dso-firmware sources.

usage:
  build_firmware.py SOURCE_DIR [--toolchain DIR] [--out DIR]
  build_firmware.py --download [--toolchain DIR] [--out DIR]
  build_firmware.py --check-dfu FILE     exit 0 only for the accepted LIB+APP DFU

SOURCE_DIR is a local copy of the dso-firmware sources at the pinned commit
(firmware/upstream.json), obtained by you, for example with git clone.
--download fetches the same commit from its public GitLab location instead.
Nothing is downloaded from the upstream project without --download.

Steps: unless --toolchain is given, download the pinned compiler once (GCC,
binutils, newlib packages from the Arch Linux Archive, checked by SHA256);
check every upstream file against its SHA256, apply the OscilloAgent changes,
check every changed file, build LIB and APP, write the DFU images and compare
them with the accepted 0.4.0 hashes. OscilloAgent-0.4.0.dfu holds LIB and APP
together (they work only together) and is the image ./oscilloagent flash writes.

Exit: 0 accepted build, 1 error, 2 no source given, 3 built but differs from
the accepted build.
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FW = REPO / "firmware"
# APP accepted in the 0.4.0 acceptance; LIB read back from the accepted device.
ACCEPTED = {
    "dso-app.bin": "2242cf472be1891f33d2fc5f957c01779d4ad60f7135d8cd69abff2ac5ccc81b",
    "dso-lib.bin": "fd38b60d56237e33889d43e3f09750a510236e33f7b744cf9a25004ac44bb949",
    "OscilloAgent-0.4.0-APP.dfu": "0c46ce491e3e2a7065bc7f5307ea6fddd81b6f88085c03ef8c565eac9604fc2f",
    "OscilloAgent-0.4.0.dfu": "518dbc22a9aeff509536b60fd119da3dee8f8ce1085aeb99bd6201d3a066a4fc",
}
FLASH_DFU = "OscilloAgent-0.4.0.dfu"   # LIB + APP, the image ./oscilloagent flash writes
ACCEPTED_TOOLCHAIN = "arm-none-eabi-gcc 16.2.0, binutils 2.47, newlib 4.6.0.20260123"
APP_BASE = 0x0800C000
LIB_BASE = 0x08004000
# The toolchain the accepted firmware was built with: Arch Linux packages from
# the Arch Linux Archive, verified by SHA256, unpacked into the user's data dir.
ARCHIVE = "https://archive.archlinux.org/packages/a"
TOOLCHAIN_PKGS = {
    "arm-none-eabi-gcc-16.2.0-1-x86_64.pkg.tar.zst":
        "b3fca2319f030bafe17873b4cbcaef3d643043a99f18317cc2793bcaf563b702",
    "arm-none-eabi-binutils-2.47-1-x86_64.pkg.tar.zst":
        "b494d4e01cc35c4bcef8522c28d32a9b086460f1037eaaa7a046f2c378d0d7d1",
    "arm-none-eabi-newlib-4.6.0.20260123-1-any.pkg.tar.zst":
        "52a414b03ef9a641b0d1e2009e093998954cbe95196cfac7649e47f97e23eda3",
}


class BuildError(Exception):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def log(msg):
    print(msg, flush=True)


def load_json(name):
    return json.loads((FW / name).read_text())


def fetch_upstream(upstream, work):
    url = upstream["archive"].format(commit=upstream["commit"])
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "oscilloagent"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / f"dso-firmware-{upstream['commit']}.tar.gz"
    if not archive.is_file():
        log(f"Downloading upstream sources: {url}")
        try:
            with urllib.request.urlopen(url, timeout=120) as resp:
                data = resp.read()
        except OSError as exc:
            raise BuildError(f"download failed: {exc}. Check the network or give a local source directory")
        archive.write_bytes(data)
    else:
        log(f"Using cached upstream archive {archive}")
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            name = Path(member.name)
            if name.is_absolute() or ".." in name.parts or not (member.isfile() or member.isdir()):
                raise BuildError(f"unsafe entry in upstream archive: {member.name}")
        tar.extractall(work / "extract", filter="data") if sys.version_info >= (3, 12) else tar.extractall(work / "extract")
    roots = list((work / "extract").iterdir())
    if len(roots) != 1:
        raise BuildError("unexpected upstream archive layout")
    return roots[0]


def copy_upstream(src_dir, upstream, tree):
    """Copy only the files listed in the manifest, each checked by SHA256."""
    for rel, digest in upstream["files_sha256"].items():
        src = src_dir / rel
        if not src.is_file():
            raise BuildError(f"upstream file missing: {rel}")
        data = src.read_bytes()
        if sha256(data) != digest:
            raise BuildError(f"upstream file differs from commit {upstream['commit'][:12]}: {rel}")
        dst = tree / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    log(f"Upstream: {len(upstream['files_sha256'])} files verified (commit {upstream['commit'][:12]})")


def apply_restricted_edits(tree):
    """Line edits for files whose text OscilloAgent does not redistribute."""
    edits = load_json("restricted-edits.json")
    for rel, spec in edits.items():
        path = tree / rel
        data = path.read_bytes()
        if sha256(data) != spec["sha256_before"]:
            raise BuildError(f"{rel}: not the expected upstream version")
        lines = data.decode("latin-1").splitlines(keepends=True)
        for hunk in sorted(spec["hunks"], key=lambda h: h["line"], reverse=True):
            i = hunk["line"] - 1
            lines[i:i + hunk["delete"]] = hunk["insert"]
        out = "".join(lines).encode("latin-1")
        if sha256(out) != spec["sha256_after"]:
            raise BuildError(f"{rel}: edit result differs from OscilloAgent 0.4.0")
        path.write_bytes(out)


def apply_patch(tree, patch_text):
    """Strict unified diff: every context and removed line must match exactly."""
    files = {}
    cur = None
    lines = patch_text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("+++ "):
            cur = line[4:].strip()
            cur = cur[2:] if cur.startswith("b/") else cur
            files[cur] = []
        elif line.startswith("@@ "):
            old = line.split()[1]
            start = int(old[1:].split(",")[0])
            body = []
            i += 1
            while i < len(lines) and not lines[i].startswith(("@@ ", "diff --git ")):
                if lines[i][:1] in (" ", "-", "+"):
                    body.append(lines[i])
                elif lines[i].startswith("\\"):
                    if body:
                        body[-1] = body[-1].rstrip("\r\n")
                i += 1
            files[cur].append((start, body))
            continue
        i += 1
    for rel, hunks in files.items():
        path = tree / rel
        src = path.read_bytes().decode("latin-1").splitlines(keepends=True)
        out, pos = [], 0
        for start, body in hunks:
            at = start - 1 if start > 0 else 0
            out.extend(src[pos:at])
            pos = at
            for b in body:
                tag, text = b[0], b[1:]
                if tag in (" ", "-"):
                    if pos >= len(src) or src[pos] != text:
                        raise BuildError(f"{rel}: patch does not apply at line {pos + 1}")
                    if tag == " ":
                        out.append(text)
                    pos += 1
                else:
                    out.append(text)
        out.extend(src[pos:])
        path.write_bytes("".join(out).encode("latin-1"))
    return len(files)


def prepare_tree(tree):
    n = apply_patch(tree, (FW / "patches" / "firmware-0.4.0.patch").read_bytes().decode("latin-1"))
    src = FW / "src"
    for f in src.rglob("*"):
        if f.is_file():
            dst = tree / f.relative_to(src)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dst)
    apply_restricted_edits(tree)
    (tree / "tools").mkdir(exist_ok=True)
    shutil.copyfile(REPO / "tools" / "check_image.py", tree / "tools" / "check_image.py")
    for rel, digest in load_json("result-sha256.json").items():
        if sha256((tree / rel).read_bytes()) != digest:
            raise BuildError(f"{rel}: result differs from OscilloAgent 0.4.0")
    log(f"OscilloAgent changes applied: {n} patched files, verified")


def data_dir():
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "oscilloagent"


def install_toolchain():
    """Download the pinned toolchain once; return its root (contains bin/)."""
    root = data_dir() / "toolchain-gcc-16.2.0"
    gcc = root / "usr" / "bin" / "arm-none-eabi-gcc"
    if gcc.is_file():
        return root / "usr"
    if not shutil.which("zstd") and not shutil.which("unzstd"):
        raise BuildError("the program zstd is needed to unpack the compiler (sudo apt install zstd)")
    pkgs = data_dir() / "downloads"
    pkgs.mkdir(parents=True, exist_ok=True)
    tmp_root = Path(tempfile.mkdtemp(prefix=".toolchain-", dir=data_dir()))
    try:
        for name, digest in TOOLCHAIN_PKGS.items():
            path = pkgs / name
            if not path.is_file() or sha256(path.read_bytes()) != digest:
                pkg = name.rsplit("-", 3)[0]
                url = f"{ARCHIVE}/{pkg}/{name}"
                log(f"Downloading compiler package {url}")
                try:
                    with urllib.request.urlopen(url, timeout=300) as resp:
                        path.write_bytes(resp.read())
                except OSError as exc:
                    raise BuildError(f"download failed: {exc}")
            if sha256(path.read_bytes()) != digest:
                path.unlink()
                raise BuildError(f"{name}: SHA256 mismatch, download rejected")
            res = subprocess.run(["tar", "--zstd", "-xf", str(path), "-C", str(tmp_root), "usr"],
                                 capture_output=True, text=True)
            if res.returncode != 0:
                raise BuildError(f"cannot unpack {name}: {res.stderr.strip()}")
        if not (tmp_root / "usr" / "bin" / "arm-none-eabi-gcc").is_file():
            raise BuildError("compiler packages did not contain arm-none-eabi-gcc")
        shutil.rmtree(root, ignore_errors=True)
        tmp_root.rename(root)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    log(f"Compiler installed in {root}")
    return root / "usr"


def find_toolchain(arg):
    env = dict(os.environ)
    if not arg:
        arg = install_toolchain()
    if arg:
        env["PATH"] = str(Path(arg) / "bin") + os.pathsep + env["PATH"]
    gcc = shutil.which("arm-none-eabi-gcc", path=env["PATH"])
    if not gcc:
        raise BuildError("arm-none-eabi-gcc not found. See docs/INSTALL.md, section Firmware build")
    res = subprocess.run([gcc, "--version"], capture_output=True, text=True, env=env)
    if res.returncode != 0:
        raise BuildError(f"the compiler does not run on this system: {res.stderr.strip()[:300]}")
    version = res.stdout.splitlines()[0]
    log(f"Compiler: {version}")
    return env


def build(tree, env):
    for part in ("LIB", "APP"):
        d = tree / f"DS0201_{part}" / "project" / "gcc"
        res = subprocess.run(["make"], cwd=d, env=env, capture_output=True, text=True)
        (tree / f"build-{part.lower()}.log").write_text(res.stdout + res.stderr)
        if res.returncode != 0:
            tail = "\n".join((res.stdout + res.stderr).splitlines()[-15:])
            raise BuildError(f"{part} build failed:\n{tail}")
    return (tree / "DS0201_LIB" / "project" / "gcc" / "dso-lib.bin",
            tree / "DS0201_APP" / "project" / "gcc" / "dso-app.bin")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", nargs="?", help="local dso-firmware sources at the pinned commit")
    ap.add_argument("--upstream", dest="source_opt", help=argparse.SUPPRESS)
    ap.add_argument("--download", action="store_true",
                    help="download the pinned upstream sources from GitLab")
    ap.add_argument("--toolchain", default=os.environ.get("OSCILLOAGENT_TOOLCHAIN") or os.environ.get("SCOPELAB_TOOLCHAIN"),
                    help="use this toolchain root (contains bin/arm-none-eabi-gcc) instead of "
                         "downloading the pinned compiler")
    ap.add_argument("--out", default=str(REPO / "build"), help="output directory (default: build/)")
    ap.add_argument("--check-dfu", metavar="FILE", help="only check FILE against the accepted DFU hash")
    args = ap.parse_args(argv)
    if args.check_dfu:
        try:
            got = sha256(Path(args.check_dfu).read_bytes())
        except OSError as exc:
            print(f"FAIL: {exc}")
            return 1
        if got == ACCEPTED[FLASH_DFU]:
            print(f"PASS: {args.check_dfu} is the accepted OscilloAgent 0.4.0 DFU")
            return 0
        print(f"DIFFERENT: {args.check_dfu} SHA256 {got} is not the accepted OscilloAgent 0.4.0 DFU")
        return 3
    source = args.source or args.source_opt
    if bool(source) == bool(args.download):
        commit = load_json("upstream.json")["commit"]
        print("Give either a local source directory or --download.\n"
              "Get the sources yourself, for example:\n"
              "  git clone https://gitlab.com/dsonano/dso-firmware.git\n"
              f"  git -C dso-firmware checkout {commit}\n"
              "  ./oscilloagent build dso-firmware\n"
              "or let OscilloAgent fetch the same commit: ./oscilloagent build --download")
        return 2
    out = Path(args.out)
    upstream = load_json("upstream.json")
    try:
        env = find_toolchain(args.toolchain)
        with tempfile.TemporaryDirectory(prefix="oscilloagent-build-") as tmp:
            tmp = Path(tmp)
            src_dir = Path(source) if source else fetch_upstream(upstream, tmp)
            tree = tmp / "tree"
            copy_upstream(src_dir, upstream, tree)
            prepare_tree(tree)
            lib_path, bin_path = build(tree, env)
            out.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(bin_path, out / "dso-app.bin")
            shutil.copyfile(lib_path, out / "dso-lib.bin")
            # Complete source of this build, for local use (build/ is never committed).
            shutil.rmtree(out / "src", ignore_errors=True)
            shutil.copytree(tree, out / "src")
            for log_name in ("build-lib.log", "build-app.log"):
                shutil.copyfile(tree / log_name, out / log_name)
        dfu = out / "OscilloAgent-0.4.0-APP.dfu"
        res = subprocess.run([sys.executable, str(REPO / "tools" / "make_dfu.py"), "build", str(dfu),
                              hex(APP_BASE), str(out / "dso-app.bin")], capture_output=True, text=True)
        if res.returncode != 0:
            raise BuildError(f"DFU build failed: {res.stdout}{res.stderr}")
        sys.path.insert(0, str(REPO / "tools"))
        from make_dfu import build as build_dfu
        lib = (out / "dso-lib.bin").read_bytes()
        if len(lib) > APP_BASE - LIB_BASE:
            raise BuildError("LIB image is larger than the LIB region")
        both = lib + b"\xff" * (APP_BASE - LIB_BASE - len(lib)) + (out / "dso-app.bin").read_bytes()
        (out / FLASH_DFU).write_bytes(build_dfu(LIB_BASE, both))
    except BuildError as exc:
        print(f"FAIL: {exc}")
        return 1
    same = True
    for name, want in ACCEPTED.items():
        got = sha256((out / name).read_bytes())
        ok = got == want
        same &= ok
        log(f"{name}: {got} {'= accepted 0.4.0' if ok else '!= accepted ' + want}")
    if same:
        log(f"PASS: identical to firmware 0.4.0 accepted on the device (tested as ScopeLab 0.4.0): {out / FLASH_DFU}")
        return 0
    log("DIFFERENT: the build is not byte-identical to the accepted firmware "
        f"(built and tested with {ACCEPTED_TOOLCHAIN}). Do not flash it unless you test it yourself.")
    return 3


if __name__ == "__main__":
    sys.exit(main())
