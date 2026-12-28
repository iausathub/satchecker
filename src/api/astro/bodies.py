r"""Sun, Moon and Earth from the JPL DE440 ephemeris.

DE440 (Park et al. 2021, AJ 161, 105) gives barycentric positions in the ICRF
with TDB as time argument.  The segments used are

====================  =====================================
Sun (10)              wrt Solar System barycentre (0)
Earth-Moon bary. (3)  wrt Solar System barycentre (0)
Earth (399)           wrt Earth-Moon barycentre (3)
Moon (301)            wrt Earth-Moon barycentre (3)
====================  =====================================

so that ``Earth = EMB + (399 wrt 3)`` and the geocentric Moon is
``(301 wrt 3) - (399 wrt 3)``.

Vectors from an observer include light time when asked: the body is taken at
``t - tau`` with ``tau = |r_body(t - tau) - r_obs(t)| / c``, solved by
iteration (two passes reach < 1 micro-second for the Sun and Moon).  No
aberration is applied: these are astrometric directions in the GCRS axes,
which is what illumination, phase angle and solar elevation need.  (The
difference between BCRS and GCRS coordinates near the Earth, about 1e-8 in
scale, is below a millimetre here and is ignored.)
"""

from __future__ import annotations

from functools import lru_cache

import numpy as np

from api.astro import datafiles
from api.astro.spk import SPK, open_spk
from api.astro.timescales import DAY_S, Epoch

C_KM_S = 299792.458
SSB, EMB, SUN, MOON, EARTH = 0, 3, 10, 301, 399


@lru_cache(maxsize=1)
def ephemeris() -> SPK:
    """The DE440 file (downloaded from JPL/NAIF on first use), opened once."""
    return open_spk(str(datafiles.path(datafiles.DE440)))


def _state(target: int, epoch: Epoch, shift_s: np.ndarray | float = 0.0):
    """Barycentric position and velocity [km, km/s] of Sun, EMB, Earth or Moon."""
    eph = ephemeris()
    tdb1, tdb2 = epoch.tdb
    tdb2 = tdb2 + np.asarray(shift_s) / DAY_S
    if target in (SUN, EMB):
        return eph.position_velocity(target, SSB, tdb1, tdb2)
    r_emb, v_emb = eph.position_velocity(EMB, SSB, tdb1, tdb2)
    r_rel, v_rel = eph.position_velocity(target, EMB, tdb1, tdb2)
    return r_emb + r_rel, v_emb + v_rel


def earth_barycentric(epoch: Epoch) -> tuple[np.ndarray, np.ndarray]:
    """Barycentric position and velocity of the geocentre [km, km/s]."""
    return _state(EARTH, epoch)


def geocentric(
    body: int,
    epoch: Epoch,
    observer_gcrs: np.ndarray | None = None,
    light_time=True,
    aberration=False,
) -> np.ndarray:
    """Vector [km] from the geocentre (or ``observer_gcrs``) to ``body``, GCRS axes.

    Args:
        body: :data:`SUN` or :data:`MOON`.
        epoch: Instants of observation.
        observer_gcrs: Optional observer positions (N, 3) [km] in the GCRS.
        light_time: Take the body at the time its light left it,
            ``r_body(t - tau) - r_obs(t)``.  For the Sun this changes the
            direction by only ~0.007 arcsec (the Sun moves ~12 m/s about the
            barycentre).
        aberration: Also apply annual aberration with the Earth's barycentric
            velocity, to first order in v/c (< 1e-4 arcsec from ERFA iauAb), giving the
            apparent direction as seen from the moving Earth (~20.5 arcsec from
            the geometric one).  The length is left unchanged.  This is the
            direction to use for the Earth's shadow and for phase angles in the
            geocentric frame: the shadow axis follows the sunlight as it
            arrives in that frame.  The observer's own rotation velocity
            (<= 0.46 km/s, <= 0.3 arcsec) is not included.
    """
    r_earth, v_earth = earth_barycentric(epoch)
    r_obs = r_earth if observer_gcrs is None else r_earth + observer_gcrs
    r_body, v_body = _state(body, epoch)
    rho = r_body - r_obs
    if light_time:
        # tau solves tau = |r_body(t - tau) - r_obs(t)| / c.  One Newton step
        # from the geometric vector (only the body moves with tau), then one
        # exact re-evaluation: residual < 1 ns.
        dist = np.linalg.norm(rho, axis=-1)
        tau = dist / C_KM_S
        tau = tau / (1.0 + np.einsum("ni,ni->n", rho, v_body) / dist / C_KM_S)
        r_body, _ = _state(body, epoch, -tau)
        rho = r_body - r_obs
    if aberration:
        dist = np.linalg.norm(rho, axis=-1, keepdims=True)
        n = rho / dist
        beta = v_earth / C_KM_S
        n_app = n + beta - n * np.einsum("ni,ni->n", n, beta)[:, None]
        rho = n_app / np.linalg.norm(n_app, axis=-1, keepdims=True) * dist
    return rho


def sun_position(
    epoch: Epoch, observer_gcrs=None, light_time=True, aberration=False
) -> np.ndarray:
    """Geocentric (or topocentric) Sun vector [km], GCRS axes."""
    return geocentric(SUN, epoch, observer_gcrs, light_time, aberration)


def apparent_sun(epoch: Epoch) -> np.ndarray:
    """Geocentric apparent Sun [km]: light time and annual aberration.

    Used for the Earth's shadow, phase angles and solar elevation.
    """
    return geocentric(SUN, epoch, None, light_time=True, aberration=True)


def moon_position(epoch: Epoch, observer_gcrs=None, light_time=True) -> np.ndarray:
    """Geocentric (or topocentric) Moon vector [km], GCRS axes."""
    return geocentric(MOON, epoch, observer_gcrs, light_time)
