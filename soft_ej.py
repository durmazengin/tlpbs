#!/usr/bin/env python3
"""Soft electronic journal for the T300 ZSearch / RcptSearch study.

The file image is an experiment layout, not a device ABI image. time_t width
and RcptSearch padding differ by toolchain. What is preserved is the access
pattern in ecr/Midd/MiddECR/src/middEJManager.c:

  - ZSearch is a dense directory addressed by (zNo - firstZ)
  - each receipt ends with a trailer; the previous trailer is rcptLineCnt back
  - the append frontier is the first line that is still erased (0xFFFF)

Reads are counted. Erased lines past the written prefix are not stored; a
read of them still counts, which is what the frontier search does on device.

Run from this directory:

    python soft_ej.py
"""

from __future__ import annotations

import struct
import sys
from dataclasses import dataclass
from pathlib import Path

MAGIC = b"SEJ1"
VERSION = 1
LINE_LEN = 48
SYNC_TRAILER = 0xA1B2
SYNC_PREFIX = 0xC3D4
SYNC_BODY = 0x0000
SYNC_ERASED = 0xFFFF
Z_EMPTY = 0xFFFFFFFF
TYPE_Z = 0
TYPE_SALE = 1
TYPE_INFO = 3
GAP = 100_000  # EJ_LINE_SEARCH_GAP

HEADER = struct.Struct("<4sIIIIIIII")  # magic, ver, line, zcap, lcap, first_z, zcount, used, reserved
ZREC = struct.Struct("<IIII")  # z_no, z_date, last_sale_line, rcpt_line
TRAILER = struct.Struct("<HHBBHII")  # sync, cnt, type, fiscal, z, date, rcpt
PREFIX = struct.Struct("<HHI")  # sync, nlines, key


@dataclass
class Receipt:
    z: int
    rcpt: int
    typ: int
    date: int
    start: int
    trailer: int
    nlines: int


@dataclass(frozen=True)
class Cost:
    lines: int
    z: int

    @property
    def total(self) -> int:
        return self.lines + self.z


class Probes:
    def __init__(self) -> None:
        self.lines = 0
        self.z = 0

    def reset(self) -> None:
        self.lines = 0
        self.z = 0

    def snap(self) -> Cost:
        return Cost(self.lines, self.z)


class FormatError(Exception):
    pass


class Journal:
    """In-memory soft EJ. Logical capacity may exceed the stored prefix."""

    def __init__(self, z_cap: int, line_cap: int) -> None:
        self.z_cap = z_cap
        self.line_cap = line_cap
        self.first_z = 0
        self.z_count = 0
        self.used = 0
        self.zrecs = bytearray(b"\xff" * (z_cap * ZREC.size))
        self.lines = bytearray()
        self.receipts: list[Receipt] = []
        self.probes = Probes()

    def peek_line(self, index: int) -> bytes:
        if index < 0 or index >= self.line_cap:
            raise FormatError(f"line {index} outside 0..{self.line_cap - 1}")
        if index >= self.used:
            return bytes([0xFF]) * LINE_LEN
        off = index * LINE_LEN
        return bytes(self.lines[off : off + LINE_LEN])

    def read_line(self, index: int) -> bytes:
        self.probes.lines += 1
        return self.peek_line(index)

    def peek_z(self, slot: int) -> tuple[int, int, int, int] | None:
        if slot < 0 or slot >= self.z_cap:
            raise FormatError(f"z slot {slot} outside directory")
        rec = ZREC.unpack_from(self.zrecs, slot * ZREC.size)
        if rec[0] == Z_EMPTY:
            return None
        return rec

    def read_z(self, slot: int) -> tuple[int, int, int, int] | None:
        self.probes.z += 1
        return self.peek_z(slot)

    def _append_raw(self, line: bytes) -> int:
        if len(line) != LINE_LEN:
            raise FormatError("line width")
        if self.used >= self.line_cap:
            raise FormatError("journal full")
        self.lines.extend(line)
        idx = self.used
        self.used += 1
        return idx

    def append_receipt(self, z: int, rcpt: int, typ: int, date: int, nlines: int) -> Receipt:
        if nlines < 2:
            raise FormatError("a receipt needs a body line and a trailer")
        start = self.used
        body = bytearray(LINE_LEN)
        TRAILER.pack_into(body, 0, SYNC_BODY, 0, 0, 0, 0, 0, 0)
        body[16:20] = b"BODY"
        for _ in range(nlines - 1):
            self._append_raw(bytes(body))
        trailer = bytearray(LINE_LEN)
        TRAILER.pack_into(trailer, 0, SYNC_TRAILER, nlines, typ, 1, z, date, rcpt)
        tline = self._append_raw(bytes(trailer))
        rec = Receipt(z, rcpt, typ, date, start, tline, nlines)
        self.receipts.append(rec)
        return rec

    def append_rock(self, span: int, local: int, key: int, nlines: int) -> Receipt:
        """One rock: a size prefix, a body, then the same trailer as a receipt.

        The prefix is the forward-walk baseline. The trailer is the end mark.
        ``key`` is the global key. ``local`` restarts at each span.
        """

        if nlines < 2 or nlines > 255:
            raise FormatError("rock length")
        start = self.used
        prefix = bytearray(LINE_LEN)
        PREFIX.pack_into(prefix, 0, SYNC_PREFIX, nlines, key)
        self._append_raw(bytes(prefix))
        body = bytearray(LINE_LEN)
        TRAILER.pack_into(body, 0, SYNC_BODY, 0, 0, 0, 0, 0, 0)
        body[16:20] = b"ROCK"
        for _ in range(nlines - 2):
            self._append_raw(bytes(body))
        trailer = bytearray(LINE_LEN)
        TRAILER.pack_into(trailer, 0, SYNC_TRAILER, nlines, TYPE_SALE, 1, span, key, local)
        tline = self._append_raw(bytes(trailer))
        rec = Receipt(span, local, TYPE_SALE, key, start, tline, nlines)
        self.receipts.append(rec)
        return rec

    def write_z(self, z: int, date: int, last_sale_line: int, rcpt_line: int) -> None:
        if self.first_z == 0:
            self.first_z = z
        slot = z - self.first_z
        if slot != self.z_count:
            raise FormatError("Z directory is dense and append-only")
        if slot >= self.z_cap:
            raise FormatError("Z directory full")
        ZREC.pack_into(self.zrecs, slot * ZREC.size, z, date, last_sale_line, rcpt_line)
        self.z_count += 1

    def save(self, path: Path) -> None:
        blob = bytearray(HEADER.size)
        HEADER.pack_into(
            blob, 0, MAGIC, VERSION, LINE_LEN, self.z_cap, self.line_cap,
            self.first_z, self.z_count, self.used, 0,
        )
        # Store only the live Z prefix. Empty tail is erased on load.
        blob += self.zrecs[: self.z_count * ZREC.size]
        blob += self.lines
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob)

    @staticmethod
    def load(path: Path) -> "Journal":
        raw = path.read_bytes()
        if len(raw) < HEADER.size:
            raise FormatError("short header")
        magic, ver, line, z_cap, line_cap, first_z, z_count, used, _ = HEADER.unpack_from(raw, 0)
        if magic != MAGIC or ver != VERSION or line != LINE_LEN:
            raise FormatError("not an SEJ1 journal")
        z_bytes = z_count * ZREC.size
        line_bytes = used * LINE_LEN
        need = HEADER.size + z_bytes + line_bytes
        if len(raw) != need:
            raise FormatError(f"length {len(raw)} != {need}")
        j = Journal(z_cap, line_cap)
        j.first_z = first_z
        j.z_count = z_count
        j.used = used
        j.zrecs[:z_bytes] = raw[HEADER.size : HEADER.size + z_bytes]
        j.lines = bytearray(raw[HEADER.size + z_bytes :])
        j.receipts = j._reparse()
        return j

    def _reparse(self) -> list[Receipt]:
        found: list[Receipt] = []
        i = 0
        while i < self.used:
            sync, cnt, typ, _fiscal, z, date, rcpt = TRAILER.unpack_from(self.peek_line(i), 0)
            if sync == SYNC_TRAILER:
                if cnt < 2 or i + 1 < cnt:
                    raise FormatError(f"bad trailer at {i}")
                found.append(Receipt(z, rcpt, typ, date, i - (cnt - 1), i, cnt))
            i += 1
        return found

    def assert_skip_chain(self) -> None:
        if self.used == 0:
            return
        line = self.used - 1
        seen = 0
        while True:
            sync, cnt, typ, _f, z, date, rcpt = TRAILER.unpack_from(self.peek_line(line), 0)
            if sync != SYNC_TRAILER:
                raise FormatError(f"skip chain left the trailers at {line}")
            seen += 1
            if line < cnt:
                break
            line -= cnt
            if line < 0:
                break
        if seen != len(self.receipts):
            raise FormatError(f"chain saw {seen} trailers, generator has {len(self.receipts)}")


