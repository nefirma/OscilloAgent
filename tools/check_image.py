#!/usr/bin/env python3
# OscilloAgent: checks that a firmware image stays inside its flash range.
# Copyright (C) 2026 OscilloAgent. Distributed under the terms in COPYING.
"""Verify an ELF32 image plus its BIN and Intel HEX dumps stay inside [start, end)."""

import argparse
import itertools
import struct
import sys

PT_LOAD = 1
SHT_NOBITS = 8
SHF_ALLOC = 0x2


def read_file(path):
    with open(path, "rb") as f:
        return f.read()


def parse_elf32(data):
    """Return (program headers, section headers, section names)."""
    if len(data) < 52:
        raise ValueError("ELF header truncated")
    if data[0:4] != b"\x7fELF":
        raise ValueError("bad ELF magic")
    if data[4] != 1:
        raise ValueError("not ELF32")
    if data[5] != 1:
        raise ValueError("not little-endian")
    (_type, _machine, _version, _entry, e_phoff, e_shoff,
     _flags, _ehsize, e_phentsize, e_phnum,
     e_shentsize, _shnum, e_shstrndx) = struct.unpack_from("<HHIIIIIHHHHHH", data, 16)
    phdrs = []
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, p_offset, _p_vaddr, p_paddr, p_filesz, _p_memsz, _p_flags, _p_align = \
            struct.unpack_from("<IIIIIIII", data, off)
        phdrs.append((p_type, p_offset, p_paddr, p_filesz))
    shdrs = []
    for i in range(_shnum):
        off = e_shoff + i * e_shentsize
        sh_name, sh_type, sh_flags, _sh_addr, sh_offset, sh_size = \
            struct.unpack_from("<IIIIII", data, off)
        shdrs.append((sh_name, sh_type, sh_flags, sh_offset, sh_size))
    names = {}
    if 0 <= e_shstrndx < len(shdrs):
        strtab_off, strtab_size = shdrs[e_shstrndx][3], shdrs[e_shstrndx][4]
        strtab = data[strtab_off:strtab_off + strtab_size]
        for i, sh in enumerate(shdrs):
            n = sh[0]
            end = strtab.find(b"\x00", n)
            if end < 0:
                end = len(strtab)
            names[i] = strtab[n:end].decode("ascii", "replace")
    return phdrs, shdrs, names


