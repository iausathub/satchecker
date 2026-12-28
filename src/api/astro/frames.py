r"""Reference-frame rotations between GCRS, ITRS, TEME and EME2000.

All matrices act on column vectors and are returned as stacks of shape
``(N, 3, 3)``, one per instant of an :class:`~api.astro.timescales.Epoch`.
Elementary rotations follow the SOFA/IERS convention (rotation of the
*frame* by a positive angle):

.. math::

    R_1(\alpha) = \begin{pmatrix}1&0&0\\0&\cos\alpha&\sin\alpha\\
                  0&-\sin\alpha&\cos\alpha\end{pmatrix},\quad
    R_3(\alpha) = \begin{pmatrix}\cos\alpha&\sin\alpha&0\\
                  -\sin\alpha&\cos\alpha&0\\0&0&1\end{pmatrix}

**GCRS to ITRS** (IERS Conventions 2010, Chapter 5, CIO-based)::

    r_ITRS = W(t) R_3(ERA) C(X, Y, s) r_GCRS

* ``C = R_3(-(E+s)) R_2(d) R_3(E)``, with ``X = sin d cos E``,
  ``Y = sin d sin E``; X, Y, s from the IAU 2006/2000A series (Tables 5.2a,b,d)
  plus the IERS pole offsets dX, dY.
* ``ERA = 2 pi (0.7790572732640 + 1.00273781191135448 (JD_UT1 - 2451545.0))``.
* ``W = R_1(-y_p) R_2(-x_p) R_3(s')`` with ``s' = -47 uas * t``.

**TEME to ITRS** (Vallado et al. 2006, AIAA 2006-6753)::

    r_ITRS = W(t)|_{s'=0} R_3(GMST82(UT1)) r_TEME

SGP4 output is in TEME; this route needs no nutation model, and GCRS
follows as ``M^T`` of the GCRS-to-ITRS matrix.

**EME2000 (J2000 mean equator and equinox) to GCRS**: the IAU 2000 frame
bias ``B = R_1(-d eps_0) R_2(d psi_0 sin eps_0) R_3(d alpha_0)`` maps GCRS to
EME2000; EME2000 to GCRS is ``B^T`` (a 23 mas rotation, < 1 m at GEO).

Velocities include the rotation of the Earth, ``v_TIRS = R_3 C v_GCRS -
omega x r_TIRS`` with ``omega = (0, 0, dERA/dt)``.

The X, Y, s series has about 4,000 terms; for many instants it is evaluated
on an hourly TT grid and interpolated with 4-point Lagrange polynomials
(:func:`cip_xys`), which is exact to better than 1 nano-arcsecond because the
shortest nutation period is about 4.7 days.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from api.astro.timescales import _LRU, _SMALL, DAY_S, J2000, Epoch

ARCSEC = np.pi / (180.0 * 3600.0)
TURNAS = 1296000.0
TWO_PI = 2.0 * np.pi
#: Earth rotation rate implied by the ERA formula [rad/s of UT1]
OMEGA_EARTH = TWO_PI * 1.00273781191135448 / DAY_S
#: CIP series nodes are this far apart when interpolating [days]
CIP_GRID_STEP_DAYS = 1.0 / 24.0

_SERIES_FILE = Path(__file__).with_name("data") / "iau2006_cip_series.npz"


# --------------------------------------------------------------------------
# Elementary rotations
# --------------------------------------------------------------------------
def rot1(a: np.ndarray) -> np.ndarray:
    """Stack of R_1(a) (frame rotation about x)."""
    c, s = np.cos(a), np.sin(a)
    o, z = np.ones_like(a), np.zeros_like(a)
    return np.stack([o, z, z, z, c, s, z, -s, c], -1).reshape(*np.shape(a), 3, 3)


def rot2(a: np.ndarray) -> np.ndarray:
    """Stack of R_2(a) (frame rotation about y)."""
    c, s = np.cos(a), np.sin(a)
    o, z = np.ones_like(a), np.zeros_like(a)
    return np.stack([c, z, -s, z, o, z, s, z, c], -1).reshape(*np.shape(a), 3, 3)


def rot3(a: np.ndarray) -> np.ndarray:
    """Stack of R_3(a) (frame rotation about z)."""
    c, s = np.cos(a), np.sin(a)
    o, z = np.ones_like(a), np.zeros_like(a)
    return np.stack([c, s, z, -s, c, z, z, z, o], -1).reshape(*np.shape(a), 3, 3)


def mxv(m: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Apply matrices (N, 3, 3) to vectors (N, 3)."""
    return np.einsum("nij,nj->ni", m, v)