def parse_trailer(line: bytes) -> tuple[int, int, int, int, int, int] | None:
    sync, cnt, typ, _fiscal, z, date, rcpt = TRAILER.unpack_from(line, 0)
    if sync == SYNC_ERASED:
        return None
    if sync != SYNC_TRAILER:
        return None
    return cnt, typ, z, date, rcpt, sync


def build_days(
    days: int,
    sales_per_day: int,
    sale_lines,
    z_lines: int,
    open_sales: int = 0,
    info_before_z: bool = False,
    line_cap: int | None = None,
    z_cap: int = 4000,
) -> Journal:
    """sale_lines is an int or a function (day, rcpt) -> nlines."""

    def nlines(day: int, rcpt: int) -> int:
        if callable(sale_lines):
            return sale_lines(day, rcpt)
        return sale_lines

    # Upper bound used only to size the logical medium.
    guess = days * (sales_per_day * 64 + z_lines + 8) + open_sales * 64 + 8
    cap = line_cap if line_cap is not None else max(guess, 16)
    j = Journal(z_cap, cap)
    for day in range(1, days + 1):
        base = day * 100_000
        last_sale = 0
        for s in range(1, sales_per_day + 1):
            rec = j.append_receipt(day, s, TYPE_SALE, base + s * 10, nlines(day, s))
            last_sale = rec.trailer
        if info_before_z and sales_per_day > 0:
            j.append_receipt(day, sales_per_day + 1, TYPE_INFO, base + 50_000, 4)
        zrec = j.append_receipt(day, 0, TYPE_Z, base + 90_000, z_lines)
        j.write_z(day, zrec.date, last_sale if sales_per_day else Z_EMPTY, zrec.trailer)
    open_z = days + 1
    for s in range(1, open_sales + 1):
        j.append_receipt(open_z, s, TYPE_SALE, open_z * 100_000 + s * 10, nlines(open_z, s))
    if j.used > j.line_cap:
        raise FormatError("internal cap")
    j.assert_skip_chain()
    return j


def _trailer_at(j: Journal, line: int) -> tuple[int, int, int, int, int] | None:
    """Return (line, cnt, typ, z, date, rcpt) aligned onto a trailer, or None.

    Alignment scans forward, because the trailer sits on the last line of the
    receipt. Scanning backward would land on the previous receipt.
    """

    raw = j.read_line(line)
    parsed = parse_trailer(raw)
    if parsed is not None:
        cnt, typ, z, date, rcpt, _s = parsed
        return line, cnt, typ, z, date, rcpt
    # Body or unexpected. Caller does the forward scan.
    return None


def align_forward(j: Journal, line: int, hi: int) -> tuple[int, int, int, int, int, int] | None:
    p = line
    while p <= hi:
        got = _trailer_at(j, p)
        if got is not None:
            return got
        p += 1
        # A receipt is at most 255 lines, so the trailer is at most 254 lines ahead.
        if p - line > 255:
            break
    return None


def find_receipt(j: Journal, rcpt_no: int, line: int, go_start: bool) -> int | None:
    """Intended middEJSearch walk. The firmware inner loop decrements the
    pointer (`rcptLine--`) instead of the index; this model decrements the index.
    On a consistent journal the walk jumps from trailer to trailer and that
    inner loop does not run.
    """

    guard = 0
    while True:
        guard += 1
        if guard > j.used + 2:
            raise FormatError("find_receipt did not advance")
        parsed = parse_trailer(j.read_line(line))
        while parsed is None:
            if line == 0:
                break
            line -= 1
            parsed = parse_trailer(j.read_line(line))
        if parsed is not None and parsed[4] == rcpt_no:
            cnt = parsed[0]
            if go_start:
                return line - (cnt - 1)
            return line
        if line == 0 or parsed is None:
            return None
        cnt = parsed[0]
        if line < cnt:
            return None
        line -= cnt


def search_z_rcpt(j: Journal, z: int, rcpt: int) -> int | None:
    """middEJSearchZNo for one closed Z, or a walk from the tail if it is open."""

    j.probes.reset()
    if j.z_count and j.first_z <= z < j.first_z + j.z_count:
        slot = z - j.first_z
        rec = j.read_z(slot)
        if rec is None:
            return None
        _zn, _zd, _last_sale, rcpt_line = rec
        if rcpt == 0:
            parsed = parse_trailer(j.read_line(rcpt_line))
            if parsed is None:
                return None
            return rcpt_line - (parsed[0] - 1)
        return find_receipt(j, rcpt, rcpt_line, True)
    if j.used == 0:
        return None
    return find_receipt(j, rcpt, j.used - 1, True)


def last_sale_via_directory(j: Journal, z: int) -> int | None:
    j.probes.reset()
    rec = j.read_z(z - j.first_z)
    if rec is None or rec[2] == Z_EMPTY:
        return None
    return rec[2]


def _start_line_for_date(j: Journal, t: int, pick_z) -> int | None:
    """pick_z(j, t) returns the Z-slot to anchor on, or None to start at the tail."""

    if j.used == 0:
        return None
    slot = pick_z(j, t)
    if slot is None:
        return j.used - 1
    rec = j.read_z(slot)
    if rec is None:
        return j.used - 1
    if rec[1] < t:
        return j.used - 1
    return rec[3]


def _pick_z_linear(j: Journal, t: int) -> int | None:
    if j.z_count == 0:
        return None
    chosen = None
    for slot in range(j.z_count):
        rec = j.read_z(slot)
        if rec is None:
            break
        chosen = slot
        if rec[1] >= t or slot == j.z_count - 1:
            break
    return chosen


def _pick_z_binary(j: Journal, t: int) -> int | None:
    if j.z_count == 0:
        return None
    lo, hi = 0, j.z_count
    while lo < hi:
        mid = (lo + hi) // 2
        rec = j.read_z(mid)
        if rec is None or rec[1] < t:
            lo = mid + 1
        else:
            hi = mid
    if lo >= j.z_count:
        return j.z_count - 1
    return lo