def parse_intel_hex(data, start, end, errors):
    """Decode Intel HEX data bytes into {addr: byte}. Records with errors are skipped."""
    decoded = {}
    base = 0
    eof_seen = False
    for lineno, line in enumerate(data.decode("ascii", "replace").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if line[0] != ":":
            errors.append("HEX line %d does not start with ':'" % lineno)
            continue
        try:
            raw = bytes.fromhex(line[1:])
        except ValueError:
            errors.append("HEX line %d has non-hex characters" % lineno)
            continue
        if len(raw) < 5 or len(raw) != raw[0] + 5:
            errors.append("HEX line %d has wrong record length" % lineno)
            continue
        count, off16, rtype = raw[0], (raw[1] << 8) | raw[2], raw[3]
        payload = raw[4:4 + count]
        if sum(raw) & 0xFF:
            errors.append("HEX line %d has a bad checksum" % lineno)
            continue
        if rtype == 0x00:
            for j, b in enumerate(payload):
                addr = base + off16 + j
                if addr < start or addr >= end:
                    errors.append("HEX data address 0x%08x outside [0x%08x, 0x%08x)" % (addr, start, end))
                elif addr in decoded:
                    errors.append("HEX address 0x%08x appears twice" % addr)
                else:
                    decoded[addr] = b
        elif rtype == 0x01:
            eof_seen = True
        elif rtype == 0x02:
            if len(payload) != 2:
                errors.append("HEX line %d: type 02 record needs 2 data bytes" % lineno)
            else:
                base = ((payload[0] << 8) | payload[1]) << 4
        elif rtype == 0x04:
            if len(payload) != 2:
                errors.append("HEX line %d: type 04 record needs 2 data bytes" % lineno)
            else:
                base = ((payload[0] << 8) | payload[1]) << 16
        elif rtype in (0x03, 0x05):
            pass
        else:
            errors.append("HEX line %d has unknown record type 0x%02x" % (lineno, rtype))
    if not eof_seen:
        errors.append("HEX has no EOF record")
    return decoded


def main(argv):
    ap = argparse.ArgumentParser(description="Check a firmware image stays inside its flash range.")
    ap.add_argument("--elf", required=True)
    ap.add_argument("--bin", required=True)
    ap.add_argument("--hex", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    a = ap.parse_args(argv)
    start = int(a.start, 0)
    end = int(a.end, 0)
    errors = []
    bin_data = None

    # --- ELF ---
    phdrs = shdrs = None
    try:
        elf = read_file(a.elf)
        phdrs, shdrs, names = parse_elf32(elf)
    except Exception as e:
        errors.append("ELF %s: %s" % (a.elf, e))

    sec_items = []  # (name, lma, size, file bytes)
    lowest = highest = None
    if phdrs is not None:
        # 1. allocated non-NOBITS sections inside [start, end), via their PT_LOAD segment
        for i, (sh_name, sh_type, sh_flags, sh_offset, sh_size) in enumerate(shdrs):
            if not sh_flags & SHF_ALLOC or sh_size == 0 or sh_type == SHT_NOBITS:
                continue
            name = names.get(i, "section#%d" % i)
            seg = None
            for p_type, p_offset, p_paddr, p_filesz in phdrs:
                if p_type == PT_LOAD and p_offset <= sh_offset and sh_offset + sh_size <= p_offset + p_filesz:
                    seg = (p_offset, p_paddr, p_filesz)
                    break
            if seg is None:
                errors.append("section %s: no PT_LOAD segment covers its file range" % name)
                continue
            lma = seg[1] + (sh_offset - seg[0])
            if lma < start or lma + sh_size > end:
                errors.append("section %s: LMA [0x%08x, 0x%08x) outside [0x%08x, 0x%08x)"
                              % (name, lma, lma + sh_size, start, end))
                continue
            sec_items.append((name, lma, sh_size, elf[sh_offset:sh_offset + sh_size]))
        # 2. section LMA ranges must not overlap
        for (n1, l1, s1, _), (n2, l2, s2, _) in itertools.combinations(sorted(sec_items, key=lambda t: t[1]), 2):
            if l2 < l1 + s1:
                errors.append("sections %s and %s overlap at LMA 0x%08x" % (n1, n2, l2))
        # 3. every PT_LOAD with file content inside [start, end)
        for p_type, _p_offset, p_paddr, p_filesz in phdrs:
            if p_type == PT_LOAD and p_filesz > 0 and (p_paddr < start or p_paddr + p_filesz > end):
                errors.append("PT_LOAD [0x%08x, 0x%08x) outside [0x%08x, 0x%08x)"
                              % (p_paddr, p_paddr + p_filesz, start, end))
        # 4. expected image: [start, highest LMA end), gaps zero, sections copied in
        if not sec_items:
            errors.append("ELF %s has no loadable sections" % a.elf)
        else:
            lowest = min(l for _, l, _, _ in sec_items)
            highest = max(l + s for _, l, s, _ in sec_items)
            if lowest != start:
                errors.append("lowest LMA 0x%08x != start 0x%08x" % (lowest, start))
            image_len = highest - start
            try:
                bin_data = read_file(a.bin)
            except Exception as e:
                errors.append("BIN %s: %s" % (a.bin, e))
            if bin_data is not None:
                if len(bin_data) != image_len:
                    errors.append("BIN length %d != expected image length %d" % (len(bin_data), image_len))
                else:
                    for name, lma, size, fb in sec_items:
                        pos = lma - start
                        if bin_data[pos:pos + size] != fb:
                            errors.append("BIN differs from ELF section %s at 0x%08x" % (name, lma))

    # --- BIN + HEX ---
    if bin_data is None:
        try:
            bin_data = read_file(a.bin)
        except Exception as e:
            errors.append("BIN %s: %s" % (a.bin, e))
    try:
        hex_data = read_file(a.hex)
    except Exception as e:
        errors.append("HEX %s: %s" % (a.hex, e))
        hex_data = None
    if hex_data is not None:
        decoded = parse_intel_hex(hex_data, start, end, errors)
        if bin_data is not None:
            for addr in sorted(decoded):
                pos = addr - start
                if pos < 0 or pos >= len(bin_data) or bin_data[pos] != decoded[addr]:
                    errors.append("HEX byte at 0x%08x differs from BIN" % addr)
            missing = [start + i for i in range(len(bin_data)) if start + i not in decoded]
            if missing:
                errors.append("HEX is missing %d BIN byte(s), first at 0x%08x" % (len(missing), missing[0]))

    if errors:
        for msg in errors:
            print("ERROR: %s" % msg, file=sys.stderr)
        return 1
    print("OK: %s load [0x%08x, 0x%08x), %d bytes free" % (a.elf, lowest, highest, end - highest))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:
        print("ERROR: %s" % e, file=sys.stderr)
        sys.exit(1)