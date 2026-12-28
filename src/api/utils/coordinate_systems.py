"""Coordinate helpers used by the propagation strategies and services.

The frame, time and ephemeris work is done by :mod:`api.astro` (IERS 2010
conventions, IERS EOP, JPL DE440).  This module keeps the small helpers the
rest of SatChecker calls, with their old names and signatures:

* pure rotations and conversions that need no time (``teme_to_ecef``,
  ``ecef_to_enu``, ``enu_to_az_el``, ``icrf2radec``, ...);
* time-dependent helpers that take a Julian date (``itrs_to_gcrs``,
  ``is_illuminated``, ``get_phase_angle``, ...).  Their ``julian_date`` is read
  on the ``time_scale`` given (UT1 by default, as SatChecker has always read
  its input dates); pass an :class:`api.astro.Epoch` instead to avoid any
  ambiguity.

Illumination uses a cylindrical Earth shadow of radius 6370 km (no penumbra),
as before.  The Sun now comes from DE440 as its apparent geocentric direction
(light time and annual aberration, ``api.astro.bodies.apparent_sun``): in the
geocentric frame the shadow axis follows the sunlight as it arrives, which is
~20.8 arcsec from the geometric direction used before.
"""

import functools
import logging
import math
import os
from pathlib import Path

import numpy as np
from astropy.config import set_temp_cache

from api.astro import bodies, frames
from api.astro.observer import Site, enu_matrix
from api.astro.satellite import SGP4Satellite
from api.astro.timescales import Epoch
from api.common import error_messages
from api.common.exceptions import ValidationError

logger = logging.getLogger(__name__)

# Configure Astropy cache to use /tmp to avoid consuming container writable layer
# (ephemeral storage). In Kubernetes, /tmp is often tmpfs or has limits.
cache_dir = Path(
    os.environ.get("ASTROPY_CACHE_DIR", "/tmp/astropy_cache")  # noqa: S108
)
cache_dir.mkdir(parents=True, exist_ok=True)
if set_temp_cache._temp_path is None:
    set_temp_cache(cache_dir).__enter__()

#: Radius of the cylindrical Earth shadow used for illumination [km]
SHADOW_RADIUS_KM = 6370.0


def as_epoch(julian_date, time_scale: str = "ut1") -> Epoch:
    """An :class:`Epoch` from an Epoch, an astropy ``Time`` or Julian date(s).

    An astropy ``Time`` keeps its own scale; bare numbers are read on
    ``time_scale``.
    """
    if isinstance(julian_date, Epoch):
        return julian_date
    if hasattr(julian_date, "jd1") and hasattr(julian_date, "scale"):
        return Epoch.from_jd(julian_date.jd1, julian_date.scale, julian_date.jd2)
    if isinstance(julian_date, str):
        raise TypeError("julian_date must be a number, not a string")
    return Epoch.from_jd(np.asarray(julian_date, dtype=float), time_scale)


# --------------------------------------------------------------------------
# Rotations that need no time
# --------------------------------------------------------------------------
def teme_to_ecef(r_teme: list[float], theta_gst: float) -> np.ndarray:
    """Rotate a TEME vector by the sidereal angle ``theta_gst`` [rad].

    With ``theta_gst`` = GMST82(UT1) the result is in the pseudo Earth-fixed
    frame (PEF), i.e. the ITRS without polar motion (Vallado et al. 2006).
    """
    r_pef: np.ndarray = frames.rot3(np.array(theta_gst)) @ np.asarray(r_teme, float)
    return r_pef


def ecef_to_enu(r_ecef: list[float], lat: float, lon: float) -> np.ndarray:
    """Earth-fixed vector to local east, north, up at geodetic ``lat``, ``lon``."""
    r_enu: np.ndarray = enu_matrix(lat, lon) @ np.asarray(r_ecef, dtype=float)
    return r_enu


def ecef_to_itrs(r_ecef):
    """Return ``r_ecef`` unchanged.

    WGS84 Earth-fixed Cartesian coordinates *are* ITRS coordinates (to the
    centimetre level of the WGS84/ITRF alignment).  Earlier versions divided x
    by (1 + f), which moved points by up to 21 km; that was a bug.
    """
    r = np.array(r_ecef, dtype=float)
    if r.shape[-1] != 3:
        raise IndexError("expected a 3-vector")
    return r


