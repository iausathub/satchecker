r"""SGP4 satellites seen from a site: TEME -> ITRS -> GCRS, topocentric RA/Dec.

SGP4 (Vallado et al. 2006, via the ``sgp4`` package) returns position and
velocity in TEME at ``tsince`` minutes after the element-set epoch.  The
epoch of a TLE/OMM is a UTC calendar date, so ``tsince`` is computed as the
elapsed TT between the epoch (converted from UTC) and the requested instant:
across a leap second this differs from a naive UTC Julian-date difference by
exactly one second (about 7 km along track in LEO).

Topocentric vectors are formed in the ITRS, where the site is fixed,

.. math::

    \boldsymbol\rho_{\rm ITRS} = W R_3(\mathrm{GMST82})\,\mathbf r_{\rm TEME}
                                - \mathbf r_{\rm site},\qquad
    \boldsymbol\rho_{\rm GCRS} = M^{\mathsf T}\boldsymbol\rho_{\rm ITRS},

with ``M`` the GCRS-to-ITRS matrix of :func:`api.astro.frames.gcrs_to_itrs`.
RA and Dec are the direction of :math:`\boldsymbol\rho_{\rm GCRS}`.  By
default the satellite is taken at the observation time (geometric
direction, as SatChecker has always returned).  With ``light_time=True`` it is
taken at :math:`t - |\boldsymbol\rho|/c` (astrometric direction; 2-3 ms in
LEO, about 6 arcsec): this is what an image calibrated on Gaia stars records,
because the stellar aberration of the observer's motion is then absorbed by
the plate solution.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from sgp4 import omm as sgp4_omm
from sgp4.api import Satrec

from api.astro import frames, observer
from api.astro.timescales import Epoch, check_utc_label, utc_jd_to_datetime

C_KM_S = 299792.458

#: SGP4 error codes (sgp4.api) to messages
SGP4_ERRORS = {
    1: "mean eccentricity out of range",
    2: "mean motion below zero",
    3: "perturbed eccentricity out of range",
    4: "semi-latus rectum below zero",
    6: "satellite has decayed",
}


@lru_cache(maxsize=65536)
def _tle_epoch_tt(jd: float, fraction: float) -> tuple[float, float]:
    """Two-part TT JD of an element-set epoch (cached: catalogues repeat epochs)."""
    epoch = Epoch.from_datetime(utc_jd_to_datetime(jd, fraction))
    return float(epoch.tt1[0]), float(epoch.tt2[0])


class SGP4Satellite:
    """An SGP4 element set and its epoch on the TT scale."""

    def __init__(self, satrec: Satrec, name: str | None = None):
        self.satrec = satrec
        self.name = name
        self._epoch: Epoch | None = None

    @property
    def epoch(self) -> Epoch:
        """The element-set epoch (computed on first use).

        The epoch's day fraction counts 86400 s even on a leap-second day
        (TLE convention), so it goes through the calendar rather than being
        read as a SOFA quasi-JD.
        """
        if self._epoch is None:
            tt1, tt2 = _tle_epoch_tt(self.satrec.jdsatepoch, self.satrec.jdsatepochF)
            self._epoch = Epoch(tt1, tt2)
        return self._epoch

    @classmethod
    def from_tle(cls, line1: str, line2: str, name: str | None = None) -> SGP4Satellite:
        return cls(Satrec.twoline2rv(line1, line2), name)

    @classmethod
    def from_omm(cls, fields: dict, name: str | None = None) -> SGP4Satellite:
        """From CCSDS OMM keywords (``EPOCH``, ``MEAN_MOTION``, ...).

        SGP4 mean elements are defined on a UTC epoch (CCSDS 502.0-B-3, OMM
        with ``MEAN_ELEMENT_THEORY = SGP4``).  An OMM whose ``TIME_SYSTEM``
        names another scale (TAI, GPS, ...) is refused rather than misread; a
        missing ``TIME_SYSTEM`` is taken as UTC.

        Raises:
            ValueError: if ``TIME_SYSTEM`` names a scale other than UTC.
        """
        try:
            check_utc_label(fields.get("TIME_SYSTEM"))
        except ValueError as err:
            raise ValueError(f"OMM TIME_SYSTEM: {err}; SGP4 needs UTC epochs") from err
        sat = Satrec()
        sgp4_omm.initialize(sat, fields)
        return cls(sat, name or fields.get("OBJECT_NAME"))

    def teme(self, epoch: Epoch) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """TEME position [km], velocity [km/s] and SGP4 error code per instant."""
        elapsed_days = (epoch.tt1 - self.epoch.tt1[0]) + (epoch.tt2 - self.epoch.tt2[0])
        jd = np.full(len(epoch), self.satrec.jdsatepoch)
        fr = self.satrec.jdsatepochF + elapsed_days
        err, r, v = self.satrec.sgp4_array(jd, fr)
        return r, v, err

    def itrs(self, epoch: Epoch, teme_rotation: frames.EarthRotation | None = None):
        """ITRS position and velocity [km, km/s] and SGP4 error codes."""
        r, v, err = self.teme(epoch)
        rot = teme_rotation or frames.teme_to_itrs(epoch)
        r_itrs, v_itrs = rot.to_itrs(r, v)
        return r_itrs, v_itrs, err

    def gcrs(self, epoch: Epoch, rotation: frames.EarthRotation | None = None):
        """GCRS position and velocity [km, km/s] and SGP4 error codes."""
        r_itrs, v_itrs, err = self.itrs(epoch)
        rot = rotation or frames.gcrs_to_itrs(epoch)
        r, v = rot.from_itrs(r_itrs, v_itrs)
        return r, v, err


def propagate_teme_many(
    satellites: list[SGP4Satellite], epoch: Epoch
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """TEME states of many satellites at the same instants, in one C call.

    Uses ``sgp4.api.SatrecArray`` with UTC time arguments.  That equals the
    elapsed-TT propagation of :meth:`SGP4Satellite.teme` unless a leap second
    falls between a satellite's epoch and the requested instants; those
    satellites (rare: TLEs are used within days of their epoch) are
    propagated individually.

    Returns:
        Positions and velocities (S, T, 3) [km, km/s] and errors (S, T).
    """
    from sgp4.api import SatrecArray

    from api.astro.timescales import MJD0, leap_seconds

    utc1, utc2 = epoch.utc
    err, r, v = SatrecArray([s.satrec for s in satellites]).sgp4(utc1, utc2)
    table = leap_seconds()
    dat_now = table.delta_at((utc1 - MJD0) + utc2)
    dat_epoch = table.delta_at(
        np.array(
            [s.satrec.jdsatepoch - MJD0 + s.satrec.jdsatepochF for s in satellites]
        )
    )
    for k in np.flatnonzero(np.any(dat_epoch[:, None] != dat_now[None, :], axis=1)):
        r[k], v[k], err[k] = satellites[k].teme(epoch)
    return r, v, err


def radec(vectors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Right ascension in [0, 360) and declination [deg] of vectors (N, 3)."""
    x, y, z = vectors[:, 0], vectors[:, 1], vectors[:, 2]
    ra = np.degrees(np.arctan2(y, x)) % 360.0
    dec = np.degrees(np.arctan2(z, np.hypot(x, y)))
    return ra, dec