def mtxv(m: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Apply transposed matrices (N, 3, 3) to vectors (N, 3)."""
    return np.einsum("nji,nj->ni", m, v)


# --------------------------------------------------------------------------
# Frame bias (EME2000 <-> GCRS)
# --------------------------------------------------------------------------
def _frame_bias() -> np.ndarray:
    """IAU 2000 frame bias matrix B (GCRS -> EME2000), SOFA ``iauBi00``/``bp00``."""
    dpsi0 = -0.041775 * ARCSEC
    deps0 = -0.0068192 * ARCSEC
    dra0 = -0.0146 * ARCSEC
    eps0 = 84381.448 * ARCSEC  # J2000 obliquity used by the bias definition
    b = rot1(np.array(-deps0)) @ rot2(np.array(dpsi0 * np.sin(eps0)))
    return b @ rot3(np.array(dra0))


#: GCRS -> EME2000 (J2000 mean equator and equinox, "MEME", "J2000")
GCRS_TO_EME2000 = _frame_bias()


def eme2000_to_gcrs(r: np.ndarray) -> np.ndarray:
    """Rotate EME2000 vectors (..., 3) into the GCRS."""
    return np.asarray(r) @ GCRS_TO_EME2000  # r B  ==  (B^T r^T)^T


def gcrs_to_eme2000(r: np.ndarray) -> np.ndarray:
    """Rotate GCRS vectors (..., 3) into EME2000."""
    return np.asarray(r) @ GCRS_TO_EME2000.T


# --------------------------------------------------------------------------
# IAU 2006/2000A CIP coordinates X, Y and CIO locator s
# --------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _series():
    d = np.load(_SERIES_FILE)
    amp = d["amp"]  # (N, 3, 5, 2) micro-arcsec
    return d["poly"], d["freq"].astype(float), amp[..., 0], amp[..., 1]


def fundamental_arguments(t: np.ndarray) -> np.ndarray:
    """The 14 fundamental arguments [rad] at TT centuries ``t`` (IERS 2003).

    Order: l, l', F, D, Omega (Delaunay, Simon et al. 1994), the mean
    longitudes of Mercury to Neptune, and the general precession p_A
    (Souchay et al. 1999); Conventions 2010 eqs. 5.43-5.44.
    """
    t = np.asarray(t, float)

    def delaunay(c0, c1, c2, c3, c4):
        arcsec = c0 + t * (c1 + t * (c2 + t * (c3 + t * c4)))
        return np.fmod(arcsec, TURNAS) * ARCSEC

    return np.stack(
        [
            delaunay(485868.249036, 1717915923.2178, 31.8792, 0.051635, -0.00024470),
            delaunay(1287104.793048, 129596581.0481, -0.5532, 0.000136, -0.00001149),
            delaunay(335779.526232, 1739527262.8478, -12.7512, -0.001037, 0.00000417),
            delaunay(1072260.703692, 1602961601.2090, -6.3706, 0.006593, -0.00003169),
            delaunay(450160.398036, -6962890.5431, 7.4722, 0.007702, -0.00005939),
            np.fmod(4.402608842 + 2608.7903141574 * t, TWO_PI),
            np.fmod(3.176146697 + 1021.3285546211 * t, TWO_PI),
            np.fmod(1.753470314 + 628.3075849991 * t, TWO_PI),
            np.fmod(6.203480913 + 334.0612426700 * t, TWO_PI),
            np.fmod(0.599546497 + 52.9690962641 * t, TWO_PI),
            np.fmod(0.874016757 + 21.3299104960 * t, TWO_PI),
            np.fmod(5.481293872 + 7.4781598567 * t, TWO_PI),
            np.fmod(5.311886287 + 3.8133035638 * t, TWO_PI),
            (0.024381750 + 0.00000538691 * t) * t,
        ],
        axis=-1,
    )


def cip_xys_series(t: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """X, Y, s [rad] from the full IAU 2006/2000A series at TT centuries ``t``.

    ``s`` is obtained from the tabulated ``s + XY/2``.
    """
    poly, freq, amp_sin, amp_cos = _series()
    t = np.atleast_1d(np.asarray(t, float))
    powers = t[:, None] ** np.arange(6)  # (N, 6)
    phase = fundamental_arguments(t) @ freq.T  # (N, K)
    sin, cos = np.sin(phase), np.cos(phase)
    periodic = np.einsum("nk,kcj->ncj", sin, amp_sin)  # (N, 3, 5) uas
    periodic += np.einsum("nk,kcj->ncj", cos, amp_cos)
    total = powers @ poly.T  # (N, 3) arcsec
    total += 1e-6 * np.einsum("ncj,nj->nc", periodic, powers[:, :5])
    x, y, s_xy2 = (total * ARCSEC).T
    return x, y, s_xy2 - x * y / 2.0


def cip_xys(epoch: Epoch) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """X, Y, s [rad] at each instant of ``epoch``.

    The series is evaluated on an hourly TT grid and interpolated with 4-point
    Lagrange polynomials.  Grid values are kept in a process-wide cache, so
    repeated requests near the same time cost only the interpolation.
    """
    days = (epoch.tt1 - J2000) + epoch.tt2  # TT days since J2000
    h = CIP_GRID_STEP_DAYS
    x = days / h
    i = np.floor(x).astype(np.int64)
    p = x - i
    first, last = int(i.min()) - 1, int(i.max()) + 2
    nodes = _cip_nodes(first, last)  # (3, last - first + 1)
    j = i - first
    w = (
        -p * (p - 1) * (p - 2) / 6,  # node i-1
        (p + 1) * (p - 1) * (p - 2) / 2,  # node i
        -(p + 1) * p * (p - 2) / 2,  # node i+1
        (p + 1) * p * (p - 1) / 6,  # node i+2
    )
    xys = sum(wk * nodes[:, j - 1 + k] for k, wk in enumerate(w))
    return xys[0], xys[1], xys[2]


_node_cache: dict[int, np.ndarray] = {}
_NODE_CACHE_MAX = 100_000  # about 11 years of hourly nodes


def _cip_nodes(first: int, last: int) -> np.ndarray:
    """X, Y, s on grid nodes ``first .. last`` (hours of TT since J2000)."""
    wanted = np.arange(first, last + 1)
    missing = [k for k in wanted if k not in _node_cache]
    if missing:
        if len(_node_cache) + len(missing) > _NODE_CACHE_MAX:
            _node_cache.clear()
        t = np.array(missing, float) * CIP_GRID_STEP_DAYS / 36525.0
        for k, v in zip(missing, np.stack(cip_xys_series(t), axis=1), strict=True):
            _node_cache[int(k)] = v
    return np.stack([_node_cache[int(k)] for k in wanted], axis=1)


def gcrs_to_cirs_matrix(x: np.ndarray, y: np.ndarray, s: np.ndarray) -> np.ndarray:
    """C(X, Y, s) = R_3(-(E+s)) R_2(d) R_3(E) (SOFA ``iauC2ixys``)."""
    r2 = x * x + y * y
    e = np.where(r2 > 0, np.arctan2(y, x), 0.0)
    d = np.arctan(np.sqrt(r2 / (1.0 - r2)))
    return rot3(-(e + s)) @ rot2(d) @ rot3(e)


# --------------------------------------------------------------------------
# Earth rotation
# --------------------------------------------------------------------------
def earth_rotation_angle(ut1_1: np.ndarray, ut1_2: np.ndarray) -> np.ndarray:
    """ERA [rad] from a two-part UT1 JD (IERS Conventions 2010 eq. 5.15)."""
    t = (ut1_1 - J2000) + ut1_2
    frac = np.fmod(ut1_1, 1.0) + np.fmod(ut1_2, 1.0)
    return np.mod(TWO_PI * (frac + 0.7790572732640 + 0.00273781191135448 * t), TWO_PI)


def gmst82(ut1_1: np.ndarray, ut1_2: np.ndarray) -> np.ndarray:
    """IAU 1982 GMST [rad] from a two-part UT1 JD (Aoki et al. 1982).

    Used only for TEME, whose definition (SGP4) is tied to this formula.
    """
    t = ((ut1_1 - J2000) + ut1_2) / 36525.0
    frac = np.fmod(ut1_1, 1.0) + np.fmod(ut1_2, 1.0)
    seconds = (
        24110.54841 - DAY_S / 2.0 + (8640184.812866 + (0.093104 - 6.2e-6 * t) * t) * t
    ) + DAY_S * frac
    return np.mod(seconds * (TWO_PI / DAY_S), TWO_PI)


def polar_motion_matrix(xp: np.ndarray, yp: np.ndarray, sp: np.ndarray) -> np.ndarray:
    """W = R_1(-y_p) R_2(-x_p) R_3(s') (TIRS -> ITRS; SOFA ``iauPom00``)."""
    return rot1(-yp) @ rot2(-xp) @ rot3(sp)


# --------------------------------------------------------------------------
# Composite transformations
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class EarthRotation:
    """Celestial (GCRS or TEME) to terrestrial (ITRS) rotation at an epoch.

    ``to_inner`` takes vectors from the celestial frame to the intermediate
    terrestrial frame (TIRS for GCRS, PEF for TEME), in which the Earth spins
    about z with rate ``OMEGA_EARTH``; ``polar`` then takes them to ITRS.
    """

    to_inner: np.ndarray  # (N, 3, 3)
    polar: np.ndarray  # (N, 3, 3)

    @property
    def matrix(self) -> np.ndarray:
        """Celestial -> ITRS, (N, 3, 3)."""
        return self.polar @ self.to_inner

    def to_itrs(self, r: np.ndarray, v: np.ndarray | None = None):
        """Celestial position (N, 3) and optional velocity to ITRS."""
        r_in = mxv(self.to_inner, r)
        r_itrs = mxv(self.polar, r_in)
        if v is None:
            return r_itrs
        v_in = mxv(self.to_inner, v) - _omega_cross(r_in)
        return r_itrs, mxv(self.polar, v_in)

    def from_itrs(self, r: np.ndarray, v: np.ndarray | None = None):
        """ITRS position (N, 3) and optional velocity to the celestial frame."""
        r_in = mtxv(self.polar, r)
        r_cel = mtxv(self.to_inner, r_in)
        if v is None:
            return r_cel
        v_in = mtxv(self.polar, v) + _omega_cross(r_in)
        return r_cel, mtxv(self.to_inner, v_in)


def _omega_cross(r: np.ndarray) -> np.ndarray:
    """omega x r for omega = (0, 0, OMEGA_EARTH)."""
    return OMEGA_EARTH * np.stack([-r[:, 1], r[:, 0], np.zeros(len(r))], axis=-1)


def gcrs_to_itrs(epoch: Epoch) -> EarthRotation:
    """GCRS -> ITRS rotation (IAU 2006/2000A, CIO based, with IERS EOP).

    Computed once per :class:`Epoch` object and kept on it, so code that reuses
    an epoch for many satellites or sites pays for the rotation once.
    """
    cached = epoch._cache.get("gcrs_to_itrs")
    if cached is None:
        key = _small_key(epoch, "gcrs")
        cached = _small_rotation(key, epoch)
        if cached is None:
            cached = _remember(key, epoch, _gcrs_to_itrs(epoch))
        epoch._cache["gcrs_to_itrs"] = cached
    return cached


# Rotations for short epochs (a few instants) are also kept across Epoch
# objects, keyed by the exact TT and the EOP table, since requests repeat.
_small_rotations = _LRU(1024)


def _small_key(epoch: Epoch, which: str):
    if len(epoch) > _SMALL:
        return None
    return (which, epoch.tt1.tobytes(), epoch.tt2.tobytes(), id(epoch.eop))


def _small_rotation(key, epoch: Epoch) -> EarthRotation | None:
    hit = _small_rotations.get(key) if key else None
    # the EOP table is held in the value, so its id cannot have been reused
    return hit[1] if hit is not None and hit[0] is epoch.eop else None


def _remember(key, epoch: Epoch, rotation: EarthRotation) -> EarthRotation:
    if key:
        rotation.to_inner.setflags(write=False)
        rotation.polar.setflags(write=False)
        _small_rotations.put(key, (epoch.eop, rotation))
    return rotation


def _gcrs_to_itrs(epoch: Epoch) -> EarthRotation:
    x, y, s = cip_xys(epoch)
    dx, dy = epoch.pole_offsets()
    c = gcrs_to_cirs_matrix(x + dx, y + dy, s)
    era = earth_rotation_angle(*epoch.ut1)
    xp, yp = epoch.polar_motion()
    sp = -47e-6 * ARCSEC * epoch.tt_centuries
    return EarthRotation(rot3(era) @ c, polar_motion_matrix(xp, yp, sp))


def teme_to_itrs(epoch: Epoch) -> EarthRotation:
    """TEME -> ITRS rotation (GMST82 of UT1, then polar motion with s' = 0).

    Cached on the :class:`Epoch` like :func:`gcrs_to_itrs`.
    """
    cached = epoch._cache.get("teme_to_itrs")
    if cached is None:
        key = _small_key(epoch, "teme")
        cached = _small_rotation(key, epoch)
        if cached is None:
            xp, yp = epoch.polar_motion()
            gmst = gmst82(*epoch.ut1)
            rotation = EarthRotation(
                rot3(gmst), polar_motion_matrix(xp, yp, np.zeros_like(xp))
            )
            cached = _remember(key, epoch, rotation)
        epoch._cache["teme_to_itrs"] = cached
    return cached
