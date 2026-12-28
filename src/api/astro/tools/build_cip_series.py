"""Build the IAU 2006/2000A CIP series table used by ``api.astro.frames``.

The coordinates X, Y of the Celestial Intermediate Pole (CIP) and the CIO
locator s are given in the IERS Conventions 2010 (Petit & Luzum 2010, IERS TN 36,
Chapter 5, Tables 5.2a, 5.2b and 5.2d) as polynomials plus Poisson series in
the 14 fundamental arguments.  The IAU SOFA library transcribes these tables
verbatim in ``xy06.c`` (X, Y) and ``s06.c`` (s + XY/2).  This script reads the
two SOFA source files, flattens the series into one table, and writes

    src/api/astro/data/iau2006_cip_series.npz

with arrays

    poly      (3, 6)          polynomial coefficients [arcsec] of X, Y, s+XY/2
    freq      (N, 14) int8    multipliers of the fundamental arguments
                              (l, l', F, D, Om, L_Me .. L_Ne, p_A)
    amp       (N, 3, 5, 2)    amplitudes [micro-arcsec]; axis 1 = X, Y, s+XY/2,
                              axis 2 = power of t, axis 3 = (sin, cos)

so that, with phi_k = freq[k] . F(t),

    X(t) = sum_j poly[0, j] t^j
           + 1e-6 sum_k sum_j t^j (amp[k,0,j,0] sin phi_k + amp[k,0,j,1] cos phi_k)

and likewise for Y and s+XY/2 (all in arcsec, t in Julian centuries TT from
J2000.0).

Usage::

    python build_cip_series.py SOFA_C_TARBALL

where SOFA_C_TARBALL is the IAU SOFA C release, e.g. ``sofa_c-20231011.tar.gz``
from https://www.iausofa.org/ (SHA-256 of that release is recorded in the
output).  The coefficients are scientific data of the IERS Conventions; SOFA is
used only as a machine-readable transcription and no SOFA code is copied.
"""

from __future__ import annotations

import hashlib
import re
import sys
import tarfile
from pathlib import Path

import numpy as np

OUT = Path(__file__).resolve().parents[1] / "data" / "iau2006_cip_series.npz"

# Slot of each s06 argument (l, l', F, D, Om, LVe, LE, pA) in the 14-vector
# (l, l', F, D, Om, LMe, LVe, LE, LMa, LJu, LSa, LU, LNe, pA).
S06_SLOTS = [0, 1, 2, 3, 4, 6, 7, 13]


def _c_array(src: str, name: str) -> str:
    """Return the text between the braces of ``static const ... name[...] = {``."""
    m = re.search(r"static const [^;]*?\b" + name + r"\s*\[[^=]*=\s*\{", src)
    if m is None:
        raise ValueError(f"array {name} not found")
    depth, i = 1, m.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
    body = src[m.end() : i - 1]
    return re.sub(r"/\*.*?\*/", "", body, flags=re.S)


def _numbers(text: str) -> list[float]:
    return [float(v) for v in re.findall(r"[-+]?\d+\.?\d*(?:[eE][-+]?\d+)?", text)]


def parse_xy06(src: str) -> tuple[np.ndarray, list, list]:
    """Return (poly (2,6), frequencies, amplitude rows) of the X, Y series."""
    poly = np.array(_numbers(_c_array(src, "xyp"))).reshape(2, 6)
    mfals = np.array(_numbers(_c_array(src, "mfals")), int).reshape(-1, 5)
    mfapl = np.array(_numbers(_c_array(src, "mfapl")), int).reshape(-1, 14)
    nc = np.array(_numbers(_c_array(src, "nc")), int)
    a = np.array(_numbers(_c_array(src, "a")))
    jaxy = [0, 1] * 10
    jasc = [0, 1, 1, 0, 1, 0, 0, 1, 0, 1, 1, 0, 1, 0, 0, 1, 0, 1, 1, 0]
    japt = [p for p in range(5) for _ in range(4)]

    freqs = [np.r_[m, np.zeros(9, int)] for m in mfals] + list(mfapl)
    if len(freqs) != len(nc):
        raise ValueError("frequency and pointer counts differ")
    ends = list(nc[1:] - 1) + [len(a)]
    rows = []
    for f, (start, end) in enumerate(zip(nc, ends, strict=True)):
        amp = np.zeros((3, 5, 2))
        for i in range(start, end + 1):  # 1-based, inclusive (as in SOFA)
            j = i - start
            amp[jaxy[j], japt[j], jasc[j]] += a[i - 1]
        rows.append((tuple(freqs[f]), amp))
    return poly, freqs, rows


def parse_s06(src: str) -> tuple[np.ndarray, list]:
    """Return (poly (6,), amplitude rows) of the s + XY/2 series."""
    poly = np.array(_numbers(_c_array(src, "sp")))
    rows = []
    for power in range(5):
        vals = _numbers(_c_array(src, f"s{power}"))
        for k in range(0, len(vals), 10):
            m8, s, c = vals[k : k + 8], vals[k + 8], vals[k + 9]
            m14 = np.zeros(14, int)
            m14[S06_SLOTS] = m8
            amp = np.zeros((3, 5, 2))
            amp[2, power] = (s * 1e6, c * 1e6)  # arcsec -> micro-arcsec
            rows.append((tuple(m14), amp))
    return poly, rows


def build(tarball: Path) -> None:
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    with tarfile.open(tarball) as tf:
        files = {Path(m.name).name: m for m in tf.getmembers()}
        sources = {}
        for name in ("xy06.c", "s06.c"):
            member = tf.extractfile(files[name])
            if member is None:
                raise ValueError(f"{name} is not a regular file in {tarball}")
            sources[name] = member.read().decode()
    xy06, s06 = sources["xy06.c"], sources["s06.c"]

    poly_xy, _, rows_xy = parse_xy06(xy06)
    poly_s, rows_s = parse_s06(s06)

    table: dict[tuple, np.ndarray] = {}
    for key, amp in rows_xy + rows_s:
        table.setdefault(key, np.zeros((3, 5, 2)))
        table[key] += amp
    freq = np.array(list(table), dtype=np.int8)
    amp = np.array(list(table.values()))
    poly = np.vstack([poly_xy, poly_s])

    OUT.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        OUT,
        poly=poly,
        freq=freq,
        amp=amp,
        source=np.array(
            f"IERS Conventions 2010 Tables 5.2a/b/d via IAU SOFA {tarball.name} "
            f"(sha256 {digest}): xy06.c, s06.c"
        ),
    )
    print(f"wrote {OUT}: {len(freq)} frequencies, {np.count_nonzero(amp)} terms")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