def itrs_to_gcrs(r_itrs, julian_date, time_scale: str = "ut1"):
    """ITRS vector(s) [any unit] to the GCRS at ``julian_date``.

    Full IAU 2006/2000A CIO-based rotation with IERS polar motion and UT1
    (:func:`api.astro.frames.gcrs_to_itrs`).
    """
    r = np.asarray(r_itrs, dtype=float)
    if r.shape[-1] != 3:
        raise IndexError("expected 3-vectors")
    epoch = as_epoch(julian_date, time_scale)
    vectors = np.broadcast_to(r, (len(epoch), 3)) if r.ndim == 1 else r
    out = frames.gcrs_to_itrs(epoch).from_itrs(vectors)
    return out[0] if r.ndim == 1 and len(epoch) == 1 else out


def enu_to_az_el(r_enu: np.ndarray) -> tuple[float, float]:
    """Azimuth (north through east) and elevation [deg] of an ENU vector."""
    az = np.arctan2(r_enu[0], r_enu[1]) % (2 * np.pi)
    el = np.arctan2(r_enu[2], np.hypot(r_enu[0], r_enu[1]))
    return np.rad2deg(az), np.rad2deg(el)


def ecef_to_eci(r_ecef: list[float], theta_gst: float) -> np.ndarray:
    """Rotate by ``R_3(theta_gst)`` with ``theta_gst`` in degrees (kept for tests).

    Note: ``R_3(theta)`` maps an inertial vector into the rotating frame; the
    Earth-fixed to inertial direction is ``R_3(-theta)``.  Use
    :func:`itrs_to_gcrs` for a real ECEF-to-GCRS transformation.
    """
    rotated: np.ndarray = frames.rot3(np.radians(theta_gst)) @ np.asarray(r_ecef, float)
    return rotated


def az_el_to_ra_dec(
    az: float, el: float, lat: float, lon: float, jd: float, time_scale: str = "ut1"
) -> tuple[float, float]:
    """Topocentric azimuth, elevation [deg] to GCRS right ascension, declination.

    The direction is built in the ITRS from the site's east-north-up axes and
    rotated to the GCRS with the full Earth-orientation model (no refraction,
    no aberration).  Earlier versions used a mean sidereal time and an
    ``arccos`` for the hour angle, which put objects east of the meridian on
    the wrong side and ignored precession (0.36 deg in 2026).
    """
    if az is None or el is None:
        raise TypeError("az and el must be numbers")
    a, e = np.radians(az), np.radians(el)
    enu = np.array([np.cos(e) * np.sin(a), np.cos(e) * np.cos(a), np.sin(e)])
    itrs = enu_matrix(lat, lon).T @ enu
    gcrs = np.atleast_2d(itrs_to_gcrs(itrs, jd, time_scale))[0]
    ra, dec = icrf2radec(gcrs)
    return float(ra), float(dec)


def icrf2radec(pos, unit_vector=False, deg=True):
    """
    Convert ICRF xyz or xyz unit vector to Right Ascension and Declination.
    Geometric states on unit sphere, no light travel time/aberration correction.

    Parameters
    ----------
    pos : numpy.ndarray
        A 3D vector of unit length in the ICRF frame. If `unit_vector` is False,
        `pos` is assumed to be a position vector and will be normalized. If `unit_vector`
        is True, `pos` is assumed to already be a unit vector. The shape should be [n, 3].
    unit_vector : bool, optional
        If True, `pos` is assumed to be a unit vector. If False, `pos` is assumed to be a
        position vector and will be normalized. Default is False.
    deg : bool, optional
        If True, the angles are returned in degrees. If False, the angles are returned in
        radians. Default is True.

    Returns
    -------
    ra : numpy.ndarray
        The Right Ascension of the position, in degrees if `deg` is True, or in radians if
        `deg` is False. If `pos` was a 2D array, this will be a 1D array of the same length.
    dec : numpy.ndarray
        The Declination of the position, in degrees if `deg` is True, or in radians if `deg`
        is False. If `pos` was a 2D array, this will be a 1D array of the same length.
    """  # noqa: E501

    norm = np.linalg.norm
    arctan2 = np.arctan2
    arcsin = np.arcsin
    rad2deg = np.rad2deg
    modulo = np.mod
    pix2 = 2.0 * np.pi

    r = 1.0
    if pos.ndim > 1:
        if not unit_vector:
            r = norm(pos, axis=1)
        xu = pos[:, 0] / r
        yu = pos[:, 1] / r
        zu = pos[:, 2] / r
    else:
        if not unit_vector:
            r = float(norm(pos))
        xu = pos[0] / r
        yu = pos[1] / r
        zu = pos[2] / r

    phi = arctan2(yu, xu)
    delta = arcsin(zu)

    if deg:
        ra = modulo(rad2deg(phi) + 360, 360)
        dec = rad2deg(delta)
    else:
        ra = modulo(phi + pix2, pix2)
        dec = delta

    return ra, dec


