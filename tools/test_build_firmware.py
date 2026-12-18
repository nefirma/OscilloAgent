# OscilloAgent: tests for build_firmware.py (offline; the full build needs the upstream sources).
# Copyright (C) 2026 OscilloAgent. Distributed under the terms in COPYING.
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
sys.path.insert(0, str(TOOLS))
import build_firmware as bf  # noqa: E402


def sha(b):
    return hashlib.sha256(b).hexdigest()


def test_patch_applies_exactly(tmp_path):
    (tmp_path / "a.c").write_text("one\ntwo\nthree\n")
    patch = "--- a/a.c\n+++ b/a.c\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n"
    assert bf.apply_patch(tmp_path, patch) == 1
    assert (tmp_path / "a.c").read_text() == "one\nTWO\nthree\n"


def test_patch_with_wrong_context_is_rejected(tmp_path):
    (tmp_path / "a.c").write_text("one\ntwo changed\nthree\n")
    patch = "--- a/a.c\n+++ b/a.c\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n"
    with pytest.raises(bf.BuildError):
        bf.apply_patch(tmp_path, patch)


def test_tampered_upstream_file_is_rejected(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "f.c").write_text("changed\n")
    upstream = {"commit": "0" * 40, "files_sha256": {"f.c": sha(b"original\n")}}
    with pytest.raises(bf.BuildError, match="differs"):
        bf.copy_upstream(src, upstream, tmp_path / "tree")


def test_missing_upstream_file_is_rejected(tmp_path):
    upstream = {"commit": "0" * 40, "files_sha256": {"f.c": sha(b"x")}}
    with pytest.raises(bf.BuildError, match="missing"):
        bf.copy_upstream(tmp_path, upstream, tmp_path / "tree")


def test_restricted_edit_needs_the_exact_upstream_file(tmp_path, monkeypatch):
    fw = tmp_path / "firmware"
    fw.mkdir()
    before, after = b"a\nb\nc\n", b"a\nX\nc\n"
    spec = {"f.s": {"sha256_before": sha(before), "sha256_after": sha(after),
                    "hunks": [{"line": 2, "delete": 1, "insert": ["X\n"]}]}}
    (fw / "restricted-edits.json").write_text(json.dumps(spec))
    monkeypatch.setattr(bf, "FW", fw)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "f.s").write_bytes(before)
    bf.apply_restricted_edits(tree)
    assert (tree / "f.s").read_bytes() == after
    (tree / "f.s").write_bytes(b"a\nb\nd\n")
    with pytest.raises(bf.BuildError, match="not the expected upstream"):
        bf.apply_restricted_edits(tree)


def test_check_dfu_accepts_only_the_accepted_hash(tmp_path):
    f = tmp_path / "x.dfu"
    f.write_bytes(b"not firmware")
    res = subprocess.run([sys.executable, str(TOOLS / "build_firmware.py"), "--check-dfu", str(f)],
                         capture_output=True, text=True)
    assert res.returncode == 3 and "DIFFERENT" in res.stdout


def test_repository_ships_no_text_without_a_known_license():
    """ST and Raisonance files have no explicit license: their text must not be shipped."""
    marks = ("STMicroelectronics", "MCD Application Team", "RAISONANCE", "STMICROELECTRONICS")
    paths = [REPO / "firmware" / "patches" / "firmware-0.4.0.patch",
             REPO / "firmware" / "restricted-edits.json",
             *(p for p in (REPO / "firmware" / "src").rglob("*") if p.is_file())]
    for p in paths:
        text = p.read_text(encoding="latin-1")
        for m in marks:
            assert m not in text, (p, m)
    patched = {line[6:].strip() for line in
               (REPO / "firmware" / "patches" / "firmware-0.4.0.patch").read_text(encoding="latin-1").splitlines()
               if line.startswith("+++ b/")}
    restricted = set(json.loads((REPO / "firmware" / "restricted-edits.json").read_text()))
    assert not patched & restricted


def test_compiler_download_with_wrong_sha256_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"not the pinned package"

    monkeypatch.setattr(bf.urllib.request, "urlopen", lambda url, timeout: Resp())
    with pytest.raises(bf.BuildError, match="SHA256 mismatch"):
        bf.install_toolchain()
    assert not (tmp_path / "oscilloagent" / "toolchain-gcc-16.2.0").exists()
    assert list((tmp_path / "oscilloagent" / "downloads").iterdir()) == []
