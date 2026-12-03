#!/usr/bin/env python3
# Minimal Android dynamic-partition (liblp) extractor: pulls one partition out of a
# raw super.img by parsing the LP metadata. No external deps. Self-written.
import struct, sys

GEOMETRY_OFFSET = 4096
GEOMETRY_MAGIC  = 0x616C4467
HEADER_MAGIC    = 0x414C5030
SECTOR          = 512

def main():
    super_path = sys.argv[1]
    want = sys.argv[2] if len(sys.argv) > 2 else None   # partition name (prefix) or None=list
    out_path = sys.argv[3] if len(sys.argv) > 3 else None
    f = open(super_path, "rb")

    f.seek(GEOMETRY_OFFSET)
    g = f.read(52)
    magic, struct_size, chk, mmax, slots, lbs = struct.unpack("<II32sIII", g)
    if magic != GEOMETRY_MAGIC:
        sys.exit(f"bad geometry magic {magic:#x}")

    meta_off = GEOMETRY_OFFSET + 4096 * 2          # reserved + 2 geometry copies
    f.seek(meta_off)
    hdr = f.read(128)
    (hmagic, major, minor, header_size, hchk, tables_size, tchk,
     p_off, p_num, p_esz, e_off, e_num, e_esz,
     g_off, g_num, g_esz, b_off, b_num, b_esz) = struct.unpack("<IHHI32sI32s" + "III" * 4, hdr)
    if hmagic != HEADER_MAGIC:
        sys.exit(f"bad header magic {hmagic:#x}")
    tables = meta_off + header_size

    def part(i):
        f.seek(tables + p_off + i * p_esz)
        d = f.read(p_esz)
        name, attrs, fei, nex, gi = struct.unpack("<36sIIII", d[:52])
        return name.split(b"\0")[0].decode(), fei, nex

    def extent(i):
        f.seek(tables + e_off + i * e_esz)
        d = f.read(e_esz)
        nsec, ttype, tdata, tsrc = struct.unpack("<QIQI", d[:24])
        return nsec, ttype, tdata

    parts = [part(i) for i in range(p_num)]
    print("partitions:", [p[0] for p in parts])
    if not want:
        return
    match = next((p for p in parts if p[0] == want or p[0].startswith(want)), None)
    if not match:
        sys.exit(f"partition {want} not found")
    name, fei, nex = match
    out = open(out_path or (name + ".img"), "wb")
    total = 0
    for j in range(nex):
        nsec, ttype, tdata = extent(fei + j)
        if ttype != 0:   # 0 = LINEAR
            sys.exit(f"unsupported extent type {ttype}")
        f.seek(tdata * SECTOR)
        remaining = nsec * SECTOR
        while remaining > 0:
            chunk = f.read(min(1 << 20, remaining))
            if not chunk:
                break
            out.write(chunk); remaining -= len(chunk); total += len(chunk)
    out.close()
    print(f"extracted {name} -> {out.name} ({total} bytes)")

if __name__ == "__main__":
    main()