def walk_date(j: Journal, line: int, t: int) -> int | None:
    """Latest trailer with date <= t, walking backward from line. None if every
    receipt after the start of the journal is newer than t.
    """

    guard = 0
    while True:
        guard += 1
        if guard > j.used + 2:
            raise FormatError("walk_date did not advance")
        parsed = parse_trailer(j.read_line(line))
        while parsed is None:
            if line == 0:
                break
            line -= 1
            parsed = parse_trailer(j.read_line(line))
        if parsed is None:
            return None
        _cnt, _typ, _z, date, _rcpt, _s = parsed
        if date <= t:
            return line
        if line < parsed[0]:
            return None
        line -= parsed[0]


def search_date(j: Journal, t: int, binary_directory: bool) -> int | None:
    j.probes.reset()
    pick = _pick_z_binary if binary_directory else _pick_z_linear
    # pick reads Z records. _start_line_for_date reads the chosen record again
    # only when pick already did. Avoid a double read: pick returns the slot,
    # and the anchor read below is the one the line walk needs. Linear/binary
    # Z reads are exactly the comparisons, plus one anchor read when the slot
    # was selected by comparing a different record.
    if j.z_count == 0:
        anchor = j.used - 1
    else:
        slot = pick(j, t)
        rec = j.peek_z(slot) if slot is not None else None
        # The comparison read already touched this slot. Do not count it twice.
        if rec is None or rec[1] < t:
            anchor = j.used - 1
        else:
            anchor = rec[3]
    if anchor is None:
        return None
    return walk_date(j, anchor, t)


def day_span(j: Journal, z: int) -> tuple[int, int]:
    slot = z - j.first_z
    rec = j.read_z(slot)
    if rec is None:
        raise FormatError(f"no Z {z}")
    hi = rec[3]
    if slot == 0:
        lo = 0
    else:
        prev = j.read_z(slot - 1)
        if prev is None:
            raise FormatError("hole in Z directory")
        lo = prev[3] + 1
    return lo, hi


def _is_target(parsed: tuple, z: int, rcpt: int) -> bool:
    _cnt, typ, rz, _date, rrcpt, _sync = parsed
    if rcpt == 0:
        return rz == z and typ == TYPE_Z
    return rz == z and rrcpt == rcpt and typ != TYPE_Z


def _binary_range(j: Journal, z: int, rcpt: int, lo: int, hi: int) -> int | None:
    """Binary search on lines [lo, hi]. A probe aligns forward to a trailer."""

    target = (z, 0 if rcpt != 0 else 1, rcpt)
    guard = 0
    while lo <= hi:
        guard += 1
        if guard > 80:
            raise FormatError("binary receipt search did not finish")
        mid = (lo + hi) // 2
        got = align_forward(j, mid, hi)
        if got is None:
            return None
        tline, cnt, typ, rz, _date, rrcpt = got
        key = (rz, 1 if typ == TYPE_Z else 0, rrcpt if typ != TYPE_Z else 0)
        if key == target:
            return tline - (cnt - 1)
        if key < target:
            nxt = tline + 1
            if nxt <= lo:
                return None
            lo = nxt
        else:
            nxt = tline - cnt
            if nxt >= hi:
                return None
            hi = nxt
    return None


def search_receipt_binary(j: Journal, z: int, rcpt: int) -> int | None:
    """Hierarchical fine level: Z directory bounds, then binary search in the day."""

    j.probes.reset()
    lo, hi = day_span(j, z)
    return _binary_range(j, z, rcpt, lo, hi)


def search_binary_journal(j: Journal, z: int, rcpt: int) -> int | None:
    """Flat binary search over every written line, with no Z directory."""

    j.probes.reset()
    if j.used == 0:
        return None
    return _binary_range(j, z, rcpt, 0, j.used - 1)


def search_seq_trailers(j: Journal, z: int, rcpt: int) -> int | None:
    """Receipt walk from the last trailer back to the first. One read per receipt."""

    j.probes.reset()
    if j.used == 0:
        return None
    line = j.used - 1
    guard = 0
    while True:
        guard += 1
        if guard > j.used + 2:
            raise FormatError("sequential trailer walk did not advance")
        parsed = parse_trailer(j.read_line(line))
        while parsed is None:
            if line == 0:
                return None
            line -= 1
            parsed = parse_trailer(j.read_line(line))
        if _is_target(parsed, z, rcpt):
            return line - (parsed[0] - 1)
        if line < parsed[0]:
            return None
        line -= parsed[0]


# Device constant MAX_SALE_RCPT_IN_DAY, plus one slot so the Z report sorts
# after every sale of its day and before the next day's first sale.
_KEY_SPAN = 2001


def _ord_key(typ: int, z: int, rcpt: int) -> int:
    """Monotonic key. Short days leave a gap, which interpolation assumes away."""

    base = (z - 1) * _KEY_SPAN
    if typ == TYPE_Z:
        return base + _KEY_SPAN
    return base + rcpt


def _target_ord(z: int, rcpt: int) -> int:
    if rcpt == 0:
        return _ord_key(TYPE_Z, z, 0)
    return _ord_key(TYPE_SALE, z, rcpt)


def _receipt_start(got: tuple) -> int:
    tline, cnt = got[0], got[1]
    return tline - (cnt - 1)


def _cached_align(j: Journal, line: int, hi: int, cache: dict) -> tuple | None:
    key = (line, hi)
    if key not in cache:
        cache[key] = align_forward(j, line, hi)
    return cache[key]


def _interpolation_range(j: Journal, z: int, rcpt: int, lo: int, hi: int) -> int | None:
    """Perl, Itai, and Avni: the next probe is the expected line of the key.

    Endpoint lines already read in this query are not read again. A probe that
    falls in a body is aligned forward, and those lines are counted.
    """

    target = _target_ord(z, rcpt)
    cache: dict = {}
    guard = 0
    while lo <= hi:
        guard += 1
        if guard > 80:
            raise FormatError("interpolation search did not finish")
        left = _cached_align(j, lo, hi, cache)
        right = _cached_align(j, hi, hi, cache)
        if left is None or right is None:
            return None
        lkey = _ord_key(left[2], left[3], left[5])
        rkey = _ord_key(right[2], right[3], right[5])
        if lkey == target:
            return _receipt_start(left)
        if rkey == target:
            return _receipt_start(right)
        if lkey >= rkey or target < lkey or target > rkey:
            return None
        frac = (target - lkey) / (rkey - lkey)
        mid = left[0] + int((right[0] - left[0]) * frac)
        if mid <= lo:
            mid = lo + 1
        if mid >= hi:
            mid = hi - 1
        if mid <= lo or mid >= hi:
            return _binary_range(j, z, rcpt, lo, hi)
        got = _cached_align(j, mid, hi, cache)
        if got is None:
            return None
        gkey = _ord_key(got[2], got[3], got[5])
        if gkey == target:
            return _receipt_start(got)
        if gkey < target:
            nxt = got[0] + 1
            if nxt <= lo:
                return None
            lo = nxt
        else:
            nxt = got[0] - got[1]
            if nxt >= hi:
                return None
            hi = nxt
    return None


