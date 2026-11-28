"""Minimal read-only ISO9660 reader (Joliet preferred) to pull boot files out of an ISO."""
from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

SECTOR = 2048


def _records(f, extent: int, size: int):
    f.seek(extent * SECTOR)
    data = f.read(size)
    off = 0
    while off < len(data):
        ln = data[off]
        if ln == 0:  # padding to next sector
            off = (off // SECTOR + 1) * SECTOR
            continue
        rec = data[off:off + ln]
        ext = struct.unpack_from("<I", rec, 2)[0]
        sz = struct.unpack_from("<I", rec, 10)[0]
        flags = rec[25]
        nlen = rec[32]
        name = rec[33:33 + nlen]
        yield name, ext, sz, bool(flags & 2)
        off += ln


def _decode(name: bytes, joliet: bool) -> str:
    if name in (b"\x00", b"\x01"):
        return "." if name == b"\x00" else ".."
    s = name.decode("utf-16-be", "replace") if joliet else name.decode("ascii", "replace")
    s = s.split(";")[0]
    if s.endswith("."):
        s = s[:-1]
    return s


def _root(f):
    pvd = None
    sector = 16
    while True:
        f.seek(sector * SECTOR)
        vd = f.read(SECTOR)
        t = vd[0]
        if vd[1:6] != b"CD001" or t == 255:
            break
        root = vd[156:156 + 34]
        rec = (struct.unpack_from("<I", root, 2)[0], struct.unpack_from("<I", root, 10)[0])
        if t == 2 and vd[88:91] in (b"%/@", b"%/C", b"%/E"):
            return rec, True
        if t == 1:
            pvd = rec
        sector += 1
    if pvd is None:
        raise ValueError("not an ISO9660 image")
    return pvd, False


def extract(iso: Path, members: dict[str, Path]) -> None:
    """Extract {"/boot/vmlinuz-lts": dest, ...}. Falls back to bsdtar."""
    try:
        with open(iso, "rb") as f:
            (ext, size), joliet = _root(f)
            for src, dest in members.items():
                e, s, is_dir = ext, size, True
                for part in [p for p in src.split("/") if p]:
                    if not is_dir:
                        raise FileNotFoundError(src)
                    for name, ne, ns, nd in _records(f, e, s):
                        n = _decode(name, joliet)
                        if n == part or (not joliet and n.lower() == part.lower()):
                            e, s, is_dir = ne, ns, nd
                            break
                    else:
                        raise FileNotFoundError(src)
                f.seek(e * SECTOR)
                tmp = dest.with_suffix(dest.suffix + ".part")
                with open(tmp, "wb") as out:
                    left = s
                    while left:
                        chunk = f.read(min(left, 1 << 20))
                        out.write(chunk)
                        left -= len(chunk)
                tmp.rename(dest)
    except (FileNotFoundError, ValueError):
        if not shutil.which("bsdtar"):
            raise
        for src, dest in members.items():
            with open(dest, "wb") as out:
                subprocess.run(["bsdtar", "-xOf", str(iso), src.lstrip("/")], stdout=out, check=True)