def radec_rates(r: np.ndarray, v: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    r"""(dRA/dt cos Dec, dDec/dt) [deg/s] of a direction r moving with velocity v.

    :math:`\dot\alpha\cos\delta = (x\dot y - y\dot x)/(\rho_{xy}\,|r|)`,
    :math:`\dot\delta = (\dot z |r|^2 - z\,(r\cdot v))/(|r|^2 \rho_{xy})`.
    """
    x, y, z = r[:, 0], r[:, 1], r[:, 2]
    rxy = np.hypot(x, y)
    rr = np.linalg.norm(r, axis=-1)
    dra_cosdec = (x * v[:, 1] - y * v[:, 0]) / (rxy * rr)
    ddec = (v[:, 2] * rr**2 - z * np.einsum("ni,ni->n", r, v)) / (rr**2 * rxy)
    return np.degrees(dra_cosdec), np.degrees(ddec)


@dataclass(frozen=True)
class Observation:
    """A satellite seen from a site at each instant of an epoch.

    All vectors have shape (N, 3) and are in km (positions) or km/s.
    """

    epoch: Epoch
    sat_gcrs: np.ndarray
    sat_gcrs_velocity: np.ndarray
    obs_gcrs: np.ndarray
    obs_gcrs_velocity: np.ndarray
    topo_gcrs: np.ndarray
    topo_itrs: np.ndarray
    sat_itrs: np.ndarray
    errors: np.ndarray
    site: observer.Site
    rotation: frames.EarthRotation

    @property
    def range_km(self) -> np.ndarray:
        return np.linalg.norm(self.topo_gcrs, axis=-1)

    @property
    def unit_vector(self) -> np.ndarray:
        return self.topo_gcrs / self.range_km[:, None]

    @property
    def radec(self) -> tuple[np.ndarray, np.ndarray]:
        return radec(self.topo_gcrs)

    @property
    def topo_velocity(self) -> np.ndarray:
        return self.sat_gcrs_velocity - self.obs_gcrs_velocity

    @property
    def radec_rates(self) -> tuple[np.ndarray, np.ndarray]:
        return radec_rates(self.topo_gcrs, self.topo_velocity)

    @property
    def range_rate(self) -> np.ndarray:
        return np.einsum("ni,ni->n", self.topo_gcrs, self.topo_velocity) / self.range_km

    @property
    def alt_az(self) -> tuple[np.ndarray, np.ndarray]:
        alt, az, _ = self.site.alt_az_range(self.topo_itrs)
        return alt, az

    @property
    def height_km(self) -> np.ndarray:
        """Satellite height above the WGS84 ellipsoid."""
        return observer.itrs_to_geodetic(self.sat_itrs)[2]


@dataclass(frozen=True)
class Geometry:
    """Everything about a site and a set of instants that does not depend on
    the satellite: compute it once and reuse it for every satellite of a batch.
    """

    epoch: Epoch
    site: observer.Site
    rotation: frames.EarthRotation  # GCRS -> ITRS
    teme_rotation: frames.EarthRotation  # TEME -> ITRS
    obs_gcrs: np.ndarray
    obs_gcrs_velocity: np.ndarray
    teme_to_gcrs: np.ndarray  # (N, 3, 3), positions only

    @classmethod
    def at(cls, site: observer.Site, epoch: Epoch) -> Geometry:
        rotation = frames.gcrs_to_itrs(epoch)
        teme_rotation = frames.teme_to_itrs(epoch)
        obs_itrs = np.broadcast_to(site.itrs, (len(epoch), 3))
        obs_gcrs, obs_vel = rotation.from_itrs(obs_itrs, np.zeros_like(obs_itrs))
        teme_to_gcrs = np.swapaxes(rotation.matrix, 1, 2) @ teme_rotation.matrix
        return cls(
            epoch, site, rotation, teme_rotation, obs_gcrs, obs_vel, teme_to_gcrs
        )

    def topocentric_many(
        self, satellites: list[SGP4Satellite]
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Geocentric and topocentric GCRS positions (S, N, 3) of many satellites.

        Positions only (no velocities), for screening large catalogues.

        Returns:
            ``(sat_gcrs, topo_gcrs, errors)``.
        """
        r_teme, _, err = propagate_teme_many(satellites, self.epoch)
        sat_gcrs = np.einsum("nij,snj->sni", self.teme_to_gcrs, r_teme)
        return sat_gcrs, sat_gcrs - self.obs_gcrs[None, :, :], err


def observe(
    sat: SGP4Satellite,
    site: observer.Site | Geometry,
    epoch: Epoch | None = None,
    light_time: bool = False,
) -> Observation:
    """Propagate ``sat`` and form its vector from the site at each instant.

    Args:
        sat: The SGP4 element set.
        site: The observer, or a :class:`Geometry` prepared for a batch (then
            ``epoch`` is taken from it).
        epoch: Instants of observation.
        light_time: Take the satellite at the time its light left it.
    """
    if isinstance(site, Geometry):
        geo = site
    elif epoch is None:
        raise ValueError("epoch is required unless a Geometry is given")
    else:
        geo = Geometry.at(site, epoch)
    epoch = geo.epoch

    r_itrs, v_itrs, err = sat.itrs(epoch, geo.teme_rotation)
    sat_gcrs, sat_vel = geo.rotation.from_itrs(r_itrs, v_itrs)
    if light_time:
        for _ in range(2):  # converges to < 1 ns in LEO and GEO
            tau = np.linalg.norm(sat_gcrs - geo.obs_gcrs, axis=-1) / C_KM_S
            sat_gcrs, sat_vel, err = sat.gcrs(epoch.shifted(-tau))

    topo_gcrs = sat_gcrs - geo.obs_gcrs
    return Observation(
        epoch=epoch,
        sat_gcrs=sat_gcrs,
        sat_gcrs_velocity=sat_vel,
        obs_gcrs=geo.obs_gcrs,
        obs_gcrs_velocity=geo.obs_gcrs_velocity,
        topo_gcrs=topo_gcrs,
        topo_itrs=geo.rotation.to_itrs(topo_gcrs),
        sat_itrs=geo.rotation.to_itrs(sat_gcrs),
        errors=err,
        site=geo.site,
        rotation=geo.rotation,
    )
