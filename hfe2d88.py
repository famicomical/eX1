#!/usr/bin/env python3
"""Convert an HxC HFE (v1/v3) floppy image or a KryoFlux stream dump to D88.

Standalone port of DISK::hfe_to_d88() in src/vm/disk.cpp, same rules:
- MFM only; sectors found by 0x4489 sync runs, CRC-16 checked.
- D88 status 0xA0 (ID CRC bad), 0xB0 (data CRC bad), 0xF0 (no data field).
- Oversized sectors may nest other IDAMs; the scan resumes after each DAM.
- HFEv3 RAND cells: runs of >= 3 opcodes (24 cells) become weak bits, written
  as a CSCP "unstable mask" block appended to the track (other emulators ignore
  it); shorter runs get a fixed random value.


KryoFlux input (a folder of trackNN.S.raw, or any one of those files) is the
faithful path: the flux is decoded directly and a sector that runs past the
index keeps reading into the next revolution, as a real drive does. An HFE holds
one revolution cut at the index, so such a sector's tail is wrong there.
D88 cannot hold gaps or sector positions; that part of a track is always lost.

usage: hfe2d88.py image.hfe|kryoflux_dir [out.d88] [--seed N]
       hfe2d88.py --selftest
"""
import bisect
import glob
import os
import random
import re
import struct
import sys

WEAK = 2
SYNC = [0, 1, 0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 1, 0, 0, 1]  # 0x4489


def crc16(crc, data):
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def side_cells(trk, side, v3):
    """De-interleave one side of an HFE track block into a list of cells (0/1/WEAK)."""
    cells = []
    index = 0
    skip = 0
    for p in range(len(trk)):
        if (p & 0x100) != (side << 8):
            continue
        b = trk[p]
        if v3:
            rb = int(f"{b:08b}"[::-1], 2)
            if skip == -1:          # operand of SKIPBITS
                skip = rb
                continue
            if skip == -2:          # operand of SETBITRATE
                skip = 0
                continue
            if rb == 0xF0:          # NOP
                continue
            if rb == 0xF1:          # SETINDEX
                index = len(cells)
                continue
            if rb == 0xF2:          # SETBITRATE: ignored, one track = one revolution
                skip = -2
                continue
            if rb == 0xF3:          # SKIPBITS
                skip = -1
                continue
            if rb == 0xF4:          # RAND
                cells += [WEAK] * 8
                continue
        cells += [(b >> i) & 1 for i in range(skip, 8)]
        skip = 0
    # short RAND runs are marginal cells: fixed random value; long runs stay weak
    p = 0
    n = len(cells)
    while p < n:
        if cells[p] != WEAK:
            p += 1
            continue
        q = p
        while q < n and cells[q] == WEAK:
            q += 1
        if q - p < 24:
            for i in range(p, q):
                cells[i] = random.getrandbits(1)
        p = q
    return cells, index