def _exponential_range(j: Journal, z: int, rcpt: int, lo: int, hi: int) -> int | None:
    """Bentley and Yao doubling, from the known right end toward the left.

    The ordered file is the line array. The first step is the length of the
    right-hand receipt, then the distance doubles. The bracket is finished
    with binary search. Alignment reads are counted.
    """

    target = _target_ord(z, rcpt)
    cache: dict = {}
    right = _cached_align(j, hi, hi, cache)
    if right is None:
        return None
    if _ord_key(right[2], right[3], right[5]) == target:
        return _receipt_start(right)
    step = max(right[1], 1)
    prev_hi = hi
    guard = 0
    while True:
        guard += 1
        if guard > 40:
            raise FormatError("exponential search did not finish")
        probe = hi - step
        if probe < lo:
            probe = lo
        got = _cached_align(j, probe, hi, cache)
        if got is None:
            return None
        gkey = _ord_key(got[2], got[3], got[5])
        if gkey == target:
            return _receipt_start(got)
        if gkey < target or probe == lo:
            left = got[0] + 1
            if left > prev_hi:
                return None
            return _binary_range(j, z, rcpt, left, prev_hi)
        prev_hi = got[0] - got[1]
        if prev_hi < lo:
            prev_hi = lo
        if probe == lo:
            return _binary_range(j, z, rcpt, lo, hi)
        step *= 2


def search_interpolation_journal(j: Journal, z: int, rcpt: int) -> int | None:
    """Interpolation search over every written line. No Z directory."""

    j.probes.reset()
    if j.used == 0:
        return None
    return _interpolation_range(j, z, rcpt, 0, j.used - 1)


def search_exponential_journal(j: Journal, z: int, rcpt: int) -> int | None:
    """Exponential search from the last written line. No Z directory."""

    j.probes.reset()
    if j.used == 0:
        return None
    return _exponential_range(j, z, rcpt, 0, j.used - 1)


def search_interpolation_day(j: Journal, z: int, rcpt: int) -> int | None:
    """Z directory, then interpolation between the first line and the last sale.

    The right endpoint is the last sale trailer, so both keys are receipt
    numbers. The Z report itself is the directory record, not an interpolated key.
    """

    j.probes.reset()
    slot = z - j.first_z
    rec = j.read_z(slot)
    if rec is None:
        raise FormatError(f"no Z {z}")
    if rcpt == 0:
        return rec[3]
    if slot == 0:
        lo = 0
    else:
        prev = j.read_z(slot - 1)
        if prev is None:
            raise FormatError("hole in Z directory")
        lo = prev[3] + 1
    hi = rec[2]
    if hi == Z_EMPTY or hi < lo:
        return None
    return _interpolation_range(j, z, rcpt, lo, hi)


def search_exponential_day(j: Journal, z: int, rcpt: int) -> int | None:
    """Z directory, then exponential search backward from that Z trailer."""

    j.probes.reset()
    lo, hi = day_span(j, z)
    return _exponential_range(j, z, rcpt, lo, hi)


def search_seq_lines(j: Journal, z: int, rcpt: int) -> int | None:
    """Every line from the end back to the start, until the matching trailer."""

    j.probes.reset()
    line = j.used - 1
    while line >= 0:
        parsed = parse_trailer(j.read_line(line))
        if parsed is not None and _is_target(parsed, z, rcpt):
            return line - (parsed[0] - 1)
        line -= 1
    return None


def linear_scan(j: Journal, z: int, rcpt: int) -> int | None:
    j.probes.reset()
    for i in range(j.used):
        parsed = parse_trailer(j.read_line(i))
        if parsed is None:
            continue
        cnt, typ, rz, _date, rrcpt, _s = parsed
        if rz == z and rrcpt == rcpt and not (rcpt == 0 and typ != TYPE_Z):
            return i - (cnt - 1)
    return None


def frontier(is_erased, low: int, high: int) -> tuple[int, int]:
    """setEJHeader's binary search plus the cleanup walk.

    Returns (reported_first_free_line, line_reads).
    """

    reads = 0

    def erased(i: int) -> bool:
        nonlocal reads
        reads += 1
        return is_erased(i)

    while high - low >= 2:
        mid = (low + high) // 2
        if erased(mid):
            high = mid
        else:
            low = mid
    line = high
    while True:
        if line == 0:
            break
        if not erased(line):
            line += 1
            break
        line -= 1
    return line, reads


def expect_receipt(j: Journal, z: int, rcpt: int) -> Receipt:
    for rec in j.receipts:
        if rec.z == z and rec.rcpt == rcpt and (rcpt != 0 or rec.typ == TYPE_Z):
            return rec
    raise AssertionError(f"missing receipt z={z} rcpt={rcpt}")


def latest_on_or_before(j: Journal, t: int) -> int | None:
    best = None
    for rec in j.receipts:
        if rec.date <= t:
            best = rec.trailer
    return best


def check(name: str, got, exp) -> None:
    if got != exp:
        raise AssertionError(f"{name}: got {got}, expected {exp}")


def test_cost_model() -> None:
    r, L, lz = 5, 10, 6
    j = build_days(1, r, L, lz)
    last = search_z_rcpt(j, 1, r)
    check("last sale line", last, expect_receipt(j, 1, r).start)
    check("last sale cost", j.probes.snap(), Cost(2, 1))
    first = search_z_rcpt(j, 1, 1)
    check("first sale line", first, expect_receipt(j, 1, 1).start)
    check("first sale cost", j.probes.snap(), Cost(1 + r, 1))
    zstart = search_z_rcpt(j, 1, 0)
    check("z line", zstart, expect_receipt(j, 1, 0).start)
    check("z cost", j.probes.snap(), Cost(1, 1))
    pointed = last_sale_via_directory(j, 1)
    check("directory last sale", pointed, expect_receipt(j, 1, r).trailer)
    check("directory last sale cost", j.probes.snap(), Cost(0, 1))


def test_info_pointer() -> None:
    """lastSaleRcptLine skips non-sale documents between the sale and the Z."""

    j = build_days(1, 3, 8, 6, info_before_z=True)
    pointed = last_sale_via_directory(j, 1)
    check("pointer", pointed, expect_receipt(j, 1, 3).trailer)
    walked = search_z_rcpt(j, 1, 3)
    check("walked start", walked, expect_receipt(j, 1, 3).start)
    # Z trailer, info trailer, sale trailer.
    check("walk cost with info", j.probes.snap(), Cost(3, 1))


def test_correctness(sample: Path) -> Journal:
    def vary(day: int, rcpt: int) -> int:
        return 6 + ((day * 3 + rcpt) % 7)

    j = build_days(4, 5, vary, 8, open_sales=2, line_cap=8000)
    j.save(sample)
    loaded = Journal.load(sample)
    check("roundtrip used", loaded.used, j.used)
    check("roundtrip z", loaded.z_count, j.z_count)
    for rec in j.receipts:
        if rec.typ == TYPE_INFO:
            continue
        got = search_z_rcpt(loaded, rec.z, rec.rcpt)
        check(f"skip z={rec.z} rcpt={rec.rcpt}", got, rec.start)
        if rec.typ == TYPE_SALE and rec.z <= 4:
            bgot = search_receipt_binary(loaded, rec.z, rec.rcpt)
            check(f"binary z={rec.z} rcpt={rec.rcpt}", bgot, rec.start)
            lgot = linear_scan(loaded, rec.z, rec.rcpt)
            check(f"linear z={rec.z} rcpt={rec.rcpt}", lgot, rec.start)
    dates = [0, 100_000, 100_010, 150_000, 190_000, 250_000, 490_000, 500_010, 10**9]
    for t in dates:
        exp = latest_on_or_before(loaded, t)
        lin = search_date(loaded, t, False)
        bine = search_date(loaded, t, True)
        check(f"date linear {t}", lin, exp)
        check(f"date binary {t}", bine, exp)
        if lin is not None:
            # Same receipt, so the line walk should match. Directory reads may not.
            loaded.probes.reset()
            search_date(loaded, t, False)
            lin_lines = loaded.probes.lines
            loaded.probes.reset()
            search_date(loaded, t, True)
            check(f"date line reads {t}", loaded.probes.lines, lin_lines)
    reported, _reads = frontier(lambda i, used=loaded.used: i >= used, 0, loaded.line_cap - 1)
    check("frontier", reported, loaded.used)
    return loaded


