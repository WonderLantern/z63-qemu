#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cfread.py - READ-ONLY parser for a raw CFexpress block-device image (cf.raw).

Why this exists
---------------
A QEMU run writes a whole-disk image (cf.raw).  To check what the emulated
camera put on that "card" we need the directory tree and the file bytes without
mounting anything and without root.  This program reads the image as a plain
file and implements the on-disk structures directly.

Subcommands
-----------
  info   <image>                    MBR + GPT + per-partition FS type + boot-sector hexdump
  ls     <image> [--path P]         recursive listing (size, first cluster, timestamps)
  get    <image> --dest D [--path P] [--glob G]     extract matching files + sha256
  verify <image> [--json OUT]       decode every *.JPG/*.JPE with PIL, report EXIF

Machine-readable output
-----------------------
Every subcommand prints lines of the form:   RESULT<TAB>key<TAB>value
(no tabs/newlines inside key or value).  A final `RESULT status ...` line is
always printed, also on failure.  Exit codes:

  0  ran fine  (also: UNFORMATTED image, no match, zero JPEGs found)
  2  command-line usage error
  3  the image could not be opened/stat'ed
  4  `verify`: at least one found JPEG failed to decode
  5  internal error (bug / unexpected exception)

Parsed depth
------------
* MBR at LBA0: 0x55AA at 510, four 16-byte entries at 0x1BE (type/start LBA count)
* GPT when an MBR entry has type 0xEE: `EFI PART` at LBA1, header + entry-array
  CRC32 verified, entries (type GUID, unique GUID, first/last LBA, name UTF-16LE)
* FAT12 / FAT16 / FAT32: BPB (0x0B bytes/sector, 0x0D sectors/cluster,
  0x0E reserved, 0x10 number of FATs, 0x11 root entries, 0x16 FAT size 16,
  0x24 FAT size 32, 0x2C root cluster) plus the `FAT32   ` label at 0x52;
  FAT chain walking with loop/bad/free detection, LFN entries (attr 0x0F) with
  checksum validation, 8.3 short names incl. NT lowercase flags, deleted (0xE5)
  entries reported as deleted instead of skipped
* exFAT: `EXFAT   ` at offset 3, boot fields (partition offset 0x40, volume
  length 0x48, FAT offset 0x50, cluster heap offset 0x58, cluster count 0x5C,
  root dir cluster 0x60, bytes/sector shift 0x6C, sectors/cluster shift 0x6D),
  boot-region checksum, directory entry stream 0x85 file entry + 0xC0 stream
  extension + 0xC1 file-name entries, entry-set checksum, name-hash check via
  the 0x82 up-case table, 0x81 allocation bitmap for a free-cluster/size sanity
  check, NoFatChain (contiguous) and FAT-chained files
* both filesystems: a file's size field is never trusted blindly - the byte
  range is clamped to the image length and to what the chain can actually
  deliver, and every clamp is reported

READ-ONLY guarantee
-------------------
See IMAGE_OPEN_MODE and ImageReader.__init__.  The image path is opened exactly
once, with mode "rb" (O_RDONLY); no other open() of the image exists in this
file.  The only writing code paths are `get --dest` and `verify --json`, which
write to caller-supplied *output* paths, never to the image.

Data from the image (names, timestamps, sizes, GUIDs) is treated as untrusted:
it is sanitised before being used as a path component and never executed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from numbers import Rational
import os
import struct
import sys
import zlib
from datetime import datetime

VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# READ-ONLY GUARANTEE: the one and only mode ever used to open the image.
# 'rb' == O_RDONLY.  No 'r+', 'w', 'a', 'x' anywhere; see the module docstring.
# ---------------------------------------------------------------------------
IMAGE_OPEN_MODE = "rb"
assert IMAGE_OPEN_MODE == "rb" and "+" not in IMAGE_OPEN_MODE

# Safety limits so a corrupt/hostile image cannot make us spin or allocate GBs.
MAX_DIR_DEPTH = 64
MAX_ENTRIES = 200000
MAX_WARNINGS = 200
MAX_DIR_BYTES = 32 * 1024 * 1024      # a single directory stream
MAX_FILE_BYTES = 1024 * 1024 * 1024   # in-memory extraction cap per file
FAT_WINDOW = 65536                    # FAT read cache window

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_IMAGE = 3
EXIT_VERIFY = 4
EXIT_INTERNAL = 5

IMAGE_EXTS_JPG = (".jpg", ".jpeg", ".jpe")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def u8(b, o):
    return b[o] if 0 <= o < len(b) else None


def u16(b, o):
    if o < 0 or o + 2 > len(b):
        return None
    return struct.unpack_from("<H", b, o)[0]


def u32(b, o):
    if o < 0 or o + 4 > len(b):
        return None
    return struct.unpack_from("<I", b, o)[0]


def u64(b, o):
    if o < 0 or o + 8 > len(b):
        return None
    return struct.unpack_from("<Q", b, o)[0]


def i8(b, o):
    if o < 0 or o + 1 > len(b):
        return None
    return struct.unpack_from("<b", b, o)[0]


def fmt_val(v):
    """Render a value for a RESULT line: no tabs, no newlines, stable text."""
    if v is None:
        return "n/a"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, float):
        return ("%.6g" % v)
    s = str(v)
    return s.replace("\t", " ").replace("\r", " ").replace("\n", " ")


def hexdump(data, base=0, width=16, collapse_zeros=True):
    """Hex + ASCII dump.  Long runs of zero lines are collapsed when asked."""
    lines = []
    i = 0
    n = len(data)
    zero_run = 0
    while i < n:
        chunk = data[i:i + width]
        if collapse_zeros and chunk == b"\x00" * len(chunk):
            zero_run += len(chunk)
            i += len(chunk)
            continue
        if zero_run:
            lines.append("... %d zero byte(s) ..." % zero_run)
            zero_run = 0
        hexpart = " ".join("%02x" % x for x in chunk)
        asc = "".join(chr(x) if 32 <= x < 127 else "." for x in chunk)
        lines.append("%08x  %-*s  |%s|" % (base + i, width * 3 - 1, hexpart, asc))
        i += len(chunk)
    if zero_run:
        lines.append("... %d zero byte(s) ..." % zero_run)
    return "\n".join(lines)


def guid_str(b):
    """GPT GUID: first three fields are little-endian, last two big-endian."""
    if b is None or len(b) < 16:
        return None
    d1 = int.from_bytes(b[0:4], "little")
    d2 = int.from_bytes(b[4:6], "little")
    d3 = int.from_bytes(b[6:8], "little")
    return "%08x-%04x-%04x-%s-%s" % (d1, d2, d3, b[8:10].hex(), b[10:16].hex())


def clamp_str(s, n=120):
    if s is None:
        return ""
    s = fmt_val(s)
    return s if len(s) <= n else s[:n] + "..."


class Ctx:
    """Collects RESULT rows + warnings; prints human text as it goes."""

    def __init__(self, quiet=False):
        self.rows = []
        self.warnings = []
        self.n_warn = 0
        self.errors = 0
        self.quiet = quiet

    def add(self, key, val):
        self.rows.append((fmt_val(key), fmt_val(val)))

    def row(self, key, val):
        self.add(key, val)

    def warn(self, msg):
        self.n_warn += 1
        if len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(fmt_val(msg))
        if not self.quiet:
            print("WARN  " + fmt_val(msg))

    def error(self, msg):
        self.errors += 1
        self.warn("ERROR: " + msg)

    def say(self, msg=""):
        if not self.quiet:
            print(msg)

    def emit(self, status=None, stream=None):
        stream = stream or sys.stdout
        if status is not None:
            self.add("status", status)
        self.add("warnings", self.n_warn)
        self.add("errors", self.errors)
        for i, w in enumerate(self.warnings, 1):
            self.add("warn.%d" % i, w)
        for k, v in self.rows:
            stream.write("RESULT\t%s\t%s\n" % (k, v))
        stream.flush()


class FsError(Exception):
    pass


# ---------------------------------------------------------------------------
# image access (read-only, always clamped)
# ---------------------------------------------------------------------------
class ImageReader:
    """Read-only, bounds-clamped random access to the raw image.

    READ-ONLY: mode "rb" is hard-coded; the assert below makes an accidental
    change of IMAGE_OPEN_MODE fail loudly at startup instead of silently
    opening the evidence read-write.
    """

    def __init__(self, path):
        self.path = path
        st = os.stat(path)
        self.size = st.st_size
        # st_blocks is in 512-byte units and counts allocated blocks only, so
        # a sparse 8 GiB truncate()'d file reports a tiny value here.
        self.allocated = None
        if hasattr(st, "st_blocks"):
            self.allocated = st.st_blocks * 512
        # ---- the only open() of the image in this program ----
        self._fh = open(path, IMAGE_OPEN_MODE)
        assert self._fh.mode == "rb", "image opened with %r, expected 'rb'" % (self._fh.mode,)
        self._fd = self._fh.fileno()
        self._pread = getattr(os, "pread", None)
        # clamp bookkeeping
        self.neg_reads = 0
        self.eof_reads = 0
        self.clamp_reads = 0
        self.clamp_bytes = 0
        self.first_clamp = None

    def _note_clamp(self, what):
        if self.first_clamp is None:
            self.first_clamp = what

    def read(self, off, n, why=""):
        """Read at most n bytes at absolute offset off.  Never fails on ranges."""
        if n is None or n <= 0:
            return b""
        if off is None:
            self.eof_reads += 1
            self._note_clamp("offset None why=%s" % why)
            return b""
        if off < 0:
            # clamp a negative offset into range instead of seeking before 0
            self.neg_reads += 1
            self._note_clamp("negative offset %d -> 0 (want %d, why=%s)" % (off, n, why))
            n += off
            off = 0
            if n <= 0:
                return b""
        if off >= self.size:
            self.eof_reads += 1
            self._note_clamp("offset %d >= size %d (want %d, why=%s)" % (off, self.size, n, why))
            return b""
        avail = self.size - off
        if n > avail:
            self.clamp_reads += 1
            self.clamp_bytes += n - avail
            self._note_clamp("clamped %d -> %d bytes at offset %d (why=%s)"
                             % (n, avail, off, why))
            n = avail
        if self._pread is not None:
            data = self._pread(self._fd, n, off)
        else:  # pragma: no cover - Linux always has pread
            self._fh.seek(off)
            data = self._fh.read(n)
        return data or b""

    def close(self):
        try:
            self._fh.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def clamp_rows(self, ctx):
        ctx.add("image.path", self.path)
        ctx.add("image.size", self.size)
        if self.allocated is not None:
            ctx.add("image.allocated_bytes", self.allocated)
            ctx.add("image.sparse", self.allocated < self.size // 2)
        ctx.add("image.read_mode", IMAGE_OPEN_MODE)
        ctx.add("image.neg_reads", self.neg_reads)
        ctx.add("image.eof_clamped_reads", self.eof_reads)
        ctx.add("image.size_clamped_reads", self.clamp_reads)
        ctx.add("image.size_clamped_bytes", self.clamp_bytes)
        if self.first_clamp:
            ctx.add("image.first_clamp", self.first_clamp)


# ---------------------------------------------------------------------------
# MBR / GPT
# ---------------------------------------------------------------------------
MBR_TYPE_NAMES = {
    0x00: "Empty",
    0x01: "FAT12 (CHS)",
    0x04: "FAT16 <32M (CHS)",
    0x05: "Extended (CHS)",
    0x06: "FAT16 (CHS)",
    0x07: "exFAT/NTFS/HPFS",
    0x0B: "FAT32 (CHS)",
    0x0C: "FAT32 (LBA)",
    0x0E: "FAT16 (LBA)",
    0x0F: "Extended (LBA)",
    0x11: "Hidden FAT12",
    0x12: "Compaq diagnostics",
    0x14: "Hidden FAT16 <32M",
    0x16: "Hidden FAT16",
    0x1B: "Hidden FAT32",
    0x1C: "Hidden FAT32 (LBA)",
    0x1E: "Hidden FAT16 (LBA)",
    0x27: "Windows RE (NTFS)",
    0x82: "Linux swap",
    0x83: "Linux",
    0x8E: "Linux LVM",
    0xA5: "FreeBSD",
    0xAF: "HFS/HFS+",
    0xEE: "GPT protective",
    0xEF: "EFI system",
}

GPT_TYPE_NAMES = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "EFI System",
    "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "Microsoft basic data",
    "0fc63daf-8483-4772-8e79-3d69d8477de4": "Linux filesystem",
    "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f": "Linux swap",
    "48465300-0000-11aa-aa11-00306543ecac": "Apple HFS+",
    "7c3457ef-0000-11aa-aa11-00306543ecac": "Apple APFS",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "Windows recovery",
}


def parse_mbr(img, ctx):
    sec = img.read(0, 512, "mbr")
    out = {"present": False, "sig": False, "parts": [], "sector": sec}
    if len(sec) < 512:
        out["reason"] = "image shorter than one 512-byte sector (%d bytes)" % img.size
        return out
    out["sig"] = (sec[510] == 0x55 and sec[511] == 0xAA)
    out["all_zero"] = (sec == b"\x00" * 512)
    out["disk_signature"] = u32(sec, 0x1B8)
    parts = []
    for i in range(4):
        off = 0x1BE + 16 * i
        e = sec[off:off + 16]
        status = e[0]
        ptype = e[4]
        lba = u32(e, 8)
        cnt = u32(e, 12)
        parts.append({
            "index": i + 1,
            "status": status,
            "type": ptype,
            "type_name": MBR_TYPE_NAMES.get(ptype, "0x%02X" % ptype),
            "lba": lba,
            "sectors": cnt,
            "offset": (lba or 0) * 512,
            "size": (cnt or 0) * 512,
        })
    out["parts"] = parts
    out["present"] = bool(out["sig"]) and any(p["type"] != 0 for p in parts)
    if not out["sig"]:
        out["reason"] = "no 0x55AA signature at offset 510"
    elif not out["present"]:
        out["reason"] = "signature present but all four entries are empty"
    return out


def parse_gpt(img, ctx):
    hdr = img.read(512, 512, "gpt header")
    out = {"present": False, "parts": []}
    if len(hdr) < 92:
        out["reason"] = "LBA1 unreadable/short"
        return out
    if hdr[0:8] != b"EFI PART":
        out["reason"] = "no 'EFI PART' signature at LBA1"
        return out
    out["present"] = True
    out["revision"] = u32(hdr, 8)
    out["header_size"] = u32(hdr, 12)
    out["header_crc32"] = u32(hdr, 16)
    out["current_lba"] = u64(hdr, 0x18)
    out["backup_lba"] = u64(hdr, 0x20)
    out["first_usable_lba"] = u64(hdr, 0x28)
    out["last_usable_lba"] = u64(hdr, 0x30)
    out["disk_guid"] = guid_str(hdr[0x38:0x48])
    ent_lba = u64(hdr, 0x48)
    n_ent = u32(hdr, 0x50)          # number of partition entries
    ent_size = u32(hdr, 0x54)       # size of one entry
    ent_crc = u32(hdr, 0x58)        # CRC32 of the entry array
    out["entries_lba"] = ent_lba
    out["entry_count"] = n_ent
    out["entry_size"] = ent_size
    out["entries_crc32"] = ent_crc

    hsize = out["header_size"]
    if hsize and 92 <= hsize <= 512:
        raw = bytearray(hdr[:hsize])
        raw[16:20] = b"\x00\x00\x00\x00"          # zero the CRC field itself
        calc = zlib.crc32(bytes(raw)) & 0xFFFFFFFF
        out["header_crc_ok"] = (calc == out["header_crc32"])
        out["header_crc_calc"] = calc

    if not ent_lba or not n_ent or not ent_size or ent_size < 128 or ent_size > 4096:
        out["reason"] = "implausible entry array geometry"
        return out
    total = n_ent * ent_size
    if total > 16 * 1024 * 1024:
        out["reason"] = "entry array too large (%d bytes)" % total
        return out
    arr = img.read(ent_lba * 512, total, "gpt entries")
    if len(arr) < total:
        out["reason"] = "entry array truncated by EOF (%d of %d bytes)" % (len(arr), total)
    if len(arr) >= total:
        out["entries_crc_ok"] = ((zlib.crc32(arr) & 0xFFFFFFFF) == ent_crc)
    used = 0
    for i in range(n_ent):
        e = arr[i * ent_size:(i + 1) * ent_size]
        if len(e) < 128:
            break
        if e[0:16] == b"\x00" * 16:
            continue
        tg = guid_str(e[0:16])
        used += 1
        ug = guid_str(e[16:32])
        first = u64(e, 32)
        last = u64(e, 40)
        attrs = u64(e, 48)
        name_raw = e[56:128]
        try:
            name = name_raw.decode("utf-16-le", "replace").split("\x00")[0]
        except Exception:
            name = ""
        out["parts"].append({
            "gpt_index": i + 1,
            "used_index": used,
            "type_guid": tg,
            "type_name": GPT_TYPE_NAMES.get(tg, ""),
            "unique_guid": ug,
            "first_lba": first,
            "last_lba": last,
            "attributes": attrs,
            "name": name,
            "offset": (first or 0) * 512,
            "size": ((last - first + 1) * 512) if (first is not None and last is not None and last >= first) else 0,
            "empty": False,
        })
    out["used_count"] = used
    return out


class Layout:
    """Partition table view: MBR always, GPT when an 0xEE entry is present."""

    def __init__(self, img, ctx):
        self.img = img
        self.ctx = ctx
        self.mbr = parse_mbr(img, ctx)
        self.gpt = {"present": False, "parts": []}
        if any((p["type"] == 0xEE and p["sectors"]) for p in self.mbr["parts"]):
            self.gpt = parse_gpt(img, ctx)

    def candidates(self):
        cands = []
        gpt_parts = [p for p in self.gpt.get("parts", []) if not p.get("empty")]
        if self.gpt.get("present") and gpt_parts:
            for i, g in enumerate(gpt_parts, 1):
                cands.append({
                    "index": i, "source": "gpt", "offset": g["offset"], "size": g["size"],
                    "label": g.get("name") or "", "guid": g.get("type_guid"),
                    "gpt_index": g["gpt_index"], "first_lba": g["first_lba"],
                    "last_lba": g["last_lba"],
                })
        else:
            n = 0
            for p in self.mbr["parts"]:
                if p["sectors"] and p["type"] not in (0x00, 0xEE):
                    n += 1
                    cands.append({
                        "index": n, "source": "mbr", "offset": p["offset"], "size": p["size"],
                        "label": p["type_name"], "mbr_type": p["type"],
                        "mbr_index": p["index"], "first_lba": p["lba"],
                        "last_lba": (p["lba"] or 0) + (p["sectors"] or 0) - 1,
                    })
        if not cands:
            cands.append({"index": 0, "source": "whole", "offset": 0,
                          "size": self.img.size, "label": "whole image"})
        return cands


# ---------------------------------------------------------------------------
# filesystem detection (all offsets relative to the partition start)
# ---------------------------------------------------------------------------
def detect_fs(img, base, ctx):
    boot = img.read(base, 512, "fs boot @%d" % base)
    info = {"base": base, "type": "NONE", "boot": boot, "reason": ""}
    if len(boot) < 512:
        info["reason"] = "boot sector unreadable (got %d bytes)" % len(boot)
        return info
    if boot == b"\x00" * 512:
        info["reason"] = "boot sector is all zero"
        return info
    if boot[3:11] == b"EXFAT   ":
        info["type"] = "exFAT"
        info["fsname"] = "EXFAT   "
        return info
    if boot[3:11] == b"NTFS    ":
        info["type"] = "NTFS"
        info["reason"] = "NTFS detected; this parser does not implement NTFS"
        return info
    bps = u16(boot, 0x0B)
    spc = u8(boot, 0x0D)
    jump = boot[0]
    if bps in (512, 1024, 2048, 4096) and spc and (spc & (spc - 1)) == 0 and jump in (0xEB, 0xE9):
        fat16 = u16(boot, 0x16) or 0
        fat32 = u32(boot, 0x24) or 0
        rootents = u16(boot, 0x11) or 0
        label = boot[0x52:0x5A]
        info["fsname"] = label.decode("latin-1")
        if fat32 and rootents == 0:
            info["type"] = "FAT32"
            return info
        if label == b"FAT32   ":
            info["type"] = "FAT32"
            info["reason"] = "classified FAT32 from the 'FAT32   ' label at 0x52"
            return info
        # FAT12 vs FAT16 from the cluster count
        reserved = u16(boot, 0x0E) or 0
        nfats = u8(boot, 0x10) or 0
        tot16 = u16(boot, 0x13) or 0
        tot32 = u32(boot, 0x20) or 0
        total = tot16 or tot32
        if total and fat16 and nfats and bps:
            root_secs = (rootents * 32 + bps - 1) // bps
            data = total - reserved - nfats * fat16 - root_secs
            clusters = data // spc if data > 0 else 0
            info["type"] = "FAT12" if clusters < 4085 else "FAT16"
            info["clusters"] = clusters
            return info
        info["reason"] = "BPB looks FAT-ish but geometry is not usable"
        return info
    info["reason"] = "no exFAT/FAT/NTFS boot signature"
    return info


def fs_rows(ctx, prefix, fs):
    ctx.add(prefix + ".type", fs["type"])
    ctx.add(prefix + ".offset", fs.get("base"))
    if fs.get("reason"):
        ctx.add(prefix + ".reason", fs["reason"])
    if fs.get("fsname"):
        ctx.add(prefix + ".fs_name_string", fs["fsname"])
    if fs.get("clusters") is not None:
        ctx.add(prefix + ".cluster_count_bpb", fs["clusters"])


# ---------------------------------------------------------------------------
# FAT12 / FAT16 / FAT32
# ---------------------------------------------------------------------------
def fat_datetime(date, time, tenths=None):
    """FAT packed date/time -> ISO-ish local string, or None if invalid."""
    if not date:
        return None
    y = 1980 + ((date >> 9) & 0x7F)
    mo = (date >> 5) & 0x0F
    d = date & 0x1F
    if time is None:
        time = 0
    hh = (time >> 11) & 0x1F
    mi = (time >> 5) & 0x3F
    ss = (time & 0x1F) * 2
    if not (1 <= mo <= 12 and 1 <= d <= 31 and hh < 24 and mi < 60 and ss < 60):
        return None
    try:
        dt = datetime(y, mo, d, hh, mi, ss)
    except ValueError:
        return None
    if tenths:
        # FAT stores 0..199 in 10ms units; values >99 add 1s rather than microsecond overflow
        dt = dt.replace(microsecond=(min(tenths, 199) * 10000) % 1000000)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def lfn_checksum(short11):
    s = 0
    for b in short11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def lfn_chars(entry):
    """The 13 UTF-16LE code units of one LFN entry, in on-disk order."""
    return entry[1:11] + entry[14:26] + entry[28:32]


def decode_short_name(raw11, case_flags=0):
    """8.3 name from its 11 raw bytes (CP437 fallback), with NT case flags."""
    base = bytearray(raw11[0:8])
    ext = bytearray(raw11[8:11])
    if base and base[0] == 0x05:      # 0xE5 is stored as 0x05
        base[0] = 0xE5
    name = bytes(base).rstrip(b" ").decode("cp437", "replace")
    ext_s = bytes(ext).rstrip(b" ").decode("cp437", "replace")
    if case_flags & 0x08:
        name = name.lower()
    if case_flags & 0x10:
        ext_s = ext_s.lower()
    return name + ("." + ext_s if ext_s else "")


class FatVolume:
    """FAT12/16/32 volume rooted at `base` (a partition start, in bytes)."""

    def __init__(self, img, base, boot, ctx):
        self.img = img
        self.base = base
        self.boot = boot
        self.ctx = ctx
        self.kind = "FAT"
        self.bps = u16(boot, 0x0B) or 0
        self.spc = u8(boot, 0x0D) or 0
        self.reserved = u16(boot, 0x0E) or 0
        self.nfats = u8(boot, 0x10) or 0
        self.root_entries = u16(boot, 0x11) or 0
        self.total16 = u16(boot, 0x13) or 0
        self.fat16 = u16(boot, 0x16) or 0
        self.total32 = u32(boot, 0x20) or 0
        self.fat32 = u32(boot, 0x24) or 0
        self.root_cluster = u32(boot, 0x2C) or 0
        self.label_fsname = boot[0x52:0x5A].decode("latin-1")
        self.volume_label = None

        if self.bps not in (512, 1024, 2048, 4096):
            raise FsError("implausible bytes/sector %r at BPB 0x0B" % (self.bps,))
        if not self.spc or (self.spc & (self.spc - 1)) or self.spc > 128:
            raise FsError("implausible sectors/cluster %r at BPB 0x0D" % (self.spc,))
        if not self.nfats or self.nfats > 8:
            raise FsError("implausible number of FATs %r at BPB 0x10" % (self.nfats,))
        self.total_sectors = self.total16 or self.total32
        if not self.total_sectors:
            # some formatters leave both totals at 0 for a whole-device volume
            self.total_sectors = max(0, (img.size - base) // self.bps)
            ctx.warn("total sectors field is 0; derived %d from the image length"
                     % self.total_sectors)
        self.fat_size = self.fat32 or self.fat16
        if not self.fat_size:
            raise FsError("FAT size is 0 in both 0x16 and 0x24")
        self.cluster_size = self.bps * self.spc

        # classify
        if self.fat32 and self.root_entries == 0:
            self.fat_type = 32
        elif self.label_fsname == "FAT32   ":
            self.fat_type = 32
        else:
            self.fat_type = None  # decided below from the cluster count

        self.fat_off = base + self.reserved * self.bps
        self.root_dir_sectors = (self.root_entries * 32 + self.bps - 1) // self.bps
        self.root_off = base + (self.reserved + self.nfats * self.fat_size) * self.bps
        self.data_off = self.root_off + self.root_dir_sectors * self.bps
        data_sectors = self.total_sectors - self.reserved - self.nfats * self.fat_size - self.root_dir_sectors
        if data_sectors <= 0:
            raise FsError("data region is empty (total=%d reserved=%d fats=%d fat_size=%d root=%d)"
                          % (self.total_sectors, self.reserved, self.nfats,
                             self.fat_size, self.root_dir_sectors))
        self.cluster_count = data_sectors // self.spc
        if self.fat_type is None:
            self.fat_type = 12 if self.cluster_count < 4085 else (16 if self.cluster_count < 65525 else 32)
        if self.fat_type == 32 and not self.root_cluster:
            self.root_cluster = 2
            ctx.warn("FAT32 root cluster field is 0; assuming 2")
        # how many clusters actually fit inside the image
        if self.cluster_size:
            self.cluster_count_img = max(0, (img.size - self.data_off) // self.cluster_size)
        else:
            self.cluster_count_img = 0
        self.max_cluster = min(self.cluster_count, self.cluster_count_img) + 1
        if self.cluster_count_img < self.cluster_count:
            ctx.warn("BPB claims %d clusters but only %d fit in the image"
                     % (self.cluster_count, self.cluster_count_img))
        self._fat_cache = b""
        self._fat_cache_off = -1
        self.volume_serial = u32(boot, 0x27) if self.fat_type != 32 else u32(boot, 0x43)
        self.kind = "FAT%d" % self.fat_type

    # -- geometry -----------------------------------------------------------
    def geometry_rows(self, ctx, prefix="fs"):
        ctx.add(prefix + ".type", "FAT%d" % self.fat_type)
        ctx.add(prefix + ".base_offset", self.base)
        ctx.add(prefix + ".bytes_per_sector", self.bps)
        ctx.add(prefix + ".sectors_per_cluster", self.spc)
        ctx.add(prefix + ".cluster_size", self.cluster_size)
        ctx.add(prefix + ".reserved_sectors", self.reserved)
        ctx.add(prefix + ".fat_count", self.nfats)
        ctx.add(prefix + ".fat_size_sectors", self.fat_size)
        ctx.add(prefix + ".root_entries", self.root_entries)
        ctx.add(prefix + ".total_sectors", self.total_sectors)
        ctx.add(prefix + ".cluster_count", self.cluster_count)
        ctx.add(prefix + ".cluster_count_in_image", self.cluster_count_img)
        ctx.add(prefix + ".root_cluster", self.root_cluster if self.fat_type == 32 else "n/a (fixed root dir)")
        ctx.add(prefix + ".fs_name_string", self.label_fsname)
        ctx.add(prefix + ".volume_serial", "0x%08X" % self.volume_serial if self.volume_serial is not None else "n/a")
        ctx.add(prefix + ".data_offset", self.data_off)

    def cluster_offset(self, cl):
        return self.data_off + (cl - 2) * self.cluster_size

    # -- FAT access ---------------------------------------------------------
    def _fat_read(self, off, n):
        if not (self._fat_cache_off <= off and off + n <= self._fat_cache_off + len(self._fat_cache)):
            wstart = off - (off % FAT_WINDOW)
            self._fat_cache = self.img.read(wstart, FAT_WINDOW, "FAT")
            self._fat_cache_off = wstart
        rel = off - self._fat_cache_off
        return self._fat_cache[rel:rel + n]

    def fat_entry(self, cl):
        if self.fat_type == 32:
            b = self._fat_read(self.fat_off + cl * 4, 4)
            if len(b) < 4:
                return None
            return int.from_bytes(b, "little") & 0x0FFFFFFF
        if self.fat_type == 16:
            b = self._fat_read(self.fat_off + cl * 2, 2)
            if len(b) < 2:
                return None
            return int.from_bytes(b, "little")
        # FAT12: 1.5 bytes per entry
        off = self.fat_off + (cl * 3) // 2
        b = self._fat_read(off, 2)
        if len(b) < 2:
            return None
        v = int.from_bytes(b, "little")
        return (v >> 4) if (cl & 1) else (v & 0x0FFF)

    def is_eoc(self, v):
        if self.fat_type == 32:
            return v >= 0x0FFFFFF8
        if self.fat_type == 16:
            return v >= 0xFFF8
        return v >= 0x0FF8

    def is_bad(self, v):
        if self.fat_type == 32:
            return v == 0x0FFFFFF7
        if self.fat_type == 16:
            return v == 0xFFF7
        return v == 0x0FF7

    def chain(self, start, need=None, what=""):
        """Follow a FAT chain.  Returns dict(clusters, complete, reason)."""
        res = {"clusters": [], "complete": True, "reason": "", "seen_eoc": False}
        if start is None:
            res["complete"] = False
            res["reason"] = "no first cluster"
            return res
        if start == 0:
            res["complete"] = False
            res["reason"] = "first cluster is 0 (size>0 but no data)"
            return res
        if start == 1:
            res["complete"] = False
            res["reason"] = "first cluster 1 is reserved"
            return res
        seen = set()
        cl = start
        guard = 0
        max_guard = max(self.cluster_count + 2, 16)
        while True:
            if cl < 2 or cl > self.max_cluster:
                res["complete"] = False
                res["reason"] = "cluster %d outside [2,%d] (%s)" % (cl, self.max_cluster, what)
                break
            if cl in seen:
                res["complete"] = False
                res["reason"] = "loop detected at cluster %d (%s)" % (cl, what)
                break
            seen.add(cl)
            res["clusters"].append(cl)
            if need is not None and len(res["clusters"]) >= need:
                break
            v = self.fat_entry(cl)
            if v is None:
                res["complete"] = False
                res["reason"] = "FAT entry unreadable for cluster %d" % cl
                break
            if self.is_eoc(v):
                res["seen_eoc"] = True
                break
            if self.is_bad(v):
                res["complete"] = False
                res["reason"] = "bad-cluster marker at cluster %d" % cl
                break
            if v == 0:
                res["complete"] = False
                res["reason"] = "free FAT entry after cluster %d (chain truncated)" % cl
                break
            cl = v
            guard += 1
            if guard > max_guard:
                res["complete"] = False
                res["reason"] = "chain walk guard exceeded"
                break
        return res

    def read_clusters(self, clusters, limit_bytes=None):
        buf = bytearray()
        for cl in clusters:
            if limit_bytes is not None and len(buf) >= limit_bytes:
                break
            off = self.cluster_offset(cl)
            chunk = self.img.read(off, self.cluster_size, "cluster %d" % cl)
            if not chunk:
                break
            buf += chunk
        if limit_bytes is not None and len(buf) > limit_bytes:
            del buf[limit_bytes:]        # the last cluster is only partly wanted
        return bytes(buf)

    # -- directories --------------------------------------------------------
    def _dir_stream(self, cluster, is_root):
        if is_root and self.fat_type != 32:
            data = self.img.read(self.root_off, self.root_entries * 32, "fixed root dir")
            return data, {"complete": True, "reason": "", "clusters": []}
        ch = self.chain(cluster, what="directory")
        data = self.read_clusters(ch["clusters"], MAX_DIR_BYTES)
        return data, ch

    def _list_dir(self, cluster, is_root, path):
        stream, ch = self._dir_stream(cluster, is_root)
        entries = []
        if not ch.get("complete", True):
            self.ctx.warn("directory %s: %s" % (path, ch.get("reason")))
        lfn = []          # [(seq, 32-byte entry)]
        lfn_broken = False
        pos = 0
        n = len(stream)
        while pos + 32 <= n:
            e = stream[pos:pos + 32]
            pos += 32
            b0 = e[0]
            attr = e[0x0B]
            if b0 == 0x00:
                break                      # end-of-directory marker
            if b0 == 0xE5:
                if attr == 0x0F:
                    lfn = []               # deleted LFN run
                    continue
                # deleted 8.3 entry: first name byte is lost
                raw11 = bytes([0x3F]) + e[1:11]      # '?' placeholder
                name = "?" + decode_short_name(raw11, e[0x0C])[1:]
                entries.append(self._mk_entry(
                    name=name, short="?" + decode_short_name(raw11)[1:], attr=attr,
                    cluster_lo=u16(e, 0x1A), cluster_hi=u16(e, 0x14),
                    size=u32(e, 0x1C), path=path, deleted=True, e=e,
                    lfn_used=False, lfn_ck="n/a"))
                lfn = []
                continue
            if attr == 0x0F:
                seq = b0 & 0x1F
                if b0 & 0x40:
                    lfn = []               # last logical entry starts a new run
                    lfn_broken = False
                lfn.append((seq, e))
                continue
            # a normal 8.3 (or volume-label) entry
            raw11 = e[0:11]
            short = decode_short_name(raw11, e[0x0C])
            name = short
            lfn_used = False
            lfn_ck = "n/a"
            if lfn:
                lfn_sorted = sorted(lfn, key=lambda t: t[0])
                expected = list(range(1, len(lfn_sorted) + 1))
                got = [t[0] for t in lfn_sorted]
                ck = lfn_checksum(raw11)
                stored = lfn_sorted[0][1][0x0D]
                lfn_ck = "ok" if (ck == stored and got == expected) else "mismatch"
                if lfn_ck == "mismatch" and got != expected:
                    self.ctx.warn("LFN sequence gap in %s (got %r)" % (path, got))
                buf = b"".join(lfn_chars(t[1]) for t in lfn_sorted)
                txt = buf.decode("utf-16-le", "replace")
                txt = txt.split("\x00")[0]
                if txt:
                    name = txt
                    lfn_used = True
                lfn = []
            is_label = bool(attr & 0x08)
            ent = self._mk_entry(
                name=name, short=short, attr=attr, cluster_lo=u16(e, 0x1A),
                cluster_hi=u16(e, 0x14), size=u32(e, 0x1C), path=path,
                deleted=False, e=e, lfn_used=lfn_used, lfn_ck=lfn_ck)
            if is_label:
                self.volume_label = name.strip()
                continue
            entries.append(ent)
        return entries

    def _mk_entry(self, name, short, attr, cluster_lo, cluster_hi, size, path, deleted,
                  e, lfn_used, lfn_ck):
        if self.fat_type == 32:
            first = ((cluster_hi or 0) << 16) | (cluster_lo or 0)
        else:
            first = cluster_lo or 0
        is_dir = bool(attr & 0x10) and not (attr & 0x08)
        ctime = fat_datetime(u16(e, 0x10), u16(e, 0x0E), u8(e, 0x0D))
        mtime = fat_datetime(u16(e, 0x18), u16(e, 0x16))
        adate = fat_datetime(u16(e, 0x12), 0)
        return {
            "fs": "FAT%d" % self.fat_type,
            "name": name,
            "short_name": short,
            "path": join_path(path, name),
            "is_dir": is_dir,
            "is_volume_label": False,
            "deleted": deleted,
            "attr": attr,
            "size": size or 0,
            "size_raw": size,
            "first_cluster": first,
            "ctime": ctime,
            "mtime": mtime,
            "atime": adate,
            "lfn": lfn_used,
            "lfn_checksum": lfn_ck,
            "raw": e,
        }

    # -- public walk --------------------------------------------------------
    def root_dir(self):
        return (self.root_cluster, True) if self.fat_type == 32 else (None, True)

    def resolve(self, path):
        comps = [c for c in (path or "/").split("/") if c not in ("", ".")]
        cluster, is_root = self.root_dir()
        for comp in comps:
            entries = self._list_dir(cluster, is_root, "/" if is_root else "")
            hit = None
            for ent in entries:
                if ent["deleted"] or not ent["is_dir"]:
                    continue
                if ent["name"].lower() == comp.lower():
                    hit = ent
                    break
            if hit is None:
                raise FsError("path component %r not found" % comp)
            cluster, is_root = hit["first_cluster"], False
        return cluster, is_root

    def list_all(self, start_path="/"):
        cluster, is_root = self.resolve(start_path)
        base = "/" + "/".join(c for c in (start_path or "/").split("/") if c not in ("", "."))
        out = []
        stats = {"dirs": 0, "files": 0, "deleted": 0, "bytes": 0, "truncated": False,
                 "dir_seen": set()}
        first = self._list_dir(cluster, is_root, base)
        stats["dirs"] += 1
        if cluster is not None:
            stats["dir_seen"].add(cluster)
        self._walk(first, base, 1, out, stats)
        return out, stats

    def _walk(self, entries, path, depth, out, stats):
        for ent in entries:
            out.append(ent)
            if ent["deleted"]:
                stats["deleted"] += 1
            elif ent["is_dir"]:
                stats["dirs"] += 1
            else:
                stats["files"] += 1
                stats["bytes"] += ent["size"]
            if len(out) > MAX_ENTRIES:
                if not stats["truncated"]:
                    self.ctx.warn("entry limit %d reached; listing truncated" % MAX_ENTRIES)
                stats["truncated"] = True
                return
            if ent["is_dir"] and not ent["deleted"]:
                if depth >= MAX_DIR_DEPTH:
                    self.ctx.warn("max depth %d reached at %s" % (MAX_DIR_DEPTH, ent["path"]))
                    continue
                key = ent["first_cluster"]
                if key in stats["dir_seen"]:
                    self.ctx.warn("directory alias/loop at %s (cluster %r already walked)"
                                  % (ent["path"], key))
                    ent["loop"] = True
                    continue
                stats["dir_seen"].add(key)
                sub = self._list_dir(key, False, ent["path"])
                self._walk(sub, ent["path"], depth + 1, out, stats)

    # -- file bytes ---------------------------------------------------------
    def read_file(self, ent):
        """Return dict(data, clamped, reason, clusters, complete)."""
        size = ent["size"] or 0
        notes = []
        if ent["is_dir"]:
            return {"data": b"", "clamped": False, "reason": "is a directory",
                    "clusters": [], "complete": True}
        if size == 0:
            return {"data": b"", "clamped": False, "reason": "", "clusters": [],
                    "complete": True}
        need = (size + self.cluster_size - 1) // self.cluster_size
        ch = self.chain(ent["first_cluster"], need=need, what=ent["path"])
        data = self.read_clusters(ch["clusters"], limit_bytes=MAX_FILE_BYTES)
        clamped = False
        notes = []
        # never trust the size field: bound it by the image and by the chain
        eff = size
        abs_start = self.cluster_offset(ch["clusters"][0]) if ch["clusters"] else None
        if abs_start is not None and abs_start + eff > self.img.size:
            eff = max(0, self.img.size - abs_start)
            clamped = True
            notes.append("size %d runs past the image end; clamped to %d bytes"
                         % (size, eff))
        if eff > MAX_FILE_BYTES:
            eff = MAX_FILE_BYTES
            clamped = True
            notes.append("in-memory cap %d bytes" % MAX_FILE_BYTES)
        if len(data) < eff:
            clamped = True
            notes.append("chain/EOF supplied %d of %d bytes%s"
                         % (len(data), eff,
                            " (%s)" % ch["reason"] if ch["reason"] else ""))
        data = data[:eff]
        return {"data": data, "clamped": clamped, "reason": "; ".join(notes),
                "clusters": ch["clusters"], "complete": ch.get("complete", True),
                "chain_reason": ch.get("reason", "")}


# ---------------------------------------------------------------------------
# exFAT
# ---------------------------------------------------------------------------
def ror1_16(h):
    return ((h >> 1) | ((h & 1) << 15)) & 0xFFFF


def ror1_32(h):
    return ((h >> 1) | ((h & 1) << 31)) & 0xFFFFFFFF


def exfat_boot_checksum(region):
    h = 0
    for i, b in enumerate(region):
        if i in (106, 107, 112):
            continue
        h = (ror1_32(h) + b) & 0xFFFFFFFF
    return h


def exfat_set_checksum(entries):
    h = 0
    for i, b in enumerate(entries):
        if i in (2, 3):
            continue
        h = (ror1_16(h) + b) & 0xFFFF
    return h


def exfat_name_hash(units, upcase):
    h = 0
    for c in units:
        u = upcase.map(c) if upcase is not None else c
        h = (ror1_16(h) + (u & 0xFF)) & 0xFFFF
        h = (ror1_16(h) + ((u >> 8) & 0xFF)) & 0xFFFF
    return h


class ExfatUpcase:
    """Decoded 0x82 up-case table (handles the 0xFFFF run-length compression)."""

    def __init__(self, raw):
        self.raw = raw
        self.table = []
        self.valid = False
        n = len(raw) // 2
        if n < 1:
            return
        vals = [int.from_bytes(raw[i * 2:i * 2 + 2], "little") for i in range(n)]
        out = []
        i = 0
        while i < n:
            v = vals[i]
            if v == 0xFFFF and i + 1 < n:
                run = vals[i + 1]
                out.extend(range(len(out), len(out) + run))
                i += 2
            else:
                out.append(v)
                i += 1
        self.table = out
        self.valid = len(out) >= 0x80

    def map(self, cp):
        if 0 <= cp < len(self.table):
            v = self.table[cp]
            return cp if v == 0xFFFF else v
        return cp


def exfat_datetime(ts, tenths=0, utc_off=None):
    if not ts:
        return None
    sec = (ts & 0x1F) * 2
    minute = (ts >> 5) & 0x3F
    hour = (ts >> 11) & 0x1F
    day = (ts >> 16) & 0x1F
    month = (ts >> 21) & 0x0F
    year = 1980 + ((ts >> 25) & 0x7F)
    if not (1 <= month <= 12 and 1 <= day <= 31 and hour < 24 and minute < 60 and sec < 60):
        return None
    try:
        d = datetime(year, month, day, hour, minute, sec)
    except ValueError:
        return None
    if tenths:
        d = d.replace(microsecond=min(tenths, 199) * 10000)
    return d.strftime("%Y-%m-%dT%H:%M:%S")


class ExfatVolume:
    """exFAT volume rooted at `base` (a partition start, in bytes)."""

    def __init__(self, img, base, boot, ctx):
        self.img = img
        self.base = base
        self.boot = boot
        self.ctx = ctx
        self.kind = "exFAT"
        self.bps_shift = u8(boot, 0x6C)
        self.spc_shift = u8(boot, 0x6D)
        if self.bps_shift is None or self.spc_shift is None:
            raise FsError("boot sector too short for the shift fields")
        if self.bps_shift < 9 or self.bps_shift > 12:
            raise FsError("implausible bytes/sector shift %d at 0x6C" % self.bps_shift)
        if self.spc_shift > 25 - self.bps_shift:
            raise FsError("implausible sectors/cluster shift %d at 0x6D" % self.spc_shift)
        self.bps = 1 << self.bps_shift
        self.spc = 1 << self.spc_shift
        self.cluster_size = self.bps * self.spc
        self.bpc_shift = self.bps_shift + self.spc_shift
        self.partition_offset = u64(boot, 0x40)
        self.volume_length = u64(boot, 0x48)
        self.fat_offset = u32(boot, 0x50)
        self.fat_length = u32(boot, 0x54)
        self.heap_offset = u32(boot, 0x58)
        self.cluster_count = u32(boot, 0x5C)
        self.root_cluster = u32(boot, 0x60)
        self.volume_serial = u32(boot, 0x64)
        self.fs_revision = u16(boot, 0x68)
        self.volume_flags = u16(boot, 0x6A)
        self.num_fats = u8(boot, 0x6E)
        self.drive_select = u8(boot, 0x6F)
        self.percent_in_use = u8(boot, 0x70)
        self.boot_signature = u16(boot, 0x1FE)
        if not self.cluster_count:
            raise FsError("cluster count at 0x5C is 0")
        if not self.root_cluster:
            raise FsError("root directory cluster at 0x60 is 0")
        self.fat_abs = base + self.fat_offset * self.bps
        self.heap_abs = base + self.heap_offset * self.bps
        self.cluster_count_img = max(0, (img.size - self.heap_abs) // self.cluster_size)
        self.max_cluster = min(self.cluster_count, self.cluster_count_img) + 1
        if self.cluster_count_img < self.cluster_count:
            ctx.warn("exFAT claims %d clusters but only %d fit in the image"
                     % (self.cluster_count, self.cluster_count_img))
        self.bitmap = None
        self.upcase = None
        self.volume_label = None
        self._need_root_prescan = True

    def geometry_rows(self, ctx, prefix="fs"):
        ctx.add(prefix + ".type", "exFAT")
        ctx.add(prefix + ".base_offset", self.base)
        ctx.add(prefix + ".bytes_per_sector", self.bps)
        ctx.add(prefix + ".bytes_per_sector_shift_0x6c", self.bps_shift)
        ctx.add(prefix + ".sectors_per_cluster_shift_0x6d", self.spc_shift)
        ctx.add(prefix + ".bytes_per_cluster_shift", self.bpc_shift)
        ctx.add(prefix + ".sectors_per_cluster", self.spc)
        ctx.add(prefix + ".cluster_size", self.cluster_size)
        ctx.add(prefix + ".partition_offset_sectors_0x40", self.partition_offset)
        ctx.add(prefix + ".partition_offset_bytes_0x40", (self.partition_offset or 0) * self.bps)
        ctx.add(prefix + ".volume_length_sectors_0x48", self.volume_length)
        ctx.add(prefix + ".fat_offset_sectors_0x50", self.fat_offset)
        ctx.add(prefix + ".fat_length_sectors_0x54", self.fat_length)
        ctx.add(prefix + ".cluster_heap_offset_sectors_0x58", self.heap_offset)
        ctx.add(prefix + ".cluster_count_0x5c", self.cluster_count)
        ctx.add(prefix + ".cluster_count_in_image", self.cluster_count_img)
        ctx.add(prefix + ".root_dir_cluster_0x60", self.root_cluster)
        ctx.add(prefix + ".volume_serial", "0x%08X" % self.volume_serial)
        ctx.add(prefix + ".fs_revision", "%d.%d" % ((self.fs_revision or 0) >> 8,
                                                    (self.fs_revision or 0) & 0xFF))
        ctx.add(prefix + ".volume_flags", "0x%04X" % (self.volume_flags or 0))
        ctx.add(prefix + ".num_fats_0x6e", self.num_fats)
        ctx.add(prefix + ".drive_select_0x6f", "0x%02X" % (self.drive_select or 0))
        ctx.add(prefix + ".percent_in_use_0x70", self.percent_in_use)
        ctx.add(prefix + ".boot_signature_0x1fe", "0x%04X" % (self.boot_signature or 0))
        # boot region checksum over the first 11 sectors (offsets 106,107,112 excluded)
        region = self.img.read(self.base, 11 * self.bps, "exfat boot region")
        if len(region) == 11 * self.bps:
            calc = exfat_boot_checksum(region)
            ctx.add(prefix + ".boot_checksum_calc", "0x%08X" % calc)
            # the checksum sector is sector 11; its value is repeated 128x
            cs = self.img.read(self.base + 11 * self.bps, 4, "exfat boot checksum")
            if len(cs) == 4:
                stored = int.from_bytes(cs, "little")
                ctx.add(prefix + ".boot_checksum_stored", "0x%08X" % stored)
                ctx.add(prefix + ".boot_checksum_ok", calc == stored)
        if self.bitmap is not None:
            ctx.add(prefix + ".allocation_bitmap_cluster", self.bitmap.get("cluster"))
            ctx.add(prefix + ".allocation_bitmap_bytes", self.bitmap.get("length"))
            ctx.add(prefix + ".allocation_bitmap_free_clusters", self.bitmap.get("free"))
        if self.upcase is not None:
            ctx.add(prefix + ".upcase_table_bytes", len(self.upcase.raw))
            ctx.add(prefix + ".upcase_table_entries", len(self.upcase.table))

    # -- geometry -----------------------------------------------------------
    def cluster_offset(self, cl):
        return self.heap_abs + (cl - 2) * self.cluster_size

    def fat_entry(self, cl):
        b = self.img.read(self.fat_abs + cl * 4, 4, "exfat FAT")
        if len(b) < 4:
            return None
        return int.from_bytes(b, "little") & 0xFFFFFFFF

    def is_eoc(self, v):
        return v is not None and v >= 0xFFFFFFF8

    def chain(self, start, need=None, what=""):
        res = {"clusters": [], "complete": True, "reason": "", "seen_eoc": False}
        if not start or start < 2:
            res["complete"] = False
            res["reason"] = "invalid first cluster %r" % (start,)
            return res
        seen = set()
        cl = start
        guard = 0
        max_guard = max(self.cluster_count + 2, 16)
        while True:
            if cl < 2 or cl > self.max_cluster:
                res["complete"] = False
                res["reason"] = "cluster %d outside [2,%d] (%s)" % (cl, self.max_cluster, what)
                break
            if cl in seen:
                res["complete"] = False
                res["reason"] = "loop detected at cluster %d" % cl
                break
            seen.add(cl)
            res["clusters"].append(cl)
            if need is not None and len(res["clusters"]) >= need:
                break
            v = self.fat_entry(cl)
            if v is None:
                res["complete"] = False
                res["reason"] = "FAT entry unreadable"
                break
            if self.is_eoc(v):
                res["seen_eoc"] = True
                break
            if v == 0xFFFFFFF7:
                res["complete"] = False
                res["reason"] = "bad-cluster marker at %d" % cl
                break
            if v == 0:
                res["complete"] = False
                res["reason"] = "free FAT entry after cluster %d" % cl
                break
            cl = v
            guard += 1
            if guard > max_guard:
                res["complete"] = False
                res["reason"] = "chain walk guard exceeded"
                break
        return res

    def read_clusters(self, clusters, limit_bytes=None):
        buf = bytearray()
        for cl in clusters:
            if limit_bytes is not None and len(buf) >= limit_bytes:
                break
            chunk = self.img.read(self.cluster_offset(cl), self.cluster_size, "cluster %d" % cl)
            if not chunk:
                break
            buf += chunk
        if limit_bytes is not None and len(buf) > limit_bytes:
            del buf[limit_bytes:]
        return bytes(buf)

    def contiguous_clusters(self, start, n):
        if n <= 0:
            return []
        if start < 2 or start + n - 1 > self.max_cluster:
            return [c for c in range(start, min(start + n, self.max_cluster + 1)) if c >= 2]
        return list(range(start, start + n))

    # -- root prescan (bitmap / upcase / label) ------------------------------
    def prescan(self):
        """Read the root directory's bitmap/up-case entries (idempotent)."""
        if self._need_root_prescan:
            self._prescan_root()

    def _prescan_root(self):
        self._need_root_prescan = False
        ch = self.chain(self.root_cluster, what="root dir")
        stream = self.read_clusters(ch["clusters"], MAX_DIR_BYTES)
        pos = 0
        n = len(stream)
        while pos + 32 <= n:
            e = stream[pos:pos + 32]
            t = e[0]
            if t == 0x00:
                break
            if t == 0x81:
                cl = u32(e, 0x14)
                length = u64(e, 0x18)
                info = {"cluster": cl, "length": length, "free": None, "set_bits": None}
                if cl and length:
                    ndata = min(length, 8 * 1024 * 1024)
                    ncl = (ndata + self.cluster_size - 1) // self.cluster_size
                    ch2 = self.chain(cl, need=ncl, what="allocation bitmap")
                    bm = self.read_clusters(ch2["clusters"], limit_bytes=ndata)
                    if bm:
                        used = 0
                        for byte in bm:
                            used += bin(byte).count("1")
                        info["set_bits"] = used
                        info["free"] = max(0, self.cluster_count - used)
                self.bitmap = info
                pos += 32
                continue
            if t == 0x82:
                cl = u32(e, 0x14)
                length = u64(e, 0x18)
                if cl and length:
                    ndata = min(length, 4 * 1024 * 1024)
                    ncl = (ndata + self.cluster_size - 1) // self.cluster_size
                    ch2 = self.chain(cl, need=ncl, what="upcase table")
                    raw = self.read_clusters(ch2["clusters"], limit_bytes=ndata)
                    cs = u32(e, 0x04)
                    if raw and cs is not None:
                        calc = 0
                        for b in raw:
                            calc = (ror1_32(calc) + b) & 0xFFFFFFFF
                        self.upcase = ExfatUpcase(raw)
                        self.upcase.checksum_ok = (calc == cs)
                pos += 32
                continue
            if t == 0x83:
                ln = e[1]
                raw = e[2:2 + min(ln, 22) * 2]
                self.volume_label = raw.decode("utf-16-le", "replace")
                pos += 32
                continue
            pos += 32

    # -- directories --------------------------------------------------------
    def _list_dir(self, cluster, is_root, path, depth=0):
        if is_root and self._need_root_prescan:
            self._prescan_root()
        ch = self.chain(cluster, what="directory")
        stream = self.read_clusters(ch["clusters"], MAX_DIR_BYTES)
        if not ch.get("complete", True):
            self.ctx.warn("directory %s: %s" % (path, ch.get("reason")))
        entries = []
        pos = 0
        n = len(stream)
        while pos + 32 <= n:
            e = stream[pos:pos + 32]
            t0 = e[0]
            if t0 == 0x00:
                break
            in_use = bool(t0 & 0x80)
            etype = t0 & 0x7F
            if etype != 0x05:
                pos += 32          # bitmap / upcase / label / unknown
                continue
            nsec = e[1]
            if nsec < 2 or nsec > 18:
                self.ctx.warn("%s: file entry at %d has implausible secondary count %d"
                              % (path, pos, nsec))
                pos += 32
                continue
            total = 32 * (1 + nsec)
            raw = stream[pos:pos + total]
            if len(raw) < total:
                self.ctx.warn("%s: entry set at %d truncated by the directory end"
                              % (path, pos))
                break
            self._parse_set(raw, nsec, path, entries, in_use, pos)
            pos += total
        return entries

    def _parse_set(self, raw, nsec, path, entries, in_use, pos):
        fent = raw[0:32]
        se = raw[32:64] if len(raw) >= 64 else b""
        # 0xC0 & 0x7F == 0x40 (stream extension), 0xC1 & 0x7F == 0x41 (file name)
        if len(se) < 32 or (se[0] & 0x7F) != 0x40:
            self.ctx.warn("%s: entry set at %d has no stream extension" % (path, pos))
            return
        flags = se[1]
        name_len = se[3]
        name_hash_stored = u16(se, 4)
        valid_length = u64(se, 8)
        first_cluster = u32(se, 20)
        data_length = u64(se, 24)
        attr = u16(fent, 4)
        # entry-set checksum
        calc = exfat_set_checksum(raw)
        stored = u16(fent, 2)
        ck = "ok" if (calc == stored) else "mismatch"
        # name
        units = []
        for k in range(2, nsec):
            ne = raw[32 * k:32 * (k + 1)]
            if len(ne) < 32 or (ne[0] & 0x7F) != 0x41:
                self.ctx.warn("%s: secondary entry %d is not a file-name entry" % (path, k))
                continue
            units.extend(ne[j] | (ne[j + 1] << 8) for j in range(2, 32, 2))
        name = ""
        if name_len:
            units = units[:name_len]
            name = "".join(chr(c) for c in units)
        if not name:
            name = "?entry_%d" % pos
        nh = exfat_name_hash(units, self.upcase)
        if name_hash_stored is None:
            nh_ok = "n/a"
        elif self.upcase is None:
            nh_ok = "unverified"
        else:
            nh_ok = "ok" if nh == name_hash_stored else "mismatch"
        is_dir = bool(attr & 0x10)
        ent = {
            "fs": "exFAT",
            "name": name,
            "short_name": "",
            "path": join_path(path, name),
            "is_dir": is_dir,
            "is_volume_label": False,
            "deleted": not in_use,
            "attr": attr,
            "size": data_length or 0,
            "size_raw": data_length,
            "valid_data_length": valid_length,
            "first_cluster": first_cluster or 0,
            "no_fat_chain": bool(flags & 0x02),
            "ctime": exfat_datetime(u32(fent, 8), u8(fent, 12), i8(fent, 13)),
            "mtime": exfat_datetime(u32(fent, 16), u8(fent, 20), i8(fent, 21)),
            "atime": exfat_datetime(u32(fent, 24), u8(fent, 28), i8(fent, 29)),
            "lfn": True,
            "lfn_checksum": ck,
            "name_hash": nh_ok,
            "raw": raw,
        }
        if ent["deleted"]:
            ent["name"] = "(deleted) " + name
            ent["path"] = join_path(path, ent["name"])
        entries.append(ent)

    # -- public walk --------------------------------------------------------
    def root_dir(self):
        return self.root_cluster, True

    def resolve(self, path):
        comps = [c for c in (path or "/").split("/") if c not in ("", ".")]
        cluster, is_root = self.root_dir()
        for comp in comps:
            entries = self._list_dir(cluster, is_root, "/" if is_root else "")
            hit = None
            for ent in entries:
                if ent["deleted"] or not ent["is_dir"]:
                    continue
                if ent["name"].lower() == comp.lower():
                    hit = ent
                    break
            if hit is None:
                raise FsError("path component %r not found" % comp)
            cluster, is_root = hit["first_cluster"], False
        return cluster, is_root

    def list_all(self, start_path="/"):
        cluster, is_root = self.resolve(start_path)
        base = "/" + "/".join(c for c in (start_path or "/").split("/") if c not in ("", "."))
        out = []
        stats = {"dirs": 0, "files": 0, "deleted": 0, "bytes": 0, "truncated": False,
                 "dir_seen": set()}
        first = self._list_dir(cluster, is_root, base)
        stats["dirs"] += 1
        stats["dir_seen"].add(cluster)
        self._walk(first, base, 1, out, stats)
        return out, stats

    def _walk(self, entries, path, depth, out, stats):
        for ent in entries:
            out.append(ent)
            if ent["deleted"]:
                stats["deleted"] += 1
            elif ent["is_dir"]:
                stats["dirs"] += 1
            else:
                stats["files"] += 1
                stats["bytes"] += ent["size"]
            if len(out) > MAX_ENTRIES:
                if not stats["truncated"]:
                    self.ctx.warn("entry limit %d reached; listing truncated" % MAX_ENTRIES)
                stats["truncated"] = True
                return
            if ent["is_dir"] and not ent["deleted"]:
                if depth >= MAX_DIR_DEPTH:
                    self.ctx.warn("max depth %d reached at %s" % (MAX_DIR_DEPTH, ent["path"]))
                    continue
                key = ent["first_cluster"]
                if key in stats["dir_seen"]:
                    self.ctx.warn("directory alias/loop at %s (cluster %r)" % (ent["path"], key))
                    ent["loop"] = True
                    continue
                stats["dir_seen"].add(key)
                sub = self._list_dir(key, False, ent["path"], depth + 1)
                self._walk(sub, ent["path"], depth + 1, out, stats)

    # -- file bytes ---------------------------------------------------------
    def read_file(self, ent):
        size = ent["size"] or 0
        notes = []
        if ent["is_dir"]:
            return {"data": b"", "clamped": False, "reason": "is a directory",
                    "clusters": [], "complete": True}
        if size == 0:
            return {"data": b"", "clamped": False, "reason": "", "clusters": [],
                    "complete": True}
        need = (size + self.cluster_size - 1) // self.cluster_size
        if ent.get("no_fat_chain"):
            clusters = self.contiguous_clusters(ent["first_cluster"], need)
            complete = len(clusters) >= need
            ch_reason = "" if complete else "NoFatChain range truncated at cluster %d" % self.max_cluster
        else:
            ch = self.chain(ent["first_cluster"], need=need, what=ent["path"])
            clusters = ch["clusters"]
            complete = ch.get("complete", True)
            ch_reason = ch.get("reason", "")
        data = self.read_clusters(clusters, limit_bytes=MAX_FILE_BYTES)
        clamped = False
        notes = []
        eff = size
        abs_start = self.cluster_offset(clusters[0]) if clusters else None
        if abs_start is not None and abs_start + eff > self.img.size:
            eff = max(0, self.img.size - abs_start)
            clamped = True
            notes.append("size %d runs past the image end; clamped to %d bytes"
                         % (size, eff))
        if eff > MAX_FILE_BYTES:
            eff = MAX_FILE_BYTES
            clamped = True
            notes.append("in-memory cap %d bytes" % MAX_FILE_BYTES)
        if len(data) < eff:
            clamped = True
            notes.append("chain/EOF supplied %d of %d bytes%s"
                         % (len(data), eff,
                            " (%s)" % ch_reason if ch_reason else ""))
        data = data[:eff]
        return {"data": data, "clamped": clamped, "reason": "; ".join(notes),
                "clusters": clusters, "complete": complete, "chain_reason": ch_reason}


def open_volume(img, cand, ctx):
    """Instantiate the right volume class for a candidate partition."""
    fs = cand.get("fs")
    if fs is None:
        fs = detect_fs(img, cand["offset"], ctx)
        cand["fs"] = fs
    t = fs["type"]
    if t in ("FAT12", "FAT16", "FAT32"):
        vol = FatVolume(img, cand["offset"], fs["boot"], ctx)
        return vol, fs
    if t == "exFAT":
        vol = ExfatVolume(img, cand["offset"], fs["boot"], ctx)
        return vol, fs
    return None, fs


# ---------------------------------------------------------------------------
# path helpers (image data is untrusted)
# ---------------------------------------------------------------------------
BAD_CHARS = set('/\\\x00')


def safe_component(name, fallback="unnamed"):
    """Make one filesystem name safe to use as a single local path component."""
    s = str(name)
    s = "".join("_" if (c in BAD_CHARS or ord(c) < 32) else c for c in s)
    s = s.strip()
    if s in ("", ".", ".."):
        s = fallback
    if len(s.encode("utf-8", "replace")) > 200:
        s = s[:60] + "_" + hashlib.sha1(name.encode("utf-8", "replace")).hexdigest()[:12]
    return s


def join_path(parent, name):
    if not parent or parent == "/":
        return "/" + str(name)
    return parent.rstrip("/") + "/" + str(name)


def split_image_path(p):
    return [c for c in (p or "/").split("/") if c not in ("", ".")]


def glob_match(name, pattern):
    """Case-insensitive fnmatch on a single path component."""
    if not pattern:
        return True
    import fnmatch
    return fnmatch.fnmatchcase(name.lower(), pattern.lower())


# ---------------------------------------------------------------------------
# JPEG structure probe (independent of PIL)
# ---------------------------------------------------------------------------
SOF_MARKERS = (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)


def jpeg_probe(data):
    r = {"is_jpeg": False, "soi": False, "eoi": False, "segments": [], "width": None,
         "height": None, "sof": None, "exif_app1": False, "jfif": False,
         "components": None, "precision": None, "error": None}
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        r["error"] = "no SOI (FFD8)"
        return r
    r["soi"] = True
    r["is_jpeg"] = True
    if n >= 2 and data[-2] == 0xFF and data[-1] == 0xD9:
        r["eoi"] = True
    i = 2
    while i + 4 <= n:
        if data[i] != 0xFF:
            j = data.find(b"\xff", i + 1)
            if j < 0:
                break
            i = j
            continue
        m = data[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 2
            continue
        if m == 0xD9:
            r["eoi"] = True
            break
        seglen = (data[i + 2] << 8) | data[i + 3]
        if seglen < 2 or i + 2 + seglen > n:
            r["error"] = "segment 0x%02X length %d out of range at %d" % (m, seglen, i)
            break
        payload = data[i + 4:i + 2 + seglen]
        r["segments"].append("0x%02X" % m)
        if m == 0xE0 and payload[:5] == b"JFIF\x00":
            r["jfif"] = True
        if m == 0xE1 and payload[:6] == b"Exif\x00\x00":
            r["exif_app1"] = True
        if m in SOF_MARKERS:
            if len(payload) >= 6:
                r["precision"] = payload[0]
                r["height"] = (payload[1] << 8) | payload[2]
                r["width"] = (payload[3] << 8) | payload[4]
                r["components"] = payload[5]
                r["sof"] = "0x%02X" % m
            break
        if m == 0xDA:
            break
        i += 2 + seglen
    return r


EXIF_NAMES = {
    0x010E: "ImageDescription",
    0x010F: "Make",
    0x0110: "Model",
    0x0112: "Orientation",
    0x011A: "XResolution",
    0x011B: "YResolution",
    0x0131: "Software",
    0x0132: "DateTime",
    0x013B: "Artist",
    0x829A: "ExposureTime",
    0x829D: "FNumber",
    0x8827: "ISOSpeedRatings",
    0x9003: "DateTimeOriginal",
    0x920A: "FocalLength",
    0xA002: "PixelXDimension",
    0xA003: "PixelYDimension",
    0xA405: "FocalLengthIn35mmFilm",
    0xA434: "LensModel",
}


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def emit_layout_rows(ctx, layout, cands, selected, source, img):
    ctx.add("layout.mbr_present", layout.mbr["present"])
    ctx.add("layout.mbr_signature_55aa", layout.mbr["sig"])
    ctx.add("layout.mbr_sector0_all_zero", layout.mbr.get("all_zero"))
    if layout.mbr.get("reason"):
        ctx.add("layout.mbr_reason", layout.mbr["reason"])
    if layout.mbr["sig"]:
        ctx.add("mbr.disk_signature", "0x%08X" % (layout.mbr["disk_signature"] or 0))
        for p in layout.mbr["parts"]:
            i = p["index"]
            ctx.add("mbr.part%d.status" % i, "0x%02X" % p["status"])
            ctx.add("mbr.part%d.type" % i, "0x%02X" % p["type"])
            ctx.add("mbr.part%d.type_name" % i, p["type_name"])
            ctx.add("mbr.part%d.lba_start" % i, p["lba"])
            ctx.add("mbr.part%d.sectors" % i, p["sectors"])
            ctx.add("mbr.part%d.offset_bytes" % i, p["offset"])
            ctx.add("mbr.part%d.size_bytes" % i, p["size"])
    ctx.add("layout.gpt_present", layout.gpt.get("present", False))
    if layout.gpt.get("present"):
        for k in ("revision", "header_size", "header_crc32", "header_crc_ok",
                  "current_lba", "backup_lba", "first_usable_lba", "last_usable_lba",
                  "disk_guid", "entries_lba", "entry_count", "entry_size",
                  "entries_crc32", "entries_crc_ok", "used_count"):
            if k in layout.gpt:
                v = layout.gpt[k]
                if k in ("revision",) and isinstance(v, int):
                    v = "0x%08X" % v
                elif k in ("header_crc32", "entries_crc32") and isinstance(v, int):
                    v = "0x%08X" % v
                ctx.add("gpt." + k, v)
        for k in ("header_crc_calc",):
            if k in layout.gpt:
                ctx.add("gpt." + k, "0x%08X" % layout.gpt[k])
        for g in layout.gpt.get("parts", []):
            u = g["used_index"]
            ctx.add("gpt.part%d.type_guid" % u, g["type_guid"])
            if g["type_name"]:
                ctx.add("gpt.part%d.type_name" % u, g["type_name"])
            ctx.add("gpt.part%d.unique_guid" % u, g["unique_guid"])
            ctx.add("gpt.part%d.name" % u, g["name"] or "")
            ctx.add("gpt.part%d.first_lba" % u, g["first_lba"])
            ctx.add("gpt.part%d.last_lba" % u, g["last_lba"])
            ctx.add("gpt.part%d.offset_bytes" % u, g["offset"])
            ctx.add("gpt.part%d.size_bytes" % u, g["size"])
    else:
        if layout.gpt.get("reason"):
            ctx.add("gpt.reason", layout.gpt["reason"])
    ctx.add("layout.candidate_count", len(cands))
    for c in cands:
        ctx.add("part%d.source" % c["index"], c["source"])
        ctx.add("part%d.label" % c["index"], c.get("label") or "")
        ctx.add("part%d.offset_bytes" % c["index"], c["offset"])
        ctx.add("part%d.size_bytes" % c["index"], c["size"])
        if c.get("first_lba") is not None:
            ctx.add("part%d.first_lba" % c["index"], c["first_lba"])
            ctx.add("part%d.last_lba" % c["index"], c["last_lba"])
        fs = c.get("fs")
        if fs:
            fs_rows(ctx, "part%d.fs" % c["index"], fs)
    ctx.add("part.selected", selected["index"])
    ctx.add("part.selected_source", source)
    ctx.add("part.selected_offset_bytes", selected["offset"])
    ctx.add("fs.selected_index", selected["index"])


def cmd_info(opts, ctx, img):
    layout = Layout(img, ctx)
    cands = layout.candidates()
    # detect the FS of every candidate (needed for "per-partition FS type")
    for c in cands:
        c["fs"] = detect_fs(img, c["offset"], ctx)
    selected, source = choose_candidate(cands, opts.part, img, ctx)
    ctx.say("== image ==")
    ctx.say("  path      : %s" % img.path)
    ctx.say("  size      : %d bytes (%s)" % (img.size, human_size(img.size)))
    if img.allocated is not None:
        ctx.say("  allocated : %d bytes (sparse=%s)" % (img.allocated, img.allocated < img.size // 2))
    ctx.say("  open mode : %r (read-only)" % IMAGE_OPEN_MODE)
    ctx.say("")
    ctx.say("== MBR (LBA0) ==")
    if layout.mbr["sig"]:
        ctx.say("  signature 0x55AA at 510: yes   disk signature: 0x%08X"
                % (layout.mbr["disk_signature"] or 0))
        ctx.say("  idx  status type  type-name              lba_start      sectors      size")
        for p in layout.mbr["parts"]:
            ctx.say("  %-4d 0x%02X   0x%02X  %-22s %-14d %-12d %s"
                    % (p["index"], p["status"], p["type"], p["type_name"],
                       p["lba"], p["sectors"], human_size(p["size"])))
        if not layout.mbr["present"]:
            ctx.say("  NOTE: all four entries are empty -> this 0x55AA belongs to a")
            ctx.say("        filesystem boot sector at LBA0 (superfloppy), not an MBR")
    else:
        ctx.say("  no MBR: %s" % layout.mbr.get("reason"))
        if layout.mbr.get("all_zero"):
            ctx.say("  LBA0 is 512 zero bytes -> unformatted / no partition table")
    ctx.say("")
    if layout.gpt.get("present"):
        ctx.say("== GPT (LBA1) ==")
        for k in ("revision", "header_size", "header_crc32", "header_crc_ok",
                  "disk_guid", "entries_lba", "entry_count", "entry_size",
                  "entries_crc32", "entries_crc_ok", "used_count"):
            if k in layout.gpt:
                v = layout.gpt[k]
                if k in ("header_crc32", "entries_crc32") and isinstance(v, int):
                    v = "0x%08X" % v
                if k == "revision" and isinstance(v, int):
                    v = "0x%08X" % v
                ctx.say("  %-16s %s" % (k, v))
        for g in layout.gpt.get("parts", []):
            ctx.say("  [%d] %-36s %-20s lba %d..%d  %s"
                    % (g["used_index"], g["type_guid"], g["name"] or "-",
                       g["first_lba"], g["last_lba"], human_size(g["size"])))
        ctx.say("")
    else:
        ctx.say("== GPT ==")
        ctx.say("  not present: %s" % layout.gpt.get("reason", "no 0xEE MBR entry"))
        ctx.say("")
    ctx.say("== partitions / filesystems ==")
    for c in cands:
        fs = c["fs"]
        ctx.say("  part %d (%s, offset %d): %s%s"
                % (c["index"], c["source"], c["offset"], fs["type"],
                   (" - " + fs["reason"]) if fs.get("reason") else ""))
    if selected is not None:
        if not selected.get("fs"):
            selected["fs"] = detect_fs(img, selected["offset"], ctx)
        ctx.say("  selected: part %d via %s" % (selected["index"], source))
        boot = selected["fs"]["boot"]
        ctx.say("")
        ctx.say("== boot sector of part %d (offset %d, %d bytes) =="
                % (selected["index"], selected["offset"], len(boot)))
        if boot == b"\x00" * len(boot) and boot:
            ctx.say("  (all %d bytes are zero)" % len(boot))
        else:
            ctx.say(hexdump(boot, base=0))
        # geometry of the selected volume, if we can build it
        vol = None
        try:
            vol, _ = open_volume(img, selected, ctx)
        except FsError as e:
            ctx.error("cannot parse selected filesystem: %s" % e)
        if vol is not None:
            if hasattr(vol, "prescan"):
                vol.prescan()       # exFAT: read bitmap / up-case / label entries
            ctx.say("")
            ctx.say("== selected filesystem ==")
            ctx.say("  type %s at offset %d" % (vol.kind, vol.base))
            vol.geometry_rows(ctx, "fs")
            # copy a few to human output
            for k in ("bytes_per_sector", "sectors_per_cluster", "cluster_size",
                      "cluster_count", "root_cluster", "fat_count", "fat_size_sectors",
                      "allocation_bitmap_free_clusters", "upcase_table_bytes",
                      "boot_checksum_ok", "label"):
                for kk, vv in ctx.rows:
                    if kk == "fs." + k:
                        ctx.say("  %-20s %s" % (k, vv))
                        break
            ctx.add("fs.geometry_parsed", True)
        else:
            ctx.add("fs.geometry_parsed", False)
    # emit rows
    emit_layout_rows(ctx, layout, cands, selected if selected else cands[0], source, img)
    img.clamp_rows(ctx)
    unformatted = not any(c["fs"]["type"] != "NONE" for c in cands)
    ctx.add("fs.type", selected["fs"]["type"] if selected else "NONE")
    ctx.add("fs.offset", selected["offset"] if selected else 0)
    if unformatted:
        ctx.add("fs.unformatted", True)
        ctx.say("")
        ctx.say("** no filesystem / unformatted **  (no partition carries a FAT/exFAT boot sector)")
        return EXIT_OK, "UNFORMATTED"
    return EXIT_OK, "OK"


def choose_candidate(cands, part_override, img, ctx):
    if part_override is None:
        for c in cands:
            fs = c.get("fs") or detect_fs(img, c["offset"], ctx)
            if fs["type"] != "NONE":
                return c, "auto"
        return (cands[0] if cands else None), "auto-first"
    if part_override == 0:
        for c in cands:
            if c["index"] == 0:
                return c, "--part"
        # whole image has no partition entry: build one and detect the FS at 0
        cand = {"index": 0, "source": "whole", "offset": 0, "size": img.size,
                "label": "whole image"}
        cand["fs"] = detect_fs(img, 0, ctx)
        return cand, "--part"
    for c in cands:
        if c["index"] == part_override:
            return c, "--part"
    ctx.warn("--part %d does not exist (candidates: %s); falling back to part %d"
             % (part_override, [c["index"] for c in cands],
                cands[0]["index"] if cands else 0))
    return (cands[0] if cands else None), "--part(fallback)"


def human_size(n):
    if n is None:
        return "n/a"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    f = float(n)
    for u in units:
        if f < 1024 or u == units[-1]:
            return ("%d %s" % (n, u)) if u == "B" else ("%.2f %s" % (f, u))
        f /= 1024.0
    return "%d B" % n


def entry_rows(ctx, ent, prefix="file"):
    ctx.add(prefix + ".path", ent["path"])
    ctx.add(prefix + ".name", ent["name"])
    if ent.get("short_name"):
        ctx.add(prefix + ".short_name", ent["short_name"])
    ctx.add(prefix + ".is_dir", bool(ent["is_dir"]))
    ctx.add(prefix + ".deleted", bool(ent["deleted"]))
    if not ent["is_dir"]:
        ctx.add(prefix + ".size", ent["size"])
        ctx.add(prefix + ".size_raw", ent.get("size_raw"))
    ctx.add(prefix + ".first_cluster", ent["first_cluster"])
    ctx.add(prefix + ".attr", "0x%02X" % (ent.get("attr") or 0))
    ctx.add(prefix + ".lfn", bool(ent.get("lfn")))
    ctx.add(prefix + ".lfn_checksum", ent.get("lfn_checksum", "n/a"))
    if ent.get("name_hash"):
        ctx.add(prefix + ".name_hash", ent["name_hash"])
    if ent["fs"] == "exFAT":
        ctx.add(prefix + ".no_fat_chain", bool(ent.get("no_fat_chain")))
        ctx.add(prefix + ".valid_data_length", ent.get("valid_data_length"))
    ctx.add(prefix + ".mtime", ent.get("mtime"))
    ctx.add(prefix + ".ctime", ent.get("ctime"))
    ctx.add(prefix + ".atime", ent.get("atime"))
    if ent.get("loop"):
        ctx.add(prefix + ".loop", True)


def ls_say(ctx, ent):
    kind = "d" if ent["is_dir"] else ("D" if ent["deleted"] else "-")
    size = "%-12s" % (ent["size"] if not ent["is_dir"] else "<dir>")
    ts = ent.get("mtime") or "-"
    ctx.say("%s %-12s clus %-10s %-19s %s%s"
            % (kind, size, ent["first_cluster"], ts, ent["path"],
               "  [deleted]" if ent["deleted"] else ""))


def cmd_ls(opts, ctx, img):
    layout = Layout(img, ctx)
    cands = layout.candidates()
    for c in cands:
        c["fs"] = detect_fs(img, c["offset"], ctx)
    selected, source = choose_candidate(cands, opts.part, img, ctx)
    ctx.add("fs.selected_index", selected["index"])
    ctx.add("fs.type", selected["fs"]["type"])
    ctx.add("fs.offset", selected["offset"])
    if selected["fs"]["type"] == "NONE":
        ctx.say("no filesystem / unformatted at offset %d (%s)"
                % (selected["offset"], selected["fs"].get("reason")))
        ctx.add("ls.count", 0)
        ctx.add("ls.files", 0)
        ctx.add("ls.dirs", 0)
        img.clamp_rows(ctx)
        return EXIT_OK, "UNFORMATTED"
    try:
        vol, _ = open_volume(img, selected, ctx)
    except FsError as e:
        ctx.error("filesystem parse failed: %s" % e)
        ctx.add("ls.count", 0)
        img.clamp_rows(ctx)
        return EXIT_INTERNAL, "FS_PARSE_ERROR"
    if vol is None:
        ctx.error("unsupported filesystem %s" % selected["fs"]["type"])
        ctx.add("ls.count", 0)
        img.clamp_rows(ctx)
        return EXIT_INTERNAL, "UNSUPPORTED_FS"
    ctx.say("== %s at offset %d ==" % (vol.kind, vol.base))
    try:
        entries, stats = vol.list_all(opts.path)
    except FsError as e:
        ctx.error("listing failed: %s" % e)
        ctx.add("ls.count", 0)
        img.clamp_rows(ctx)
        return EXIT_INTERNAL, "PATH_ERROR"
    if getattr(vol, "volume_label", None):
        ctx.say("  volume label: %s" % vol.volume_label)
        ctx.add("fs.label", vol.volume_label)
    if getattr(vol, "upcase", None) is not None:
        ctx.add("fs.upcase_table_checksum_ok", getattr(vol.upcase, "checksum_ok", None))
    ctx.say("")
    for ent in entries:
        ls_say(ctx, ent)
        entry_rows(ctx, ent, "file")
    ctx.say("")
    ctx.say("  %d entries: %d file(s), %d dir(s), %d byte(s), %d deleted"
            % (len(entries), stats["files"], stats["dirs"], stats["bytes"], stats["deleted"]))
    ctx.add("ls.count", len(entries))
    ctx.add("ls.files", stats["files"])
    ctx.add("ls.dirs", stats["dirs"])
    ctx.add("ls.deleted", stats["deleted"])
    ctx.add("ls.total_bytes", stats["bytes"])
    ctx.add("ls.truncated", bool(stats["truncated"]))
    ctx.add("ls.path", opts.path)
    img.clamp_rows(ctx)
    return EXIT_OK, "OK"


def select_entries(entries, path, pattern, include_deleted=False):
    want = split_image_path(path)
    out = []
    for ent in entries:
        if ent["is_dir"]:
            continue
        if ent["deleted"] and not include_deleted:
            continue
        comps = split_image_path(ent["path"])
        if want and [c.lower() for c in comps[:len(want)]] != [c.lower() for c in want]:
            continue
        if not glob_match(comps[-1] if comps else ent["name"], pattern):
            continue
        out.append(ent)
    return out


def refuse_if_image(target, img, ctx, what):
    """Refuse to write to the image itself (belt and braces on the read-only rule)."""
    try:
        if os.path.exists(target) and os.path.samefile(target, img.path):
            ctx.error("%s path %r is the image itself - refused" % (what, target))
            return False
    except OSError:
        pass
    return True


def cmd_get(opts, ctx, img):
    layout = Layout(img, ctx)
    cands = layout.candidates()
    for c in cands:
        c["fs"] = detect_fs(img, c["offset"], ctx)
    selected, source = choose_candidate(cands, opts.part, img, ctx)
    ctx.add("fs.selected_index", selected["index"])
    ctx.add("fs.type", selected["fs"]["type"])
    ctx.add("get.dest", opts.dest)
    ctx.add("get.path", opts.path)
    ctx.add("get.glob", opts.glob or "")
    if selected["fs"]["type"] == "NONE":
        ctx.say("no filesystem / unformatted at offset %d (%s) -> nothing to extract"
                % (selected["offset"], selected["fs"].get("reason")))
        ctx.add("get.matched", 0)
        ctx.add("get.written", 0)
        ctx.add("get.bytes", 0)
        img.clamp_rows(ctx)
        return EXIT_OK, "UNFORMATTED"
    try:
        vol, _ = open_volume(img, selected, ctx)
        entries, stats = vol.list_all(opts.path)
    except FsError as e:
        ctx.error("cannot read filesystem: %s" % e)
        ctx.add("get.written", 0)
        img.clamp_rows(ctx)
        return EXIT_INTERNAL, "FS_PARSE_ERROR"
    targets = select_entries(entries, opts.path, opts.glob, opts.include_deleted)
    ctx.add("get.matched", len(targets))
    written = 0
    total = 0
    for ent in targets:
        res = vol.read_file(ent)
        data = res["data"]
        comps = [safe_component(c) for c in split_image_path(ent["path"])]
        dest = os.path.join(opts.dest, *comps) if comps else os.path.join(opts.dest, "unnamed")
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if not refuse_if_image(dest, img, ctx, "--dest"):
                break
            with open(dest, "wb") as fh:      # output file, never the image
                fh.write(data)
        except OSError as e:
            ctx.error("cannot write %s: %s" % (dest, e))
            continue
        sha = hashlib.sha256(data).hexdigest()
        written += 1
        total += len(data)
        ctx.say("%-60s %10d B  clamped=%-3s sha256=%s"
                % (ent["path"], len(data), "yes" if res["clamped"] else "no", sha))
        if res["reason"]:
            ctx.say("    clamp/chain note: %s" % res["reason"])
        ctx.add("file.path", ent["path"])
        ctx.add("file.dest", os.path.abspath(dest))
        ctx.add("file.size", ent["size"])
        ctx.add("file.read_bytes", len(data))
        ctx.add("file.clamped", bool(res["clamped"]))
        ctx.add("file.clamp_reason", res["reason"] or "")
        ctx.add("file.sha256", sha)
        ctx.add("file.first_cluster", ent["first_cluster"])
        ctx.add("file.cluster_count", len(res["clusters"]))
        ctx.add("file.chain_complete", bool(res.get("complete", True)))
        if ent["deleted"]:
            ctx.add("file.deleted", True)
    ctx.say("")
    ctx.say("  %d file(s) written, %d byte(s), dest=%s" % (written, total, opts.dest))
    ctx.add("get.written", written)
    ctx.add("get.bytes", total)
    img.clamp_rows(ctx)
    return EXIT_OK, "OK"


def cmd_verify(opts, ctx, img):
    try:
        from PIL import Image       # noqa: F401  (import here so `info` works without PIL)
        pil_ok = True
        pil_err = ""
    except Exception as e:          # pragma: no cover
        pil_ok = False
        pil_err = str(e)
    ctx.add("pil.available", pil_ok)
    if not pil_ok:
        ctx.add("pil.error", pil_err)
    layout = Layout(img, ctx)
    cands = layout.candidates()
    for c in cands:
        c["fs"] = detect_fs(img, c["offset"], ctx)
    selected, source = choose_candidate(cands, opts.part, img, ctx)
    ctx.add("fs.selected_index", selected["index"])
    ctx.add("fs.type", selected["fs"]["type"])
    report = {"tool": "cfread.py", "version": VERSION, "image": img.path,
              "image_size": img.size, "fs_type": selected["fs"]["type"],
              "fs_offset": selected["offset"], "files": []}
    if selected["fs"]["type"] == "NONE":
        ctx.say("no filesystem / unformatted at offset %d (%s) -> no images"
                % (selected["offset"], selected["fs"].get("reason")))
        ctx.add("verify.jpgs_found", 0)
        ctx.add("verify.ok", 0)
        report["status"] = "UNFORMATTED"
        if opts.json_out:
            write_json(opts.json_out, report, ctx, img)
        img.clamp_rows(ctx)
        return EXIT_OK, "UNFORMATTED"
    try:
        vol, _ = open_volume(img, selected, ctx)
        entries, stats = vol.list_all(opts.path)
    except FsError as e:
        ctx.error("cannot read filesystem: %s" % e)
        ctx.add("verify.jpgs_found", 0)
        ctx.add("verify.ok", 0)
        report["status"] = "FS_PARSE_ERROR"
        if opts.json_out:
            write_json(opts.json_out, report, ctx, img)
        img.clamp_rows(ctx)
        return EXIT_INTERNAL, "FS_PARSE_ERROR"
    targets = [e for e in entries
               if not e["is_dir"] and not e["deleted"]
               and os.path.splitext(e["name"])[1].lower() in IMAGE_EXTS_JPG]
    ctx.add("verify.jpgs_found", len(targets))
    ctx.say("== %d JPEG candidate(s) under %s ==" % (len(targets), opts.path))
    n_ok = 0
    n_bad = 0
    for ent in targets:
        res = vol.read_file(ent)
        data = res["data"]
        sha = hashlib.sha256(data).hexdigest()
        probe = jpeg_probe(data)
        item = {"path": ent["path"], "size": ent["size"], "read_bytes": len(data),
                "sha256": sha, "clamped": res["clamped"], "cluster_count": len(res["clusters"]),
                "soi": probe["soi"], "eoi": probe["eoi"],
                "probe_width": probe["width"], "probe_height": probe["height"],
                "probe_sof": probe["sof"], "exif_app1": probe["exif_app1"], "ok": False}
        ctx.add("jpg.path", ent["path"])
        ctx.add("jpg.size", ent["size"])
        ctx.add("jpg.read_bytes", len(data))
        ctx.add("jpg.sha256", sha)
        ctx.add("jpg.clamped", bool(res["clamped"]))
        if res["reason"]:
            ctx.add("jpg.clamp_reason", res["reason"])
        ctx.add("jpg.probe_soi", probe["soi"])
        ctx.add("jpg.probe_eoi", probe["eoi"])
        ctx.add("jpg.probe_sof", probe["sof"])
        ctx.add("jpg.probe_width", probe["width"])
        ctx.add("jpg.probe_height", probe["height"])
        ctx.add("jpg.probe_components", probe["components"])
        ctx.add("jpg.exif_app1", probe["exif_app1"])
        if probe["error"]:
            ctx.add("jpg.probe_error", probe["error"])
        ok = True
        decode_error = None
        if not probe["is_jpeg"]:
            ok = False
            ctx.warn("%s: not a JPEG (no SOI)" % ent["path"])
        if pil_ok:
            try:
                im = Image.open(io.BytesIO(data))
                im.load()                     # force a real decode
                item.update({"format": im.format, "mode": im.mode,
                             "width": im.size[0], "height": im.size[1]})
                ctx.add("jpg.format", im.format)
                ctx.add("jpg.mode", im.mode)
                ctx.add("jpg.width", im.size[0])
                ctx.add("jpg.height", im.size[1])
                if probe["width"] is not None:
                    consistent = (probe["width"] == im.size[0] and probe["height"] == im.size[1])
                    ctx.add("jpg.dims_consistent", consistent)
                    item["dims_consistent"] = consistent
                exif = None
                try:
                    exif = im.getexif()
                except Exception as e:
                    ctx.warn("%s: EXIF unreadable: %s" % (ent["path"], e))
                tags = {}
                if exif is not None:
                    try:
                        for k, v in exif.items():
                            tags[k] = v
                    except Exception as e:
                        ctx.warn("%s: EXIF IFD0 iteration failed: %s" % (ent["path"], e))
                    try:
                        for k, v in exif.get_ifd(0x8769).items():
                            tags.setdefault(k, v)
                    except Exception:
                        pass
                named = {}
                for k, v in tags.items():
                    nm = EXIF_NAMES.get(k)
                    if nm and not isinstance(v, bytes):
                        named[nm] = v
                ctx.add("jpg.exif_present", bool(named))
                ctx.add("jpg.exif_tags", len(tags))
                for nm in ("Make", "Model", "DateTime", "DateTimeOriginal", "Software",
                           "LensModel", "ExposureTime", "FNumber", "ISOSpeedRatings",
                           "Orientation", "PixelXDimension", "PixelYDimension"):
                    if nm in named:
                        ctx.add("jpg.exif_" + nm.lower(), named[nm])
                item["exif"] = {k: (v if not isinstance(v, bytes) else v.hex())
                                for k, v in named.items()}
                item["exif_tag_count"] = len(tags)
                # cheap "is this a real photo or a solid colour" heuristic
                try:
                    small = im.convert("RGB").resize((64, 64))
                    colors = small.getcolors(maxcolors=64 * 64)
                    ncol = len(colors) if colors else 64 * 64
                    ext = small.getextrema()
                    uniform = any(lo == hi for lo, hi in ext)
                    item["unique_colors_64x64"] = ncol
                    item["uniform"] = bool(uniform)
                    ctx.add("jpg.unique_colors_64x64", ncol)
                    ctx.add("jpg.uniform_heuristic", bool(uniform))
                except Exception as e:
                    ctx.warn("%s: pixel stats failed: %s" % (ent["path"], e))
            except Exception as e:
                ok = False
                decode_error = str(e)
                ctx.add("jpg.pil_error", str(e))
                ctx.warn("%s: PIL could not decode: %s" % (ent["path"], e))
        else:
            ok = ok and probe["is_jpeg"] and probe["eoi"]
            item["format"] = "JPEG(structural only)"
        if ok:
            n_ok += 1
            ctx.add("jpg.ok", True)
        else:
            n_bad += 1
            ctx.add("jpg.ok", False)
        item["ok"] = ok
        if not ok:
            item["error"] = probe["error"] or decode_error or "JPEG validation failed"
        report["files"].append(item)
    ctx.say("")
    ctx.say("  decoded ok: %d   failed: %d" % (n_ok, n_bad))
    ctx.add("verify.ok", n_ok)
    ctx.add("verify.failed", n_bad)
    report["jpgs_found"] = len(targets)
    report["ok"] = n_ok
    report["failed"] = n_bad
    report["status"] = "OK"
    wrote_json = True
    if opts.json_out:
        wrote_json = write_json(opts.json_out, report, ctx, img)
    img.clamp_rows(ctx)
    if not wrote_json:
        return EXIT_INTERNAL, "OUTPUT_REFUSED"
    if n_bad:
        return EXIT_VERIFY, "VERIFY_FAILED"
    if not targets:
        return EXIT_OK, "NO_JPG"
    return EXIT_OK, "OK"


def json_exif_value(value):
    """Encode values outside JSON's native types without rounding EXIF ratios."""
    if isinstance(value, Rational):
        return "%s/%s" % (value.numerator, value.denominator)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    raise TypeError("Object of type %s is not JSON serializable" % type(value).__name__)


def write_json(path, obj, ctx, img):
    """Write the JSON report.  `img` is required so the image can never be the target.

    Returns True when the report was written, False when it was refused/failed.
    """
    try:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        if not refuse_if_image(path, img, ctx, "--json"):
            return False
        with open(path, "w", encoding="utf-8") as fh:   # report output, not the image
            json.dump(obj, fh, indent=2, ensure_ascii=False, default=json_exif_value)
            fh.write("\n")
        ctx.add("verify.json_path", os.path.abspath(path))
        return True
    except OSError as e:
        ctx.error("cannot write json %s: %s" % (path, e))
        return False


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(
        prog="cfread.py", description="Read-only CFexpress raw image parser "
        "(MBR/GPT + FAT12/16/32 + exFAT). Nothing is ever mounted or written to the image.")
    p.add_argument("--version", action="version", version="cfread.py %s" % VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--part", type=int, default=None,
                        help="partition index: 0=whole image, N=1-based MBR/GPT entry "
                             "(default: first partition carrying a known filesystem)")

    s = sub.add_parser("info", parents=[common], help="partition table + FS type + boot hexdump")
    s.add_argument("image")

    s = sub.add_parser("ls", parents=[common], help="recursive listing")
    s.add_argument("image")
    s.add_argument("--path", default="/", help="starting path inside the filesystem (default /)")

    s = sub.add_parser("get", parents=[common], help="extract files and print sha256")
    s.add_argument("image")
    s.add_argument("--dest", required=True, help="output directory")
    s.add_argument("--path", default="/", help="starting path inside the filesystem (default /)")
    s.add_argument("--glob", default=None, help="case-insensitive filename pattern, e.g. '*.JPG'")
    s.add_argument("--include-deleted", action="store_true",
                   help="also extract entries whose directory record is deleted (0xE5)")

    s = sub.add_parser("verify", parents=[common], help="decode every JPEG and report EXIF")
    s.add_argument("image")
    s.add_argument("--path", default="/", help="starting path inside the filesystem (default /)")
    s.add_argument("--json", dest="json_out", default=None, help="write a JSON summary here")
    return p


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    opts = parser.parse_args(argv)
    ctx = Ctx()
    try:
        img = ImageReader(opts.image)
    except OSError as e:
        ctx.error("cannot open image %r: %s" % (opts.image, e))
        ctx.emit("IMAGE_ERROR")
        return EXIT_IMAGE
    status = "OK"
    code = EXIT_OK
    try:
        with img:
            if opts.cmd == "info":
                code, status = cmd_info(opts, ctx, img)
            elif opts.cmd == "ls":
                code, status = cmd_ls(opts, ctx, img)
            elif opts.cmd == "get":
                code, status = cmd_get(opts, ctx, img)
            elif opts.cmd == "verify":
                code, status = cmd_verify(opts, ctx, img)
            else:  # pragma: no cover
                ctx.error("unknown command %r" % opts.cmd)
                code, status = EXIT_USAGE, "USAGE"
    except FsError as e:
        ctx.error(str(e))
        code, status = EXIT_INTERNAL, "FS_ERROR"
    except Exception as e:      # never crash with a bare traceback
        import traceback
        ctx.error("unexpected failure: %s: %s" % (type(e).__name__, e))
        if not ctx.quiet:
            traceback.print_exc()
        code, status = EXIT_INTERNAL, "INTERNAL_ERROR"
    ctx.add("cfread.version", VERSION)
    ctx.add("cfread.command", opts.cmd)
    ctx.emit(status)
    return code


if __name__ == "__main__":
    sys.exit(main())