def radec2icrf(ra, dec, deg=True):
    """Convert Right Ascension and Declination to ICRF xyz unit vector.
    Geometric states on unit sphere, no light travel time/aberration correction.
    Parameters:
    -----------
    ra ... Right Ascension [deg]
    dec ... Declination [deg]
    deg ... True: angles in degrees, False: angles in radians
    Returns:
    --------
    x,y,z ... 3D vector of unit length (ICRF)
    """
    if deg:
        a = np.deg2rad(ra)
        d = np.deg2rad(dec)
    else:
        a = np.array(ra)
        d = np.array(dec)
    cosd = np.cos(d)
    x = cosd * np.cos(a)
    y = cosd * np.sin(a)
    z = np.sin(d)
    return np.array([x, y, z])


@functools.lru_cache(maxsize=128)
def calculate_current_position(lat, long, height) -> Site:
    """The observer as an :class:`api.astro.Site` (WGS84; height in metres)."""
    return Site(float(lat), float(long), float(height))


def tle_to_icrf_state(tle_line_1, tle_line_2, jd, time_scale: str = "ut1"):
    """GCRS position [km] and velocity [km/s] of a TLE at ``jd``.

    Args:
        tle_line_1: First TLE line.
        tle_line_2: Second TLE line.
        jd: Julian date (number or astropy ``Time``); 0 for the TLE epoch.
        time_scale: Scale of a numeric ``jd``.

    Returns:
        np.ndarray of shape (6,).
    """
    tle_line_1 = tle_line_1.strip().replace("%20", " ")
    tle_line_2 = tle_line_2.strip().replace("%20", " ")
    if (len(tle_line_1) != 69) or (len(tle_line_2) != 69):
        raise ValidationError(500, error_messages.INVALID_TLE)

    sat = SGP4Satellite.from_tle(tle_line_1, tle_line_2)
    epoch = sat.epoch if (np.isscalar(jd) and jd == 0) else as_epoch(jd, time_scale)
    r, v, _ = sat.gcrs(epoch)
    return np.concatenate([r[0], v[0]])


# --------------------------------------------------------------------------
# Sun, illumination and phase angle (JPL DE440)
# --------------------------------------------------------------------------
def shadow_mask(sat_gcrs: np.ndarray, sun_geocentric: np.ndarray) -> np.ndarray:
    """True where a satellite (N, 3) is sunlit, cylindrical shadow model.

    A satellite is in shadow when it is on the night side of the Earth
    (behind the plane through the geocentre normal to the Sun direction) and
    within ``SHADOW_RADIUS_KM`` of the Earth-Sun axis.
    """
    s = sun_geocentric / np.linalg.norm(sun_geocentric, axis=-1, keepdims=True)
    along = np.einsum("ni,ni->n", sat_gcrs, s)
    perp = np.linalg.norm(sat_gcrs - along[:, None] * s, axis=-1)
    sunlit: np.ndarray = (perp >= SHADOW_RADIUS_KM) | (along > 0)
    return sunlit


def phase_angles(
    topo_unit: np.ndarray, sat_gcrs: np.ndarray, sun_geocentric: np.ndarray
) -> np.ndarray:
    """Sun-satellite-observer angle [deg] for vectors (N, 3)."""
    to_sun = sun_geocentric - sat_gcrs
    to_sun /= np.linalg.norm(to_sun, axis=-1, keepdims=True)
    cos = -np.einsum("ni,ni->n", to_sun, topo_unit)
    angles: np.ndarray = np.degrees(np.arccos(np.clip(cos, -1.0, 1.0)))
    return angles