def test_frontier_window() -> list[tuple[str, int, int, bool]]:
    rows = []
    cases = [
        ("full, used inside capacity", 50_000, 2_000_000, 0, 1_999_999, 50_000),
        ("window holds the frontier", 80_000, 2_000_000, 80_000 - 500, 80_000 - 500 + GAP, 80_000),
        ("window stops short of the frontier", 250_000, 2_000_000, 100_000, 100_000 + GAP, 250_000),
    ]
    # The second case: hint near the frontier. Build low/high the way setEJHeader does.
    hint_inside = 80_000 - 500
    low_in = 0 if hint_inside <= GAP else hint_inside - GAP
    high_in = min(2_000_000 - 1, hint_inside + GAP)
    hint_out = 100_000
    low_out = 0 if hint_out <= GAP else hint_out - GAP
    high_out = min(2_000_000 - 1, hint_out + GAP)
    specs = [
        ("full range, 50k used of 2M", 50_000, 2_000_000, 0, 2_000_000 - 1),
        ("hint within the gap", 80_000, 2_000_000, low_in, high_in),
        ("open day longer than the gap", 250_000, 2_000_000, low_out, high_out),
    ]
    out = []
    for name, used, cap, low, high in specs:
        reported, reads = frontier(lambda i, u=used: i >= u, low, high)
        out.append((name, reported, reads, reported == used))
    return out


