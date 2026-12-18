#!/usr/bin/env python3
"""OscilloAgent: builds and checks single-target DfuSe files (DfuSe 1.1a) for the DSO201.
Copyright (C) 2026 OscilloAgent.
usage: make_dfu.py build OUT.dfu ADDRESS BIN
       make_dfu.py check OUT.dfu ADDRESS BIN"""
import struct, sys, zlib

VID, PID, ALT = 0x0483, 0xDF11, 0
RANGES = ((0x08004000, 0x0800C000), (0x0800C000, 0x0801F000))   # LIB, APP: the image must stay inside one of them


def build(addr, data):
    name = b"ScopeLab 0.3.1"
    element = struct.pack("<II", addr, len(data)) + data
    target = b"Target" + struct.pack("<BI255sII", ALT, 1, name, len(element), 1) + element
    body = struct.pack("<5sBIB", b"DfuSe", 1, 11 + len(target), 1) + target
    body += struct.pack("<HHHH3sB", 0xFFFF, PID, VID, 0x011A, b"UFD", 16)
    return body + struct.pack("<I", ~zlib.crc32(body) & 0xFFFFFFFF)


def check(d, addr, data):
    """Independent field-by-field parse, does not use build()."""
    e = []
    need = lambda ok, text: ok or e.append(text)
    need(d[-8:-5] == b"UFD" and d[-5] == 16, "suffix signature")
    need(int.from_bytes(d[-4:], "little") ^ 0xFFFFFFFF == zlib.crc32(d[:-4]), "CRC")
    need(d[-16:-8] == bytes.fromhex("ffff11df83041a01"), "PID, VID or DFU version")
    need(d[:6] == b"DfuSe\x01" and int.from_bytes(d[6:10], "little") == len(d) - 16 and d[10] == 1, "prefix")
    need(d[11:17] == b"Target" and d[17] == 0, "target prefix or alt setting")
    size, count = struct.unpack_from("<II", d, 277)
    need(count == 1 and 285 + size == len(d) - 16, "element table")
    a, n = struct.unpack_from("<II", d, 285)
    need(a == addr and n == len(data) and d[293:293 + n] == data and 293 + n == len(d) - 16, "address or payload")
    need(any(lo <= a and a + n <= hi for lo, hi in RANGES) and any(a == lo for lo, _ in RANGES), "flash range")
    return e


def main(v):
    if len(v) != 5 or v[1] not in ("build", "check"):
        print(__doc__, file=sys.stderr); return 2
    addr, data = int(v[3], 0), open(v[4], "rb").read()
    if v[1] == "build":
        open(v[2], "wb").write(build(addr, data))
    d = open(v[2], "rb").read()
    errors = check(d, addr, data)
    print(f"{'FAILED' if errors else 'OK'} {v[2]}: {addr:#010x}..{addr + len(data):#010x}, {len(data)} bytes, "
          f"{VID:04x}:{PID:04x}, CRC {int.from_bytes(d[-4:], 'little'):08x}", *errors)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