@functools.lru_cache(maxsize=4096)
def _sun_at(jd: float, time_scale: str) -> np.ndarray:
    sun: np.ndarray = bodies.apparent_sun(as_epoch(jd, time_scale))[0]
    sun.setflags(write=False)  # shared by every caller of the cache
    return sun


def _sunlit_one(sat: tuple[float, float, float], sun) -> bool:
    """:func:`shadow_mask` for one position, in plain floats (no array overhead)."""
    sx, sy, sz = (float(c) for c in sun)
    norm = math.sqrt(sx * sx + sy * sy + sz * sz)
    sx, sy, sz = sx / norm, sy / norm, sz / norm
    x, y, z = sat
    along = x * sx + y * sy + z * sz
    if along > 0:
        return True
    px, py, pz = x - along * sx, y - along * sy, z - along * sz
    return math.sqrt(px * px + py * py + pz * pz) >= SHADOW_RADIUS_KM


def _phase_one(topo_unit, sat, sun) -> float:
    """:func:`phase_angles` for one position, in plain floats."""
    tx, ty, tz = (float(s_) - float(p) for s_, p in zip(sun, sat, strict=True))
    norm = math.sqrt(tx * tx + ty * ty + tz * tz)
    ux, uy, uz = (float(c) for c in topo_unit)
    cos = -(tx * ux + ty * uy + tz * uz) / norm
    return math.degrees(math.acos(min(1.0, max(-1.0, cos))))


def _geocentric_sun(t, time_scale: str) -> np.ndarray:
    """Geocentric Sun [km] at one instant; plain floats hit a per-process cache."""
    if isinstance(t, (float, int, np.floating, np.integer)):
        return _sun_at(float(t), time_scale)
    return _sun_at(float(as_epoch(t, time_scale).tt[0]), "tt")


@functools.lru_cache(maxsize=1024)
def _earth_sun_at(jd: float, time_scale: str) -> tuple[np.ndarray, np.ndarray]:
    epoch = as_epoch(jd, time_scale)
    earth, _ = bodies.earth_barycentric(epoch)
    sun = earth + bodies.sun_position(epoch, light_time=False)
    earth, sun = earth[0], sun[0]
    earth.setflags(write=False)  # shared by every caller of the cache
    sun.setflags(write=False)
    return earth, sun


def get_earth_sun_positions(
    t, time_scale: str = "ut1"
) -> tuple[np.ndarray, np.ndarray]:
    """Barycentric positions [km] of the Earth and the Sun (DE440, no light time).

    Kept for callers that difference them; ``sun - earth`` is the geometric
    geocentric Sun.  Results are cached per instant and returned read-only, as
    the old Skyfield-based version also returned cached arrays.
    """
    if type(t) is float:  # the common case, straight to the cache
        return _earth_sun_at(t, time_scale)
    if isinstance(t, (int, np.floating, np.integer)):
        return _earth_sun_at(float(t), time_scale)
    return _earth_sun_at(float(as_epoch(t, time_scale).tt[0]), "tt")


def is_illuminated(sat_gcrs: np.ndarray, julian_date, time_scale: str = "ut1") -> bool:
    """Whether a satellite at GCRS ``sat_gcrs`` [km] is sunlit."""
    sat = np.asarray(sat_gcrs, dtype=float)
    if sat.shape != (3,):
        raise ValueError("sat_gcrs must be a 3-vector")
    sun = _geocentric_sun(julian_date, time_scale)
    return _sunlit_one((float(sat[0]), float(sat[1]), float(sat[2])), sun)


def is_illuminated_vectorized(
    sat_gcrs_list: list[np.ndarray], julian_dates: list[float], time_scale: str = "ut1"
) -> list[bool]:
    """:func:`is_illuminated` for many positions and dates at once."""
    if not sat_gcrs_list:
        return []
    if len(sat_gcrs_list) != len(julian_dates):
        raise ValueError("sat_gcrs_list and julian_dates must have the same length")
    sat = np.asarray(sat_gcrs_list, dtype=float)
    sun = bodies.apparent_sun(as_epoch(np.asarray(julian_dates, float), time_scale))
    sunlit: list[bool] = shadow_mask(sat, sun).tolist()
    return sunlit


