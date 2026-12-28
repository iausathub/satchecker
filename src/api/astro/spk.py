r"""Minimal reader for JPL SPK ephemeris files (DAF format, segment type 2).

JPL's DE4xx planetary ephemerides (e.g. ``de440.bsp``) are distributed as SPK
files: a Double precision Array File (DAF) whose segments each give the
position of one body (``target``) relative to another (``center``) as
Chebyshev polynomials in barycentric dynamical time (TDB), in the ICRF, in km.
This module reads exactly what the DE files use -- little-endian DAF,
segment type 2 (Chebyshev, position only) -- from a memory-mapped file, so
only the records that are evaluated are read from disk.

For a type 2 segment with records of length ``RSIZE`` covering intervals of
``INTLEN`` seconds from ``INIT``, the record ``i`` holding time ``et`` (TDB
seconds past J2000) is ``floor((et - INIT)/INTLEN)``; it stores ``MID``,
``RADIUS`` and ``n`` coefficients per axis, and

.. math::

    \mathbf r(et) = \sum_{k=0}^{n-1} \mathbf a_k T_k(\tau),\qquad
    \dot{\mathbf r}(et) = \frac{1}{\mathrm{RADIUS}}
        \sum_{k=1}^{n-1} \mathbf a_k T'_k(\tau),\qquad
    \tau = \frac{et - \mathrm{MID}}{\mathrm{RADIUS}} \in [-1, 1].

References: NAIF "DAF Required Reading" and "SPK Required Reading".
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

J2000_JD = 2451545.0
DAY_S = 86400.0
RECORD_BYTES = 1024


@dataclass(frozen=True)
class Segment:
    """One type 2 SPK segment (target relative to center)."""

    target: int
    center: int
    frame: int
    start_et: float
    end_et: float
    init: float
    intlen: float
    rsize: int
    n_records: int
    data: np.ndarray  # (n_records, rsize) view into the memory map

    def position_velocity(self, et: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Position [km] and velocity [km/s] at TDB seconds ``et`` past J2000."""
        et = np.atleast_1d(np.asarray(et, float))
        if np.any(et < self.start_et) or np.any(et > self.end_et):
            raise ValueError(
                f"time outside SPK segment {self.target} wrt {self.center}"
            )
        i = np.clip(
            ((et - self.init) // self.intlen).astype(int), 0, self.n_records - 1
        )
        rec = self.data[i]  # (N, rsize)
        mid, radius = rec[:, 0], rec[:, 1]
        n = (self.rsize - 2) // 3
        coef = rec[:, 2:].reshape(len(et), 3, n)
        tau = (et - mid) / radius
        t, dt = _chebyshev(tau, n)  # (N, n)
        pos = np.einsum("nak,nk->na", coef, t)
        vel = np.einsum("nak,nk->na", coef, dt) / radius[:, None]
        return pos, vel


def _chebyshev(tau: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """T_k(tau) and dT_k/dtau for k < n, by the three-term recurrences."""
    t = np.empty((len(tau), n))
    dt = np.empty((len(tau), n))
    t[:, 0], dt[:, 0] = 1.0, 0.0
    if n > 1:
        t[:, 1], dt[:, 1] = tau, 1.0
    for k in range(2, n):
        t[:, k] = 2.0 * tau * t[:, k - 1] - t[:, k - 2]
        dt[:, k] = 2.0 * t[:, k - 1] + 2.0 * tau * dt[:, k - 1] - dt[:, k - 2]
    return t, dt


class SPK:
    """A memory-mapped SPK file and its type 2 segments."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        raw = np.memmap(self.path, dtype=np.uint8, mode="r")
        head = bytes(raw[:RECORD_BYTES])
        if not head.startswith(b"DAF/SPK"):
            raise ValueError(f"{self.path} is not an SPK file")
        if head[88:96] != b"LTL-IEEE":
            raise ValueError("only little-endian SPK files are supported")
        nd, ni = np.frombuffer(head[8:16], "<i4")
        fward = int(np.frombuffer(head[76:80], "<i4")[0])
        self._words = np.memmap(self.path, dtype="<f8", mode="r")
        self.segments: dict[tuple[int, int], Segment] = {}
        record = fward
        summary_doubles = nd + (ni + 1) // 2
        while record:
            base = (record - 1) * RECORD_BYTES // 8
            nxt, _prev, nsum = self._words[base : base + 3]
            for k in range(int(nsum)):
                start = base + 3 + k * summary_doubles
                dbl = self._words[start : start + nd]
                ints = np.frombuffer(
                    self._words[start + nd : start + summary_doubles].tobytes(), "<i4"
                )[:ni]
                self._add_segment(dbl, ints)
            record = int(nxt)

    def _add_segment(self, dbl: np.ndarray, ints: np.ndarray) -> None:
        target, center, frame, kind, first, last = (int(v) for v in ints[:6])
        if kind != 2:
            return
        init, intlen, rsize, n = self._words[last - 4 : last]
        data = self._words[first - 1 : first - 1 + int(rsize) * int(n)]
        self.segments[(target, center)] = Segment(
            target,
            center,
            frame,
            float(dbl[0]),
            float(dbl[1]),
            float(init),
            float(intlen),
            int(rsize),
            int(n),
            data.reshape(int(n), int(rsize)),
        )

    def segment(self, target: int, center: int) -> Segment:
        try:
            return self.segments[(target, center)]
        except KeyError:
            raise KeyError(f"no segment {target} wrt {center} in {self.path}") from None

    def position_velocity(self, target: int, center: int, tdb1, tdb2=0.0):
        """State of ``target`` wrt ``center`` at the two-part TDB Julian date."""
        et = ((np.asarray(tdb1, float) - J2000_JD) + np.asarray(tdb2, float)) * DAY_S
        return self.segment(target, center).position_velocity(et)


@lru_cache(maxsize=4)
def open_spk(path: str) -> SPK:
    """Open (and keep open) an SPK file; one memory map per path and process."""
    return SPK(path)