def kf_cells(stream):
    """Decode a KryoFlux stream to MFM cells: (cells, [cell position of each index pulse])."""
    flux, fpos, idx = [], [], []
    i = pos = ovl = 0
    while i < len(stream):
        b = stream[i]
        if b == 0x0D:                       # out-of-band block, not counted in stream position
            if stream[i + 1] == 0x0D:       # EOF
                break
            if stream[i + 1] == 0x02:       # index: stream position of the next flux
                idx.append(struct.unpack_from("<I", stream, i + 4)[0])
            i += 4 + struct.unpack_from("<H", stream, i + 2)[0]
            continue
        n = {0x08: 1, 0x09: 2, 0x0A: 3, 0x0B: 1, 0x0C: 3}.get(b, 2 if b < 8 else 1)
        if b == 0x0B:
            ovl += 0x10000
        elif b < 8 or b == 0x0C or b > 0x0D:
            val = stream[i + 1] | b << 8 if b < 8 else stream[i + 1] << 8 | stream[i + 2] if b == 0x0C else b
            flux.append(ovl + val)
            fpos.append(pos)
            ovl = 0
        i += n
        pos += n
    if not flux:
        return [], []
    # pll: the shortest common interval is two cells, whatever the bitrate, rpm or sample clock
    centre = sorted(flux)[len(flux) // 10] / 2
    clock, ticks = centre, 0.0
    cells, fcell = [], []
    for f in flux:
        fcell.append(len(cells))
        ticks += f
        if ticks < clock / 2:
            continue
        zeros = 0
        while True:
            ticks -= clock
            if ticks < clock / 2:
                break
            zeros += 1
        cells += [0] * zeros + [1]
        clock += (ticks if zeros <= 3 else centre - clock) * 0.05
        clock = min(max(clock, centre * 0.9), centre * 1.1)
        ticks *= 0.4                        # pull 60% of the phase error
    fcell.append(len(cells))
    return cells, [fcell[bisect.bisect_left(fpos, p)] for p in idx]


def decode_side(cells, index, span=None):
    """Return list of sectors: dict(c,h,r,n,stat,del,data,mask).

    IDs are searched in span cells from index (default: all, wrapping); data is read on past that.
    """
    n = len(cells)

    def is_sync(pos):
        return all(cells[(pos + i) % n] == SYNC[i] for i in range(16))

    def mfm_byte(pos):
        val = mask = 0
        for i in range(8):
            c = cells[(pos + 1 + 2 * i) % n]
            if c == WEAK:
                mask |= 0x80 >> i
                c = random.getrandbits(1)
            val = (val << 1) | c
        return val, mask

    secs = []
    p, end = index, index + (span or n)
    while p < end and len(secs) < 64:
        if not is_sync(p):
            p += 1
            continue
        while is_sync(p):
            p += 16
        if mfm_byte(p)[0] != 0xFE:
            p += 16
            continue
        ident = [mfm_byte(p + 16 * (i + 1))[0] for i in range(6)]
        p += 16 * 7
        crc = crc16(0xFFFF, [0xA1, 0xA1, 0xA1, 0xFE] + ident[:4])
        sec = dict(c=ident[0], h=ident[1], r=ident[2], n=ident[3], delm=0,
                   stat=0xA0 if crc != (ident[4] << 8 | ident[5]) else 0xF0,
                   data=b"", mask=b"")
        size = 128 << (ident[3] & 3)
        limit = p + 16 * 64
        q = p
        while q < limit and not is_sync(q):
            q += 1
        if q < limit:
            while is_sync(q):
                q += 16
            am = mfm_byte(q)[0]
            if am in (0xFB, 0xF8):
                q += 16
                data = bytearray(size)
                mask = bytearray(size)
                for i in range(size):
                    data[i], mask[i] = mfm_byte(q + 16 * i)
                c1, c2 = mfm_byte(q + 16 * size)[0], mfm_byte(q + 16 * (size + 1))[0]
                crc = crc16(0xFFFF, [0xA1, 0xA1, 0xA1, am] + list(data))
                sec["delm"] = 0x10 if am == 0xF8 else 0
                if sec["stat"] == 0xF0:
                    sec["stat"] = 0xB0 if crc != (c1 << 8 | c2) else sec["delm"]
                sec["data"] = bytes(data)
                sec["mask"] = bytes(mask) if any(mask) else b""
                p = q  # keep scanning inside the data field: nested ids
        secs.append(sec)
    return secs


def sector_header(sec, nsec, size, rsrv0=0):
    # c h r n nsec dens del stat rsrv[5] size
    return struct.pack("<BBBBHBBBB4xH", sec["c"], sec["h"], sec["r"], sec["n"], nsec,
                       0, sec["delm"], sec["stat"], rsrv0, size)


def build_d88(sides, mtype):
    """sides: {track * 2 + side: sectors}"""
    header = bytearray(struct.pack("<17s9xBB4x", b"HXCHFE", 0x10, mtype)) + bytes(164 * 4)
    body = bytearray()
    for trkside, secs in sorted(sides.items()):
        if not secs or trkside >= 164:
            continue
        struct.pack_into("<I", header, 0x20 + trkside * 4, len(header) + len(body))
        for sec in secs:
            body += sector_header(sec, len(secs), len(sec["data"])) + sec["data"]
        weak = [(i, sec) for i, sec in enumerate(secs) if sec["mask"]]
        for i, sec in weak:
            body += sector_header(sec, len(weak), len(sec["mask"]), rsrv0=i) + sec["mask"]
    struct.pack_into("<I", header, 0x1C, len(header) + len(body))
    return bytes(header) + bytes(body)


def convert_kf(path):
    folder = path if os.path.isdir(path) else os.path.dirname(path) or "."
    sides = {}
    rev = 0
    for fn in sorted(glob.glob(os.path.join(folder, "*.raw"))):
        m = re.search(r"(\d+)\.([01])\.raw$", fn)
        if not m:
            continue
        with open(fn, "rb") as f:
            cells, idx = kf_cells(f.read())
        if len(idx) < 2:
            print(f"{fn}: fewer than two index pulses, skipped", file=sys.stderr)
            continue
        rev = idx[1] - idx[0]
        secs = decode_side(cells[idx[0]:], 0, rev)
        # a second read, like a drive retrying: take its data if only it has a good crc, and
        # mark bits that differ between two bad reads as weak
        # shortcut: two revolutions only, more would catch weak bits that flip rarely
        again = decode_side(cells[idx[1]:], 0, idx[2] - idx[1]) if len(idx) > 2 else []
        if len(again) == len(secs):
            for a, b in zip(secs, again):
                same_id = all(a[k] == b[k] for k in "chrn") and len(a["data"]) == len(b["data"])
                if not same_id or a["data"] == b["data"] or a["stat"] == a["delm"]:
                    continue
                if b["stat"] == b["delm"]:
                    a.update(b)
                else:
                    a["mask"] = bytes(x ^ y for x, y in zip(a["data"], b["data"]))
        sides[int(m.group(1)) * 2 + int(m.group(2))] = secs
    if not sides:
        raise SystemExit("no trackNN.S.raw files with sectors in " + folder)
    ntracks = max(sides) // 2 + 1
    return build_d88(sides, (0x20 if rev > 150000 else 0x10) if ntracks > 42 else 0x00)


def convert(hfe):
    if hfe[:8] == b"HXCHFEV3":
        v3 = True
    elif hfe[:8] == b"HXCPICFE":
        v3 = False
    else:
        raise SystemExit("not an HFE file")
    ntracks = min(hfe[9], 82)
    nsides = min(hfe[10], 2)
    bitrate = struct.unpack_from("<H", hfe, 12)[0]
    lut = struct.unpack_from("<H", hfe, 18)[0] * 512

    sides = {}
    for track in range(ntracks):
        off, length = struct.unpack_from("<HH", hfe, lut + track * 4)
        off *= 512
        if length == 0 or off + length > len(hfe):
            continue
        trk = hfe[off:off + length]
        for side in range(nsides):
            cells, index = side_cells(trk, side, v3)
            if len(cells) >= 1000:
                sides[track * 2 + side] = decode_side(cells, index)
    return build_d88(sides, (0x20 if bitrate >= 500 else 0x10) if ntracks > 42 else 0x00)


def selftest():
    """One sector that starts before the index and ends after it, through the KryoFlux path."""
    def mfm(data, prev=0):
        out = []
        for b in data:
            for i in range(7, -1, -1):
                bit = b >> i & 1
                out += [int(not prev and not bit), bit]
                prev = bit
        return out
    data = bytes(range(256))
    ident = [3, 1, 7, 1]
    crc = crc16(0xFFFF, [0xA1, 0xA1, 0xA1, 0xFE] + ident)
    dcrc = crc16(0xFFFF, [0xA1, 0xA1, 0xA1, 0xFB] + list(data))
    cells = (mfm(b"\x4e" * 40 + bytes(12)) + SYNC * 3 + mfm([0xFE] + ident + [crc >> 8, crc & 255], 1)
             + mfm(b"\x4e" * 22 + bytes(12)) + SYNC * 3 + mfm(b"\xfb" + data + bytes([dcrc >> 8, dcrc & 255]), 1)
             + mfm(b"\x4e" * 600))
    flux, run = [], 0
    for c in cells:
        run += 1
        if c:
            flux.append(run * 40)
            run = 0
    index = [0, 700, len(flux) - 100]       # second index pulse lands inside the data field
    stream = bytearray()
    for i, f in enumerate(flux):
        if i in index:
            stream += struct.pack("<BBHIII", 0x0D, 2, 12, i, 0, 0)
        stream.append(f)
    stream += b"\x0d\x0d\x0d\x0d"
    cells, idx = kf_cells(bytes(stream))
    secs = decode_side(cells[idx[0]:], 0, idx[1] - idx[0])
    assert len(secs) == 1 and secs[0]["stat"] == 0 and secs[0]["data"] == data, secs
    assert [secs[0][k] for k in "chrn"] == ident
    print("selftest ok")


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    if "--seed" in argv:
        random.seed(int(argv[argv.index("--seed") + 1]))
        args = [a for a in args if a != argv[argv.index("--seed") + 1]]
    if "--selftest" in argv:
        return selftest()
    if not args:
        raise SystemExit(__doc__)
    src = args[0]
    if os.path.isdir(src) or src.endswith(".raw"):
        dst = args[1] if len(args) > 1 else (src if os.path.isdir(src) else os.path.dirname(src) or ".").rstrip("/") + ".d88"
        d88 = convert_kf(src)
    else:
        dst = args[1] if len(args) > 1 else src.rsplit(".", 1)[0] + ".d88"
        with open(src, "rb") as f:
            d88 = convert(f.read())
    with open(dst, "wb") as f:
        f.write(d88)
    print(f"{dst}: {len(d88)} bytes")


if __name__ == "__main__":
    main(sys.argv)