def sample_positions(sales: int) -> list[int]:
    raw = [1, max(1, sales // 4), max(1, sales // 2), max(1, (3 * sales) // 4), sales]
    seen = []
    for n in raw:
        if n not in seen:
            seen.append(n)
    return seen


def eval_scale() -> list[dict]:
    sales = 40
    days = 120
    L = 16
    j = build_days(days, sales, L, 12)
    day_picks = [1, 30, 60, 120]
    rows = []
    for day in day_picks:
        for rcpt in sample_positions(sales):
            exp = expect_receipt(j, day, rcpt).start
            skip = search_z_rcpt(j, day, rcpt)
            sc = j.probes.snap()
            binary = search_receipt_binary(j, day, rcpt)
            bc = j.probes.snap()
            check(f"scale skip {day}/{rcpt}", skip, exp)
            check(f"scale binary {day}/{rcpt}", binary, exp)
            rows.append({
                "day": day,
                "rcpt": rcpt,
                "skip_lines": sc.lines,
                "skip_z": sc.z,
                "bin_lines": bc.lines,
                "bin_z": bc.z,
            })
    return rows


def eval_dates() -> list[dict]:
    j = build_days(1500, 8, 12, 8)
    # Timestamps sitting on a sale near the start, middle, and end of a day,
    # plus one instant after the last closed Z (open tail is empty, so the
    # Z itself is the latest receipt).
    queries = [
        ("early day, first sale", 1 * 100_000 + 10),
        ("early day, last sale", 1 * 100_000 + 80),
        ("mid day, first sale", 750 * 100_000 + 10),
        ("mid day, last sale", 750 * 100_000 + 80),
        ("last day, first sale", 1500 * 100_000 + 10),
        ("last day, last sale", 1500 * 100_000 + 80),
        ("after last Z", 1500 * 100_000 + 95_000),
    ]
    rows = []
    for name, t in queries:
        exp = latest_on_or_before(j, t)
        lin = search_date(j, t, False)
        lc = j.probes.snap()
        bine = search_date(j, t, True)
        bc = j.probes.snap()
        check(f"date {name} linear", lin, exp)
        check(f"date {name} binary", bine, exp)
        check(f"date {name} body reads", lc.lines, bc.lines)
        rows.append({
            "query": name,
            "lin_z": lc.z,
            "bin_z": bc.z,
            "lines": lc.lines,
        })
    return rows


def eval_crossover() -> tuple[list[dict], list[tuple[int, int, int]]]:
    """Returns summary rows and the curve for one fat day (rcpt, skip, binary)."""

    summary = []
    curve: list[tuple[int, int, int]] = []
    for sales, L in ((20, 8), (40, 16), (100, 24), (200, 24), (500, 30), (2000, 24)):
        j = build_days(1, sales, L, 10)
        first_bin = None
        last_skip = None
        last_bin = None
        cross = None  # smallest rcpt at which skip line-reads <= binary line-reads
        series = []
        for rcpt in range(1, sales + 1):
            exp = expect_receipt(j, 1, rcpt).start
            search_z_rcpt(j, 1, rcpt)
            sc = j.probes.snap()
            got = search_receipt_binary(j, 1, rcpt)
            bc = j.probes.snap()
            check(f"cross {sales}/{L}/{rcpt}", got, exp)
            check(f"cross skip formula {sales}/{rcpt}", sc, Cost(1 + (sales - rcpt + 1), 1))
            series.append((rcpt, sc.lines, bc.lines))
            if cross is None and sc.lines <= bc.lines:
                cross = rcpt
        if sales == 200 and L == 24:
            curve = series
        summary.append({
            "sales": sales,
            "L": L,
            "day_lines": j.used,
            "skip_first": series[0][1],
            "bin_first": series[0][2],
            "skip_last": series[-1][1],
            "bin_last": series[-1][2],
            "skip_wins_from": cross if cross is not None else sales + 1,
        })
        del first_bin, last_skip, last_bin
    return summary, curve


def write_svg(path: Path, curve: list[tuple[int, int, int]]) -> None:
    width, height = 720, 420
    left, right, top, bottom = 64, 20, 36, 48
    xs = [p[0] for p in curve]
    ys = [p[1] for p in curve] + [p[2] for p in curve]
    xmin, xmax = min(xs), max(xs)
    ymax = max(ys)
    plot_w = width - left - right
    plot_h = height - top - bottom

    def xy(x: int, y: int) -> tuple[float, float]:
        px = left + (x - xmin) / (xmax - xmin) * plot_w
        py = top + (1 - y / ymax) * plot_h
        return px, py

    def poly(index: int) -> str:
        return " ".join(f"{xy(x, y)[0]:.1f},{xy(x, y)[1]:.1f}" for x, *rest in curve for y in [rest[index]])

    skip = poly(0)
    binary = poly(1)
    y_ticks = 5
    x_ticks = 5
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="360" y="22" text-anchor="middle" font-family="Cambria, serif" font-size="16">Line reads to find a sale in one Z (200 sales, 24 lines)</text>',
    ]
    for i in range(y_ticks + 1):
        val = int(round(ymax * i / y_ticks))
        _x, y = xy(xmin, val)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" stroke="#e6e6e6"/>')
        parts.append(f'<text x="{left - 8}" y="{y + 4:.1f}" text-anchor="end" font-family="Consolas, monospace" font-size="11">{val}</text>')
    for i in range(x_ticks + 1):
        val = int(round(xmin + (xmax - xmin) * i / x_ticks))
        x, y = xy(val, 0)
        parts.append(f'<text x="{x:.1f}" y="{height - 18}" text-anchor="middle" font-family="Consolas, monospace" font-size="11">{val}</text>')
    parts.append(f'<polyline fill="none" stroke="#1f4e79" stroke-width="2" points="{skip}"/>')
    parts.append(f'<polyline fill="none" stroke="#b85c38" stroke-width="2" points="{binary}"/>')
    parts.append(f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height - bottom}" stroke="#222"/>')
    parts.append(f'<line x1="{left}" y1="{height - bottom}" x2="{width - right}" y2="{height - bottom}" stroke="#222"/>')
    parts.append('<text x="360" y="408" text-anchor="middle" font-family="Cambria, serif" font-size="13">Receipt number inside the Z (1 is the oldest sale)</text>')
    lx, ly = width - 210, 48
    parts.append(f'<line x1="{lx}" y1="{ly}" x2="{lx + 28}" y2="{ly}" stroke="#1f4e79" stroke-width="2"/>')
    parts.append(f'<text x="{lx + 34}" y="{ly + 4}" font-family="Cambria, serif" font-size="13">Skip from the Z trailer</text>')
    parts.append(f'<line x1="{lx}" y1="{ly + 18}" x2="{lx + 28}" y2="{ly + 18}" stroke="#b85c38" stroke-width="2"/>')
    parts.append(f'<text x="{lx + 34}" y="{ly + 22}" font-family="Cambria, serif" font-size="13">Binary search + align</text>')
    parts.append("</svg>")
    path.write_text("\n".join(parts), encoding="utf-8")


def write_results(
    path: Path,
    sample: Path,
    window_rows: list[tuple[str, int, int, bool]],
    scale_rows: list[dict],
    date_rows: list[dict],
    cross_rows: list[dict],
) -> None:
    lines = []
    a = lines.append
    a("# Soft EJ measurements")
    a("")
    a("Generated by `soft_ej.py`. Counts are record reads, not host CPU time.")
    a("A line read is one 48-byte journal line. A Z read is one 16-byte directory record.")
    a(f"Sample image: `{sample.name}` ({sample.stat().st_size} bytes).")
    a("")
    a("## Frontier")
    a("")
    a("| Case | Reported first free line | Line reads | Matches the true frontier |")
    a("|---|---:|---:|---|")
    for name, reported, reads, ok in window_rows:
        a(f"| {name} | {reported} | {reads} | {'yes' if ok else 'no'} |")
    a("")
    a("## Receipt lookup is independent of which day it is")
    a("")
    a("Journal: 120 closed Z, 40 sales each, 16 lines per sale, 12 lines for the Z receipt.")
    a("Skip line-reads follow `1 + (sales - rcpt + 1)` and do not grow with the day number.")
    a("Binary search stays in a band set by the day length. A probe that lands in a receipt body scans forward to that receipt's trailer, so the count is jagged. It does not grow with the day number. The extra Z read on later days is the previous Z, used as the left bound of the day.")
    a("")
    a("| Day | Receipt | Skip line reads | Skip Z reads | Binary line reads | Binary Z reads |")
    a("|---:|---:|---:|---:|---:|---:|")
    for row in scale_rows:
        a(
            f"| {row['day']} | {row['rcpt']} | {row['skip_lines']} | {row['skip_z']} | "
            f"{row['bin_lines']} | {row['bin_z']} |"
        )
    a("")
    a("## Date lookup: the directory scan is the part that is linear")
    a("")
    a("Journal: 1500 closed Z, 8 sales each. Both directory methods then walk the same trailers, so the line reads match. Z reads do not.")
    a("")
    a("| Query | Linear Z reads | Binary Z reads | Line reads (both) |")
    a("|---|---:|---:|---:|")
    for row in date_rows:
        a(f"| {row['query']} | {row['lin_z']} | {row['bin_z']} | {row['lines']} |")
    a("")
    a("## Where the skip loses to binary search inside one day")
    a("")
    a("One closed Z. Skip reads are `1 + (sales - rcpt + 1)`, including the Z trailer. `Skip wins from` is the oldest receipt number at which the skip's line reads drop to the binary search's line reads or below. Receipts older than that are cheaper to find by binary search with forward alignment.")
    a("")
    a("| Sales in the Z | Lines per sale | Day lines | Skip, oldest sale | Binary, oldest sale | Skip, newest sale | Binary, newest sale | Skip wins from receipt |")
    a("|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in cross_rows:
        a(
            f"| {row['sales']} | {row['L']} | {row['day_lines']} | {row['skip_first']} | {row['bin_first']} | "
            f"{row['skip_last']} | {row['bin_last']} | {row['skip_wins_from']} |"
        )
    a("")
    a("Curve for 200 sales × 24 lines: `fat_day.svg` and `fat_day.csv`.")
    a("")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_curve_csv(path: Path, curve: list[tuple[int, int, int]]) -> None:
    rows = ["rcpt,skip_line_reads,binary_line_reads"]
    for rcpt, skip, binary in curve:
        rows.append(f"{rcpt},{skip},{binary}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def eval_hierarchy() -> list[dict]:
    """End-to-start scan, flat binary search, and Z directory then in-day search."""

    days, sales, line_n = 100, 40, 16
    j = build_days(days, sales, line_n, 12)
    queries = [
        (1, 1, "oldest sale of the first Z"),
        (1, sales, "newest sale of the first Z"),
        (50, 20, "middle sale of a middle Z"),
        (days, 1, "oldest sale of the last Z"),
        (days, sales, "newest sale of the last Z"),
    ]
    rows = []
    for z, rcpt, name in queries:
        exp = expect_receipt(j, z, rcpt).start
        seq_l = search_seq_lines(j, z, rcpt)
        seq_c = j.probes.snap()
        seq_t = search_seq_trailers(j, z, rcpt)
        seq_tc = j.probes.snap()
        flat = search_binary_journal(j, z, rcpt)
        flat_c = j.probes.snap()
        hier_skip = search_z_rcpt(j, z, rcpt)
        hier_sc = j.probes.snap()
        hier_bin = search_receipt_binary(j, z, rcpt)
        hier_bc = j.probes.snap()
        flat_i = search_interpolation_journal(j, z, rcpt)
        flat_ic = j.probes.snap()
        flat_e = search_exponential_journal(j, z, rcpt)
        flat_ec = j.probes.snap()
        hier_i = search_interpolation_day(j, z, rcpt)
        hier_ic = j.probes.snap()
        hier_e = search_exponential_day(j, z, rcpt)
        hier_ec = j.probes.snap()
        check(f"seq lines {name}", seq_l, exp)
        check(f"seq trailers {name}", seq_t, exp)
        check(f"flat binary {name}", flat, exp)
        check(f"hier skip {name}", hier_skip, exp)
        check(f"hier binary {name}", hier_bin, exp)
        check(f"flat interpolation {name}", flat_i, exp)
        check(f"flat exponential {name}", flat_e, exp)
        check(f"hier interpolation {name}", hier_i, exp)
        check(f"hier exponential {name}", hier_e, exp)
        rows.append({
            "name": name,
            "z": z,
            "rcpt": rcpt,
            "seq_lines": seq_c.lines,
            "seq_trailers": seq_tc.lines,
            "flat_lines": flat_c.lines,
            "hier_skip_lines": hier_sc.lines,
            "hier_skip_z": hier_sc.z,
            "hier_bin_lines": hier_bc.lines,
            "hier_bin_z": hier_bc.z,
            "flat_interp": flat_ic.lines,
            "flat_exp": flat_ec.lines,
            "hier_interp_lines": hier_ic.lines,
            "hier_interp_z": hier_ic.z,
            "hier_exp_lines": hier_ec.lines,
            "hier_exp_z": hier_ec.z,
        })
        print(
            f"{name}: seq-lines {seq_c.lines}  seq-trailers {seq_tc.lines}  "
            f"flat-bin {flat_c.lines}  Z+skip {hier_sc.lines}+{hier_sc.z}z  "
            f"Z+bin {hier_bc.lines}+{hier_bc.z}z  "
            f"flat-interp {flat_ic.lines}  flat-exp {flat_ec.lines}  "
            f"Z+interp {hier_ic.lines}+{hier_ic.z}z  "
            f"Z+exp {hier_ec.lines}+{hier_ec.z}z"
        )
    return rows


class _BTNode:
    __slots__ = ("leaf", "keys", "kids")

    def __init__(self, leaf: bool) -> None:
        self.leaf = leaf
        self.keys: list[int] = []
        self.kids: list[_BTNode] = []


def eval_btree(n_keys: int, min_degree: int) -> dict:
    """Classical B-tree (Bayer and McCreight) under append-only inserts.

    ``rewrites`` counts modifications of a node that already exists: illegal
    on program-once flash. ``cow`` counts node images programmed if each of
    those modifications is written to a fresh node instead, plus nodes created
    by splits. Search cost is the number of nodes read, not journal lines.
    """

    t = min_degree
    max_keys = 2 * t - 1
    rewrites = 0
    fresh = 0
    cascade = 0
    splits = 0
    height = 1
    nodes = 0

    def alloc(leaf: bool) -> _BTNode:
        nonlocal fresh, nodes
        fresh += 1
        nodes += 1
        return _BTNode(leaf)

    def rewrite(_node: _BTNode) -> None:
        nonlocal rewrites
        rewrites += 1

    root = alloc(True)

    def split_child(parent: _BTNode, index: int) -> None:
        nonlocal splits
        splits += 1
        full = parent.kids[index]
        median = full.keys[t - 1]
        right = alloc(full.leaf)
        right.keys = full.keys[t:]
        full.keys = full.keys[: t - 1]
        if not full.leaf:
            right.kids = full.kids[t:]
            full.kids = full.kids[:t]
        rewrite(full)
        parent.kids.insert(index + 1, right)
        parent.keys.insert(index, median)
        rewrite(parent)

    def insert_nonfull(node: _BTNode, key: int, depth: int) -> None:
        nonlocal cascade
        i = len(node.keys) - 1
        if node.leaf:
            node.keys.append(key)
            while i >= 0 and key < node.keys[i]:
                node.keys[i + 1] = node.keys[i]
                i -= 1
            node.keys[i + 1] = key
            rewrite(node)
            # The leaf address changes, so every ancestor pointer is rewritten too.
            cascade += depth
            return
        while i >= 0 and key < node.keys[i]:
            i -= 1
        i += 1
        if len(node.kids[i].keys) == max_keys:
            split_child(node, i)
            if key > node.keys[i]:
                i += 1
        insert_nonfull(node.kids[i], key, depth + 1)

    def insert(key: int) -> None:
        nonlocal root, height
        if len(root.keys) == max_keys:
            grown = alloc(False)
            grown.kids = [root]
            split_child(grown, 0)
            root = grown
            height += 1
        insert_nonfull(root, key, 1)

    def search_reads(key: int) -> int:
        node = root
        reads = 0
        while True:
            reads += 1
            i = 0
            while i < len(node.keys) and key > node.keys[i]:
                i += 1
            if i < len(node.keys) and node.keys[i] == key:
                return reads
            if node.leaf:
                return -reads
            node = node.kids[i]

    for key in range(n_keys):
        insert(key)
    for key in (0, n_keys // 2, n_keys - 1):
        found = search_reads(key)
        if found < 1:
            raise AssertionError(f"B-tree lost key {key}")
    return {
        "n": n_keys,
        "max_keys": max_keys,
        "height": height,
        "nodes": nodes,
        "splits": splits,
        "rewrites": rewrites,
        "fresh": fresh,
        "cascade": cascade,
        "cow": cascade + fresh,
        "search_first": search_reads(0),
        "search_mid": search_reads(n_keys // 2),
        "search_last": search_reads(n_keys - 1),
    }


def binary_probe_mix(j: Journal, z: int, rcpt: int) -> tuple[int, int]:
    """Body-line reads and trailer reads inside one in-day binary search."""

    lo, hi = day_span(j, z)
    j.probes.reset()
    body = 0
    trailers = 0
    original = j.read_line

    def counting(index: int) -> bytes:
        nonlocal body, trailers
        raw = original(index)
        if parse_trailer(raw) is None:
            body += 1
        else:
            trailers += 1
        return raw

    j.read_line = counting  # type: ignore[method-assign]
    try:
        found = _binary_range(j, z, rcpt, lo, hi)
    finally:
        j.read_line = original  # type: ignore[method-assign]
    if found != expect_receipt(j, z, rcpt).start:
        raise AssertionError("binary mix lost the sale")
    return body, trailers


def build_rocks(n: int, span_len: int, length_of) -> Journal:
    """One zone of ``n`` rocks, closed into spans of ``span_len``.

    ``length_of(key)`` is the rock length in units. The anchor stores the
    last key of the span in the date field. Nothing already written is rewritten.
    """

    if n < 1 or span_len < 1 or n % span_len != 0:
        raise FormatError("span does not divide the zone")
    total = sum(length_of(key) for key in range(1, n + 1))
    j = Journal(n, total)
    span = 1
    local = 0
    last: Receipt | None = None
    for key in range(1, n + 1):
        local += 1
        last = j.append_rock(span, local, key, length_of(key))
        if local == span_len:
            if last is None:
                raise FormatError("empty span")
            j.write_z(span, key, last.trailer, last.trailer)
            span += 1
            local = 0
    j.assert_skip_chain()
    return j


def _rock_by_key(j: Journal, key: int) -> Receipt:
    for rec in j.receipts:
        if rec.date == key:
            return rec
    raise AssertionError(f"missing rock {key}")


def walk_prefix(j: Journal, key: int) -> int | None:
    """Read each rock's size prefix and skip the rest. One read per rock."""

    j.probes.reset()
    line = 0
    seen = 0
    while line < j.used:
        seen += 1
        if seen > j.used:
            raise FormatError("prefix walk did not advance")
        sync, nlines, found = PREFIX.unpack_from(j.read_line(line), 0)
        if sync != SYNC_PREFIX or nlines < 2:
            raise FormatError(f"prefix walk left the rocks at {line}")
        if found == key:
            return line
        line += nlines
    return None


def _span_slot(j: Journal, key: int) -> tuple[int, dict[int, tuple[int, int, int, int]]]:
    """Binary search for the span whose last key is at least ``key``."""

    seen: dict[int, tuple[int, int, int, int]] = {}
    lo, hi = 0, j.z_count
    while lo < hi:
        mid = (lo + hi) // 2
        rec = j.read_z(mid)
        if rec is None:
            raise FormatError("hole in the anchor directory")
        seen[mid] = rec
        if rec[1] < key:
            lo = mid + 1
        else:
            hi = mid
    if lo >= j.z_count:
        raise FormatError("key past the zone")
    if lo not in seen:
        rec = j.read_z(lo)
        if rec is None:
            raise FormatError("hole in the anchor directory")
        seen[lo] = rec
    return lo, seen


def _span_bounds(
    j: Journal, key: int, need_previous: bool
) -> tuple[int, int, int, int]:
    """Return span id, local index, low unit, high unit. Directory reads are counted."""

    slot, seen = _span_slot(j, key)
    rec = seen[slot]
    if slot == 0:
        first_key = 1
        lo = 0
    else:
        prev = seen.get(slot - 1)
        if prev is None and need_previous:
            prev = j.read_z(slot - 1)
        if need_previous:
            if prev is None:
                raise FormatError("hole in the anchor directory")
            first_key = prev[1] + 1
            lo = prev[3] + 1
        else:
            first_key = key
            lo = 0
    local = key - first_key + 1
    return rec[0], local, lo, rec[3]


def jump_to_key(j: Journal, line: int, key: int) -> int | None:
    """End-mark walk backward from ``line`` until the trailer stores ``key``."""

    guard = 0
    while True:
        guard += 1
        if guard > j.used + 2:
            raise FormatError("rock jump did not advance")
        parsed = parse_trailer(j.read_line(line))
        while parsed is None:
            if line == 0:
                break
            line -= 1
            parsed = parse_trailer(j.read_line(line))
        if parsed is None:
            return None
        cnt, _typ, _z, found, _rcpt, _s = parsed
        if found == key:
            return line - (cnt - 1)
        if line < cnt:
            return None
        line -= cnt


def search_rock_jump(j: Journal, key: int) -> int | None:
    """Anchor binary search, then the end-mark jump inside that span."""

    j.probes.reset()
    slot, seen = _span_slot(j, key)
    return jump_to_key(j, seen[slot][3], key)


def search_rock_binary(j: Journal, key: int) -> int | None:
    """Anchor binary search, then aligned binary search inside that span."""

    j.probes.reset()
    span, local, lo, hi = _span_bounds(j, key, True)
    return _binary_range(j, span, local, lo, hi)


def _check_rock(j: Journal, key: int) -> dict:
    expect = _rock_by_key(j, key).start
    walked = walk_prefix(j, key)
    walk_c = j.probes.snap()
    flat = search_binary_journal(j, _rock_by_key(j, key).z, _rock_by_key(j, key).rcpt)
    flat_c = j.probes.snap()
    jumped = search_rock_jump(j, key)
    jump_c = j.probes.snap()
    binary = search_rock_binary(j, key)
    bin_c = j.probes.snap()
    check(f"prefix walk {key}", walked, expect)
    check(f"flat binary {key}", flat, expect)
    check(f"span jump {key}", jumped, expect)
    check(f"span binary {key}", binary, expect)
    return {
        "key": key,
        "walk": walk_c.lines,
        "flat": flat_c.lines,
        "jump_lines": jump_c.lines,
        "jump_z": jump_c.z,
        "bin_lines": bin_c.lines,
        "bin_z": bin_c.z,
    }


def _length_fixed(nlines: int):
    def length_of(_key: int) -> int:
        return nlines

    return length_of


def _length_mixed(key: int) -> int:
    """Seed 1. Lengths 4 through 64, recorded so the draw can be repeated."""

    return 4 + ((key * 17 + 1) % 61)


def eval_rocks() -> list[dict]:
    """Prefix walk, flat binary search, and TLP-BS on one zone of rocks."""

    mixed = build_rocks(32, 8, _length_mixed)
    for key in range(1, 33):
        _check_rock(mixed, key)

    rows: list[dict] = []
    n = 1024
    for nlines in (4, 128):
        for span in (16, 64, 256, 1024):
            j = build_rocks(n, span, _length_fixed(nlines))
            nspans = n // span
            mid_span = (nspans + 1) // 2
            queries = [
                (1, "oldest rock"),
                (mid_span * span, "rock that closed a middle span"),
                (n - span + 1, "oldest rock of the last span"),
                (n, "newest rock"),
            ]
            seen_keys = set()
            for key, name in queries:
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                row = _check_rock(j, key)
                row.update({
                    "n": n,
                    "span": span,
                    "nlines": nlines,
                    "name": name,
                })
                rows.append(row)
                print(
                    f"rocks L={nlines} span={span} {name}: "
                    f"walk {row['walk']}  flat {row['flat']}  "
                    f"jump {row['jump_lines']}+{row['jump_z']}z  "
                    f"bin {row['bin_lines']}+{row['bin_z']}z"
                )
    # The jump counts units of the end mark, so it does not grow with rock length.
    by_pos = {}
    for row in rows:
        by_pos.setdefault((row["span"], row["name"]), []).append(row["jump_lines"])
    for pos, counts in by_pos.items():
        if len(set(counts)) != 1:
            raise AssertionError(f"jump grew with rock length at {pos}: {counts}")
    # Span of 64. The oldest rock of the last span costs 68 reads by the jump
    # at every length. Aligned binary search is cheaper at 23 units and not at 24.
    old_key = 1024 - 64 + 1
    for nlines, jump_cheaper in ((23, False), (24, True)):
        zone = build_rocks(1024, 64, _length_fixed(nlines))
        search_rock_jump(zone, old_key)
        jump_total = zone.probes.snap().total
        search_rock_binary(zone, old_key)
        binary_total = zone.probes.snap().total
        if jump_total != 68:
            raise AssertionError(f"jump left 68 reads at length {nlines}")
        if jump_cheaper and jump_total > binary_total:
            raise AssertionError(f"jump should win at length {nlines}")
        if not jump_cheaper and binary_total >= jump_total:
            raise AssertionError(f"binary search should win at length {nlines}")
    return rows


def write_rocks(path: Path, rows: list[dict]) -> None:
    lines = [
        "# Rocks mapping",
        "",
        "Synthetic zone of 1024 rocks. No published trace. Seed 1 mixed check is 32 rocks, span 8, lengths `4 + ((key * 17 + 1) % 61)`.",
        "The prefix walk reads one unit per rock and skips the body. A host that kept the address returned at append time is not in this table.",
        "Jump line-reads are end marks. They match across rock lengths 4 and 128.",
        "",
        "| Length | Span | Query | Prefix walk | Flat binary | Jump units | Jump anchors | Binary units | Binary anchors |",
        "|---:|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {row['nlines']} | {row['span']} | {row['name']} | {row['walk']} | {row['flat']} | "
            f"{row['jump_lines']} | {row['jump_z']} | {row['bin_lines']} | {row['bin_z']} |"
        )
    lines.extend([
        "",
        "Span 64, oldest rock of the last span: the jump is 68 reads at every length.",
        "Aligned binary search is cheaper at 23 units (65 reads) and the jump is cheaper from 24 units (70 binary reads).",
        "",
    ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    out = Path(__file__).resolve().parent / "out"
    out.mkdir(parents=True, exist_ok=True)
    sample = out / "sample.sej"
    print("hierarchy comparisons")
    eval_hierarchy()
    print("cost model")
    test_cost_model()
    print("last-sale pointer")
    test_info_pointer()
    print("correctness and roundtrip")
    test_correctness(sample)
    print("frontier")
    window_rows = test_frontier_window()
    print("scale")
    scale_rows = eval_scale()
    print("dates")
    date_rows = eval_dates()
    print("crossover")
    cross_rows, curve = eval_crossover()
    print("rocks")
    rock_rows = eval_rocks()
    write_rocks(out / "rocks.md", rock_rows)
    write_svg(out / "fat_day.svg", curve)
    write_curve_csv(out / "fat_day.csv", curve)
    write_results(out / "results.md", sample, window_rows, scale_rows, date_rows, cross_rows)
    print(f"wrote {out / 'results.md'}")
    for row in cross_rows:
        print(
            f"  R={row['sales']:4d} L={row['L']:2d}  "
            f"skip {row['skip_first']:4d}->{row['skip_last']:3d}  "
            f"bin {row['bin_first']:4d}->{row['bin_last']:3d}  "
            f"skip wins from receipt {row['skip_wins_from']}"
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (AssertionError, FormatError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