def compute_earthsun_norms(julian_dates, time_scale: str = "ut1") -> np.ndarray:
    """Unit geocentric Sun directions (N, 3), computed once per batch."""
    epoch = (
        julian_dates
        if isinstance(julian_dates, Epoch)
        else as_epoch(np.asarray(julian_dates, float), time_scale)
    )
    sun = bodies.apparent_sun(epoch)
    unit: np.ndarray = sun / np.linalg.norm(sun, axis=-1, keepdims=True)
    return unit


def is_illuminated_precomputed(
    sat_gcrs: np.ndarray, earthsun_norms: np.ndarray
) -> np.ndarray:
    """Illumination for positions ``sat_gcrs`` (3, N) with precomputed Sun units."""
    return shadow_mask(np.asarray(sat_gcrs).T, earthsun_norms)


def get_phase_angle(
    topocentric_gcrs_norm: np.ndarray,
    sat_gcrs: np.ndarray,
    julian_date,
    time_scale: str = "ut1",
) -> float:
    """Sun-satellite-observer angle [deg] for one position."""
    sun = _geocentric_sun(julian_date, time_scale)
    return _phase_one(topocentric_gcrs_norm, sat_gcrs, sun)


def is_in_fov(
    ra_points: np.ndarray,
    dec_points: np.ndarray,
    ra_center: float,
    dec_center: float,
    fov_radius: float,
) -> np.ndarray:
    """Determines if a point is in the field of view.

    Args:
        ra (np.ndarray): The right ascension of the points in degrees.
        dec (np.ndarray): The declination of the points in degrees.
        ra_center (float): The right ascension of the center of the field of view in
        degrees.
        dec_center (float): The declination of the center of the field of view in
        degrees.
        fov_radius (float): The radius of the field of view in degrees.

    Returns:
        bool: True if the point is in the field of view, False otherwise.
    """
    ra_pts = np.radians(ra_points)
    dec_pts = np.radians(dec_points)
    ra = np.radians(ra_center)
    dec = np.radians(dec_center)
    dra = ra_pts - ra
    ddec = dec_pts - dec
    a = np.sin(ddec / 2) ** 2 + np.cos(dec) * np.cos(dec_pts) * np.sin(dra / 2) ** 2
    distances = np.degrees(2 * np.arcsin(np.sqrt(np.clip(a, 0, 1))))
    result: np.ndarray = distances < fov_radius
    return result


def angular_separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle angular separation between two points on the sky.

    Uses the haversine formula, so the result stays correct at high
    declination and across the RA 0/360 degree boundary. A flat-sky
    sqrt((ra1 - ra2)**2 + (dec1 - dec2)**2) does neither: it ignores the
    cos(dec) foreshortening in right ascension and blows up when the two
    points straddle RA = 0.

    Args:
        ra1 (float): Right ascension of the first point in degrees.
        dec1 (float): Declination of the first point in degrees.
        ra2 (float): Right ascension of the second point in degrees.
        dec2 (float): Declination of the second point in degrees.

    Returns:
        float: The angular separation in degrees.
    """
    ra1_rad = np.radians(ra1)
    dec1_rad = np.radians(dec1)
    ra2_rad = np.radians(ra2)
    dec2_rad = np.radians(dec2)
    dra = ra1_rad - ra2_rad
    ddec = dec1_rad - dec2_rad
    a = (
        np.sin(ddec / 2) ** 2
        + np.cos(dec1_rad) * np.cos(dec2_rad) * np.sin(dra / 2) ** 2
    )
    return float(np.degrees(2 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))))


def calculate_satellite_observer_relative(
    satellite_position_gcrs: np.ndarray,
    observer_latitude: float,
    observer_longitude: float,
    julian_date,
    time_scale: str = "ut1",
) -> tuple[float, float, float]:
    """Altitude, azimuth [deg] and range [km] of a topocentric GCRS vector.

    The vector is rotated to the ITRS with the full Earth-orientation model
    and projected on the site's east-north-up axes.  (Earlier versions rotated
    by a mean sidereal angle only, ignoring precession: 0.36 deg in 2026.)
    """
    epoch = as_epoch(julian_date, time_scale)
    topo = np.asarray(satellite_position_gcrs, dtype=float).reshape(1, 3)
    itrs = frames.gcrs_to_itrs(epoch).to_itrs(topo)
    site = Site(observer_latitude, observer_longitude, 0.0)
    alt, az, rng = site.alt_az_range(itrs)
    return float(alt[0]), float(az[0]), float(rng[0])
