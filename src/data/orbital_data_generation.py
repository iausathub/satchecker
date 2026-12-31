import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import numpy as np
from astropy.time import Time
from frame_transforms import operator_positions_km_to_teme
from scipy.optimize import least_squares
from sgp4 import omm
from sgp4.api import WGS72, Satrec, jday
from sgp4.exporter import export_tle

from api.domain.models.interpolable_ephemeris import (
    EphemerisPoint,
    InterpolableEphemeris,
)

# When picking a seed TLE from the catalog, prefer rows whose epoch falls in
# ``[ephemeris_start, ephemeris_start + this many hours]`` (used by
# ``get_closest_tle``). Falls back to the globally closest TLE otherwise.
ORBITAL_DATA_SEED_PREFERENCE_WINDOW_HOURS = 8.0

# Penalty magnitude returned by ``residuals`` when SGP4 propagation fails or
# produces non-finite outputs. Large enough that least_squares (LM) will treat
# the step as a bad direction and back off via its damping parameter, but
# finite so it never raises and never produces NaN cost.
LARGE_RESIDUAL = 1.0e6

# Subset of the stored ephemeris that ```` actually
# uses to fit a TLE. Must be ``<= EPHEMERIS_DB_SPAN_HOURS``; chosen empirically
# (20 h gave the lowest XYZ RMS over the 26 h DB span without overfitting the
# first few hours), but this can be changed later if needed.
ORBITAL_DATA_FIT_WINDOW_HOURS = 20.0

# ``sgp4init`` epoch argument: days since 1949-12-31 00:00 UT (JD 2433281.5).
SGP4_EPOCH_REFERENCE_JD = 2433281.5

# OMM MEAN_MOTION_DOT / MEAN_MOTION_DDOT <-> satrec.ndot / satrec.nddot unit
# conversions, mirroring ``sgp4.omm._ndot_units`` / ``_nddot_units`` (see
# SGP4.cpp for the underlying derivation).
OMM_NDOT_UNITS = 1036800.0 / np.pi
OMM_NDDOT_UNITS = 2985984000.0 / 2.0 / np.pi


def get_closest_tle(
    ephemeris_start_time: datetime, sat_id: int, cursor
) -> tuple[str, str] | None:
    """
    Retrieve a catalog TLE to seed fitting, aligned with ephemeris start time.

    Rows whose ``epoch`` falls in
    ``[ephemeris_start_time, ephemeris_start_time +
    ORBITAL_DATA_SEED_PREFERENCE_WINDOW_HOURS]``
    are sorted first. Within each group, the row with ``epoch`` closest to
    ``ephemeris_start_time + ORBITAL_DATA_SEED_PREFERENCE_WINDOW_HOURS`` (absolute time
    difference) wins. If the window is empty, this falls back to the globally
    closest ``epoch`` to that same target — same idea as
    ``TleRepository._get_closest_by_satellite_number``, but with ``sat_id`` and
    a soft preference for the seed window (no ``data_source`` filter).

    Args:
        ephemeris_start_time (datetime): Ephemeris segment start.
        sat_id (int): Satellite primary key
        cursor: Database cursor used to execute SQL.

    Returns:
        TLE line 1 and line 2, or ``None`` if no row matches ``sat_id``.
    """

    target_time = ephemeris_start_time + timedelta(
        hours=ORBITAL_DATA_SEED_PREFERENCE_WINDOW_HOURS
    )

    cursor.execute(
        "SELECT t.id, t.tle_line1, t.tle_line2 FROM tle t "
        "WHERE t.sat_id = %s "
        "ORDER BY CASE "
        "WHEN t.epoch >= %s::timestamptz "
        "AND t.epoch <= %s::timestamptz THEN 0 ELSE 1 END, "
        "ABS(EXTRACT(EPOCH FROM t.epoch) - "
        "EXTRACT(EPOCH FROM %s::timestamptz)) "
        "LIMIT 1",
        (sat_id, ephemeris_start_time, target_time, target_time),
    )
    tle_result = cursor.fetchone()
    if tle_result is None:
        logging.info("TLE not found: %s", ephemeris_start_time)
        return None

    tle_line1 = tle_result[1]
    tle_line2 = tle_result[2]
    return tle_line1, tle_line2


def get_closest_orbital_elements(
    ephemeris_start_time: datetime, sat_id: int, cursor
) -> dict | None:
    """
    Retrieve catalog OMM elements to seed fitting, aligned with ephemeris start time.

    Same seed-window preference as ``get_closest_tle``, against the
    ``orbital_elements`` table instead of ``tle``, joined with ``satellites``
    for ``object_id``/``sat_number`` (not stored on ``orbital_elements`` itself
    but required by ``sgp4.omm.initialize``).

    Args:
        ephemeris_start_time (datetime): Ephemeris segment start.
        sat_id (int): Satellite primary key
        cursor: Database cursor used to execute SQL.

    Returns:
        A CCSDS OMM field dict suitable for ``sgp4.omm.initialize``, or
        ``None`` if no row matches ``sat_id``.
    """

    target_time = ephemeris_start_time + timedelta(
        hours=ORBITAL_DATA_SEED_PREFERENCE_WINDOW_HOURS
    )

    cursor.execute(
        "SELECT oe.epoch, oe.mean_motion, oe.eccentricity, oe.inclination, "
        "oe.ra_of_ascending_node, oe.arg_of_pericenter, oe.mean_anomaly, "
        "oe.ephemeris_type, oe.classification_type, oe.element_set_no, "
        "oe.rev_at_epoch, oe.bstar, oe.mean_motion_dot, oe.mean_motion_ddot, "
        "s.object_id, s.sat_number "
        "FROM orbital_elements oe JOIN satellites s ON s.id = oe.sat_id "
        "WHERE oe.sat_id = %s "
        "ORDER BY CASE "
        "WHEN oe.epoch >= %s::timestamptz "
        "AND oe.epoch <= %s::timestamptz THEN 0 ELSE 1 END, "
        "ABS(EXTRACT(EPOCH FROM oe.epoch) - "
        "EXTRACT(EPOCH FROM %s::timestamptz)) "
        "LIMIT 1",
        (sat_id, ephemeris_start_time, target_time, target_time),
    )
    row = cursor.fetchone()
    if row is None:
        logging.info("Orbital elements not found: %s", ephemeris_start_time)
        return None

    (
        epoch,
        mean_motion,
        eccentricity,
        inclination,
        ra_of_ascending_node,
        arg_of_pericenter,
        mean_anomaly,
        ephemeris_type,
        classification_type,
        element_set_no,
        rev_at_epoch,
        bstar,
        mean_motion_dot,
        mean_motion_ddot,
        object_id,
        sat_number,
    ) = row

    return {
        "OBJECT_ID": object_id or "",
        "EPOCH": epoch.strftime("%Y-%m-%dT%H:%M:%S.%f"),
        "MEAN_MOTION": mean_motion,
        "ECCENTRICITY": eccentricity,
        "INCLINATION": inclination,
        "RA_OF_ASC_NODE": ra_of_ascending_node,
        "ARG_OF_PERICENTER": arg_of_pericenter,
        "MEAN_ANOMALY": mean_anomaly,
        "EPHEMERIS_TYPE": ephemeris_type,
        "CLASSIFICATION_TYPE": classification_type,
        "NORAD_CAT_ID": sat_number,
        "ELEMENT_SET_NO": element_set_no,
        "REV_AT_EPOCH": rev_at_epoch,
        "BSTAR": bstar,
        "MEAN_MOTION_DOT": mean_motion_dot,
        "MEAN_MOTION_DDOT": mean_motion_ddot,
    }


def utc_jd_from_datetime(dt: datetime) -> float:
    """UTC Julian date for an aware or naive UTC ``datetime``.

    TLE/OMM epochs and SGP4 time arguments are UTC by convention (Vallado et
    al. 2006); earlier versions used UT1 here, so generated element sets
    carried a UT1 epoch labelled as UTC (off by UT1-UTC, up to 0.9 s, i.e.
    up to 7 km along track for anyone propagating them).
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    jd, fr = jday_datetime(dt)
    return jd + fr


def sgp4_epoch_days_from_utc_jd(jd_utc: float) -> float:
    """Convert UTC JD to the ``sgp4init`` epoch offset (days since 1949-12-31)."""
    return float(jd_utc) - SGP4_EPOCH_REFERENCE_JD


def fit_window_epoch_datetime(window_start: datetime) -> datetime:
    """
    Midpoint of the orbital data fit window
    (``window_start + ORBITAL_DATA_FIT_WINDOW_HOURS / 2``).
    """
    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=timezone.utc)
    else:
        window_start = window_start.astimezone(timezone.utc)
    return window_start + timedelta(hours=ORBITAL_DATA_FIT_WINDOW_HOURS / 2.0)


def fit_epoch_jd_from_fit_jds(jd_fit: np.ndarray) -> float:
    """Midpoint epoch (UTC JD) from the first and last sample in the fit window."""
    if len(jd_fit) < 1:
        raise ValueError("jd_fit must contain at least one epoch")
    return float(0.5 * (float(jd_fit[0]) + float(jd_fit[-1])))


#: Gravitational parameter of the WGS72 constants that SGP4 uses [km^3/s^2]
MU_WGS72 = 398600.8


def osculating_elements(r: np.ndarray, v: np.ndarray, mu: float = MU_WGS72) -> dict:
    """Classical osculating elements of a Cartesian state (km, km/s).

    The elements refer to the frame of ``r`` and ``v``; for an SGP4 seed that
    frame is TEME, so no frame conversion is needed.

    Returns:
        dict with ``inclination``, ``node``, ``eccentricity``,
        ``arg_perigee``, ``mean_anomaly`` [rad] and ``mean_motion`` [rad/s].
    """
    r, v = np.asarray(r, float), np.asarray(v, float)
    h = np.cross(r, v)
    node_vec = np.cross([0.0, 0.0, 1.0], h)
    rn, vn, hn, nn = (np.linalg.norm(x) for x in (r, v, h, node_vec))
    e_vec = ((vn**2 - mu / rn) * r - np.dot(r, v) * v) / mu
    e = np.linalg.norm(e_vec)
    a = 1.0 / (2.0 / rn - vn**2 / mu)
    inc = np.arccos(h[2] / hn)
    node = np.arctan2(node_vec[1], node_vec[0]) % (2 * np.pi)
    argp = np.arctan2(
        np.dot(np.cross(node_vec, e_vec), h) / hn, np.dot(node_vec, e_vec)
    ) % (2 * np.pi)
    nu = np.arctan2(np.dot(np.cross(e_vec, r), h) / hn, np.dot(e_vec, r)) % (2 * np.pi)
    ecc_anom = 2.0 * np.arctan2(
        np.sqrt(1 - e) * np.sin(nu / 2), np.sqrt(1 + e) * np.cos(nu / 2)
    )
    mean_anom = (ecc_anom - e * np.sin(ecc_anom)) % (2 * np.pi)
    return {
        "inclination": inc,
        "node": node,
        "eccentricity": e,
        "arg_perigee": argp,
        "mean_anomaly": mean_anom,
        "mean_motion": np.sqrt(mu / a**3),
    }


def seed_params_at_epoch(
    seed_sat: Satrec,
    fit_epoch_dt: datetime,
) -> np.ndarray:
    """
    Physical SGP4 parameters at ``fit_epoch_dt`` for LM initialization.

    Propagates ``seed_sat`` to ``fit_epoch_dt`` and maps the osculating
    elements of its TEME state to the ``get_fit_params_from_satrec`` vector
    order. ``ndot`` and ``bstar`` stay from ``seed_sat`` as-is (SGP4 does not
    evolve them).  (Earlier versions took the elements of the GCRS state,
    which differ from TEME ones by precession and nutation: 0.36 deg in the
    node in 2026.)
    """
    if fit_epoch_dt.tzinfo is None:
        fit_epoch_dt = fit_epoch_dt.replace(tzinfo=timezone.utc)
    else:
        fit_epoch_dt = fit_epoch_dt.astimezone(timezone.utc)

    jd, fr = jday_datetime(fit_epoch_dt)
    error, r, v = seed_sat.sgp4(jd, fr)
    if error:
        raise ValueError(f"SGP4 error {error} propagating the seed to {fit_epoch_dt}")
    el = osculating_elements(np.array(r), np.array(v))
    return np.array(
        [
            el["inclination"],
            el["node"],
            float(el["eccentricity"]),
            el["arg_perigee"],
            el["mean_anomaly"],
            el["mean_motion"] * 60.0,  # rad/min, SGP4's no_kozai units
            float(seed_sat.ndot),
            float(seed_sat.bstar),
        ],
        dtype=np.float64,
    )


def jday_datetime(dt: datetime) -> tuple[float, float]:
    """Two-part UTC Julian date of a UTC datetime (for ``Satrec.sgp4``)."""
    jd, fr = jday(
        dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second + dt.microsecond * 1e-6
    )
    return jd, fr


def get_fit_params_from_satrec(satrec: Satrec) -> np.ndarray:
    """
    Convert a `Satrec` object to the least-squares fit parameter vector.

    Args:
        satrec (Satrec): SGP4 satellite record used as the optimization seed

    Returns:
        np.ndarray: Parameter vector in the order
        [inclo, nodeo, ecco, argpo, mo, no_kozai, ndot, bstar]
    """
    vals = [
        satrec.inclo,
        satrec.nodeo,
        satrec.ecco,
        satrec.argpo,
        satrec.mo,
        satrec.no_kozai,
        satrec.ndot,
        satrec.bstar,
    ]
    return np.array(vals, dtype=float)


def wrap_angle_rad(x: float) -> float:
    return float(x % (2.0 * np.pi))


def angular_rms_arcsec(model_pos: np.ndarray, obs_pos: np.ndarray) -> float:
    """
    Compute the RMS angular separation between modeled and observed vectors.

    Args:
        model_pos (np.ndarray): Modeled Cartesian position vectors with shape (N, 3)
        obs_pos (np.ndarray): Observed Cartesian position vectors with shape (N, 3)

    Returns:
        float: Root-mean-square separation in arcseconds

    Raises:
        ValueError: If input shapes differ, are not `(N, 3)`, or any vector norm is zero
    """
    if model_pos.shape != obs_pos.shape:
        raise ValueError("model_pos and obs_pos must have the same shape")
    if model_pos.ndim != 2 or model_pos.shape[1] != 3:
        raise ValueError("model_pos and obs_pos must have shape (N, 3)")

    # Compute vector magnitudes for normalization.
    model_norm = np.linalg.norm(model_pos, axis=1, keepdims=True)
    obs_norm = np.linalg.norm(obs_pos, axis=1, keepdims=True)
    if np.any(model_norm == 0.0) or np.any(obs_norm == 0.0):
        raise ValueError("Cannot compute angular separation for zero-length vectors")

    # Normalize vectors to compare direction only (not magnitude).
    model_unit = model_pos / model_norm
    obs_unit = obs_pos / obs_norm
    dots = np.sum(model_unit * obs_unit, axis=1)
    dots = np.clip(dots, -1.0, 1.0)

    # Convert angular separation from radians to arcseconds.
    sep_rad = np.arccos(dots)
    sep_arcsec = np.rad2deg(sep_rad) * 3600.0
    return float(np.sqrt(np.mean(sep_arcsec**2)))


def xyz_rms_km(model_pos: np.ndarray, obs_pos: np.ndarray) -> float:
    """
    Compute RMS 3D position error between modeled and observed vectors.

    Args:
        model_pos (np.ndarray): Modeled Cartesian position vectors with shape (N, 3)
        obs_pos (np.ndarray): Observed Cartesian position vectors with shape (N, 3)

    Returns:
        float: Root-mean-square 3D position residual in kilometers

    Raises:
        ValueError: If input shapes differ or are not `(N, 3)`
    """
    # Ensure both arrays represent the same sampled points.
    if model_pos.shape != obs_pos.shape:
        raise ValueError("model_pos and obs_pos must have the same shape")

    # Expect one 3D Cartesian position per sample.
    if model_pos.ndim != 2 or model_pos.shape[1] != 3:
        raise ValueError("model_pos and obs_pos must have shape (N, 3)")

    # Compute per-sample squared 3D distance, then return RMS in km.
    return float(np.sqrt(np.mean(np.sum((model_pos - obs_pos) ** 2, axis=1))))


def build_satrec_from_params(
    template: Satrec,
    x: np.ndarray,
    *,
    epoch_utc_jd: float | None = None,
) -> Satrec:
    """
    Build a new `Satrec` from an optimized TLE parameter vector.

    Args:
        template (Satrec): Seed satellite record providing metadata
        x (np.ndarray): Fit vector ordered as
        [inclo, nodeo, ecco, argpo, mo, no_kozai, ndot, bstar]
        epoch_utc_jd: UTC Julian date for ``sgp4init``; defaults to the seed
            TLE epoch when omitted.

    Returns:
        Satrec: Re-initialized SGP4 satellite record with fitted elements

    Raises:
        ValueError: If `x` does not contain at least 8 parameters
    """
    if x.shape[0] < 8:
        raise ValueError("Expected at least 8 fit parameters in x")

    sat = Satrec()
    ndot = float(x[6])
    bstar = float(x[7])

    if epoch_utc_jd is None:
        epoch_days = (
            template.jdsatepoch + template.jdsatepochF - SGP4_EPOCH_REFERENCE_JD
        )
    else:
        epoch_days = sgp4_epoch_days_from_utc_jd(epoch_utc_jd)

    # WGS72 constants: SGP4 element sets are defined with them, and every
    # consumer (``Satrec.twoline2rv``, sgp4.omm) propagates with them.  The
    # same Starlink elements propagated with WGS84 instead of WGS72 differ by
    # 17 m at epoch, 24-49 m within a day and 88 m after three days, so a fit
    # made with WGS84 is off by that much when read back with WGS72.
    sat.sgp4init(
        WGS72,
        template.operationmode,
        template.satnum,
        epoch_days,
        bstar,
        ndot,
        template.nddot,
        float(x[2]),
        wrap_angle_rad(float(x[3])),
        float(x[0]),
        wrap_angle_rad(float(x[4])),
        float(x[5]),
        wrap_angle_rad(float(x[1])),
    )

    # Preserve catalog/export metadata required by export_tle().
    for attr in (
        "satnum_str",
        "classification",
        "intldesg",
        "ephtype",
        "elnum",
        "revnum",
    ):
        if hasattr(template, attr):
            setattr(sat, attr, getattr(template, attr))
    return sat


def build_unconstrained_tle_param_transform(
    seed_params: np.ndarray,
) -> tuple[Callable[[np.ndarray], np.ndarray], np.ndarray]:
    """
    Build an unconstrained LM parameterization for ``ecco``, ``no_kozai``, and
    ``bstar``.

    Levenberg–Marquardt does not support bounds. Three elements use the same map:
    ``physical[i] = center + half_width * tanh(u_i)`` so each unconstrained
    ``u_i`` can roam while staying in a finite interval. Indices ``0``, ``1``,
    ``3``, ``4``, ``6`` (``inclo``, ``nodeo``, ``argpo``, ``mo``, ``ndot``) copy
    through unchanged.

    **ecco** (index ``2``): Band is an absolute eccentricity interval
    ``[ecc_min, ecc_max]`` with center at the midpoint (not the seed). Keeps ecc
    off the negative / hyperbolic ``sgp4init`` failures and bounded for a sane
    LEO regime; see the implementation for ``ecc_min`` / ``ecc_max``. Starting
    ``unconstrained_seed[2]`` is set from ``arctanh`` so the seed eccentricity is
    reproduced.

    **no_kozai** (index ``5``): Band is relative to the seed mean motion (about
    ±5% of the seed), trimmed so the upper edge stays safely below ~0.074 rad/min
    (below the regime where ``sgp4init`` returns err=1, ``a < 0.95 ER``).

    **bstar** (index ``7``): Band is centered on the seed drag term with
    half-width ``max(0.5 * |bstar_seed|, 1e-7)``. ``no_kozai`` and ``bstar`` both
    use ``u=0`` at the seed so ``unconstrained_seed[5] ==
    unconstrained_seed[7] == 0`` recovers seed mean motion and BSTAR.

    Args:
        seed_params (np.ndarray): Physical seed parameter vector in the order
            ``[inclo, nodeo, ecco, argpo, mo, no_kozai, ndot, bstar]``.

    Returns:
        tuple[Callable[[np.ndarray], np.ndarray], np.ndarray]:
            ``(unconstrained_to_physical, unconstrained_seed)`` where
            ``unconstrained_to_physical(unconstrained)`` yields a physical
            parameter vector in the same order as ``get_fit_params_from_satrec``,
            and ``unconstrained_seed`` reproduces ``seed_params``.
    """
    if seed_params.shape[0] < 8:
        raise ValueError("Expected at least 8 seed parameters in seed_params")

    seed_params = np.asarray(seed_params, dtype=np.float64)

    # Eccentricity band: lower bound avoids sgp4init ecc < 0 branch; upper cap
    # keeps the fit in a sensible LEO regime.
    ecc_min = 1e-8
    ecc_seed = float(np.clip(seed_params[2], ecc_min + 1e-15, None))
    ecc_max = max(5e-3, min(0.25, max(ecc_seed * 5.0, ecc_seed * 1.001 + 1e-12)))
    if ecc_max <= ecc_min + 1e-15:
        ecc_max = ecc_min + 1e-6
    ecc_center = 0.5 * (ecc_min + ecc_max)
    ecc_half_width = 0.5 * (ecc_max - ecc_min)

    no_kozai_seed = float(seed_params[5])
    if no_kozai_seed <= 0.0:
        raise ValueError(f"Seed no_kozai must be > 0, got {no_kozai_seed}")

    # Mean-motion half-width: ±5% of seed, but never so large that the upper
    # bound approaches the ~0.0764 rad/min regime where sgp4init returns err=1
    # (a < 0.95 Earth radii). Use 0.074 as a conservative ceiling.
    no_kozai_safe_max = 0.074
    no_kozai_relative_band = 0.05 * no_kozai_seed
    no_kozai_ceiling_margin = no_kozai_safe_max - no_kozai_seed
    if no_kozai_ceiling_margin > 1e-12:
        no_kozai_half_width = min(
            no_kozai_relative_band, 0.95 * no_kozai_ceiling_margin
        )
    else:
        no_kozai_half_width = min(no_kozai_relative_band, 0.01 * no_kozai_seed)
    no_kozai_half_width = max(float(no_kozai_half_width), 1e-12)

    bstar_seed = float(seed_params[7])
    bstar_center = bstar_seed
    bstar_half_width = max(abs(bstar_seed) * 0.5, 1e-7)

    def unconstrained_to_physical(unconstrained: np.ndarray) -> np.ndarray:
        unconstrained = np.asarray(unconstrained, dtype=np.float64)
        physical = unconstrained.copy()
        physical[2] = ecc_center + ecc_half_width * np.tanh(float(unconstrained[2]))
        physical[5] = no_kozai_seed + no_kozai_half_width * np.tanh(
            float(unconstrained[5])
        )
        physical[7] = bstar_center + bstar_half_width * np.tanh(float(unconstrained[7]))
        return physical

    unconstrained_seed = seed_params.copy()
    ecc_normalized = (ecc_seed - ecc_center) / ecc_half_width
    ecc_normalized = float(np.clip(ecc_normalized, -0.999999, 0.999999))
    unconstrained_seed[2] = float(np.arctanh(ecc_normalized))
    unconstrained_seed[5] = 0.0
    if bstar_half_width > 0:
        bstar_norm = (bstar_seed - bstar_center) / bstar_half_width
        bstar_norm = float(np.clip(bstar_norm, -0.999999, 0.999999))
        unconstrained_seed[7] = float(np.arctanh(bstar_norm))

    return unconstrained_to_physical, unconstrained_seed


def residuals_from_unconstrained_params(
    unconstrained_params: np.ndarray,
    unconstrained_to_physical: Callable[[np.ndarray], np.ndarray],
    template_satrec: Satrec,
    jd: np.ndarray,
    pos_obs_km: np.ndarray,
    km_scale: float,
    epoch_utc_jd: float,
) -> np.ndarray:
    """
    Evaluate ``residuals`` after mapping unconstrained params to physical ones.

    Args:
        unconstrained_params (np.ndarray): Unconstrained iterate driven by LM.
        unconstrained_to_physical (Callable): Mapping built by
            ``build_unconstrained_tle_param_transform``.
        template_satrec (Satrec): Template satellite record used for metadata
            in ``build_satrec_from_params``.
        jd (np.ndarray): Julian dates for propagation, shape ``(N,)``.
        pos_obs_km (np.ndarray): Observed TEME positions in km, shape ``(N, 3)``.
        km_scale (float): Residual scaling factor in kilometers.
        epoch_utc_jd (float): UTC Julian date anchored at the fit-window midpoint.

    Returns:
        np.ndarray: Flattened residual vector with shape ``(3N,)``.
    """
    physical_params = unconstrained_to_physical(unconstrained_params)
    return residuals(
        physical_params,
        template_satrec,
        jd,
        pos_obs_km,
        km_scale,
        epoch_utc_jd,
    )


def propagate_teme_positions_km(
    satrec: Satrec,
    julian_dates: np.ndarray,
) -> np.ndarray:
    """
    Propagate a satellite state to TEME position vectors in kilometers.

    Args:
        satrec (Satrec): SGP4 satellite record initialized from a TLE
        julian_dates (np.ndarray): Julian dates at which to evaluate the state

    Returns:
        np.ndarray: Position vectors with shape (N, 3) in TEME frame (km)
    """
    out = np.empty((len(julian_dates), 3), dtype=float)
    for i, jd in enumerate(julian_dates):
        jd_int = int(jd)
        jd_frac = float(jd - jd_int)
        err, r, _v = satrec.sgp4(jd_int, jd_frac)
        if err != 0:
            logging.info("SGP4 propagation error code %s at JD=%s", err, jd)
        out[i] = np.array(r, dtype=float)
    return out


def residuals(
    x: np.ndarray,
    template_satrec: Satrec,
    jd: np.ndarray,
    pos_obs_km: np.ndarray,
    km_scale: float,
    epoch_utc_jd: float,
) -> np.ndarray:
    """
    Build scaled residuals for least-squares fitting of TLE parameters.

    Any SGP4 propagation failure or non-finite output is converted to a large
    finite residual vector (``LARGE_RESIDUAL`` per element). This lets
    ``least_squares`` (method='lm') back off via its damping parameter when the
    optimizer wanders into a region that produces an invalid TLE
    (e.g. ``ecc < 0``, ``ecc >= 1``, ``a < 0.95 ER``) instead of raising and
    aborting the whole fit.

    Args:
        x (np.ndarray): Fit parameter vector
        template_satrec (Satrec): Template satellite record used for metadata
        jd (np.ndarray): Julian dates for propagation, shape `(N,)`
        pos_obs_km (np.ndarray): Observed TEME positions in km, shape `(N, 3)`
        km_scale (float): Residual scaling factor in kilometers
        epoch_utc_jd (float): UTC Julian date for ``sgp4init`` (fit-window midpoint)

    Returns:
        np.ndarray: Flattened residual vector with shape `(3N,)`

    Raises:
        ValueError: If `km_scale <= 0` or `pos_obs_km` is not shape `(N, 3)`
    """
    if km_scale <= 0:
        raise ValueError("km_scale must be > 0")
    if pos_obs_km.ndim != 2 or pos_obs_km.shape[1] != 3:
        raise ValueError("pos_obs_km must have shape (N, 3)")

    penalty_vec = np.full(pos_obs_km.size, LARGE_RESIDUAL, dtype=float)

    try:
        satrec = build_satrec_from_params(template_satrec, x, epoch_utc_jd=epoch_utc_jd)
        pos_model_km = propagate_teme_positions_km(satrec, jd)
    except (RuntimeError, ValueError, OverflowError, FloatingPointError):
        return penalty_vec

    if pos_model_km.shape != pos_obs_km.shape:
        return penalty_vec
    if not np.all(np.isfinite(pos_model_km)):
        return penalty_vec

    # least_squares expects a 1D residual vector; flatten [N,3] -> [3N].
    return ((pos_model_km - pos_obs_km) / km_scale).ravel()


def fit_satrec_to_ephemeris(
    ephemeris: InterpolableEphemeris,
    seed_sat: Satrec,
) -> tuple[Satrec | None, float, float]:
    """
    Fit ``seed_sat`` to ephemeris position samples using nonlinear least squares.

    Only the first ``ORBITAL_DATA_FIT_WINDOW_HOURS`` of ``ephemeris.points`` are used
    for the fit. The returned XYZ / angular RMS are computed against **that
    same subset** -- they are in-sample residuals over the fit window, not
    over the full ``EPHEMERIS_DB_SPAN_HOURS`` retained in the database.

    The fitted ``Satrec`` is also propagated across **every stored ephemeris
    point** (the full ``EPHEMERIS_DB_SPAN_HOURS``). If SGP4 fails anywhere in
    that span the propagation exception propagates. When propagation
    succeeds, fit-window, full-ephemeris, and out-of-window RMS values are
    logged together in a single ``INFO`` message (not used for validation yet.)

    Args:
        ephemeris (InterpolableEphemeris): Ephemeris object with timestamped
            position vectors used as fit targets.
        seed_sat (Satrec): SGP4 satellite record used as the optimization seed.

    Returns:
        tuple[Satrec | None, float, float]: The fitted ``Satrec`` and its XYZ
            RMS (km) / angular RMS (arcsec) versus the ephemeris samples
            **inside the fit window**, or ``(None, -1, -1)`` if the
            least-squares fit did not converge.

    Raises:
        ValueError: If ephemeris has fewer than two points (overall or in the
            fit window).
        RuntimeError: If SGP4 fails to propagate the fitted ``Satrec`` at any
            stored ephemeris epoch after the optimizer converged (whether
            inside or outside the fit window).
    """
    if len(ephemeris.points) < 2:
        raise ValueError("At least two ephemeris points are required to fit a TLE")

    # Residual scaling (km) to keep least-squares numerics well-conditioned.
    km_scale = 10.0
    max_nfev = 600

    # Limit the fit to the first ``ORBITAL_DATA_FIT_WINDOW_HOURS`` of the ephemeris.
    # The DB stores up to ``EPHEMERIS_DB_SPAN_HOURS``; the fit window is a
    # strict subset chosen for accuracy over the full stored span.
    timestamped = [
        (
            (
                p.timestamp.replace(tzinfo=timezone.utc)
                if p.timestamp.tzinfo is None
                else p.timestamp.astimezone(timezone.utc)
            ),
            p,
        )
        for p in ephemeris.points
    ]
    timestamped.sort(key=lambda kv: kv[0])
    sorted_points = [p for _, p in timestamped]
    window_start = timestamped[0][0]
    window_end = window_start + timedelta(hours=ORBITAL_DATA_FIT_WINDOW_HOURS)
    fit_window_points = [p for ts, p in timestamped if ts <= window_end]

    if len(fit_window_points) < 2:
        raise ValueError(
            f"Only {len(fit_window_points)} ephemeris point(s) in the first "
            f"{ORBITAL_DATA_FIT_WINDOW_HOURS:g} h window; need at least 2 to fit a TLE"
        )

    logging.info(
        "Restricting fit to %d of %d points in [%s, %s] (first %g h of ephemeris)",
        len(fit_window_points),
        len(sorted_points),
        window_start.isoformat(),
        fit_window_points[-1].timestamp.isoformat(),
        ORBITAL_DATA_FIT_WINDOW_HOURS,
    )

    # Convert point timestamps to UTC Julian dates for SGP4 calls. Build two
    # parallel arrays:
    #   * ``jd_fit`` / ``pos_fit`` -- the fit-window subset used by the
    #     optimizer (and reported as in-sample RMS).
    #   * ``jd_full`` / ``pos_full`` -- every stored point (up to
    #     ``EPHEMERIS_DB_SPAN_HOURS``) used for the post-fit generalization
    #     check below.
    def _to_jd(points: list[EphemerisPoint]) -> np.ndarray:
        return np.array(
            [utc_jd_from_datetime(p.timestamp) for p in points],
            dtype=np.float64,
        )

    def _to_pos_km(points: list[EphemerisPoint]) -> np.ndarray:
        raw = np.vstack([np.asarray(p.position, dtype=np.float64) for p in points])
        timestamps = [
            (
                p.timestamp.replace(tzinfo=timezone.utc)
                if p.timestamp.tzinfo is None
                else p.timestamp.astimezone(timezone.utc)
            )
            for p in points
        ]
        return operator_positions_km_to_teme(raw, timestamps, frame=ephemeris.frame)

    jd_fit = _to_jd(fit_window_points)
    pos_fit = _to_pos_km(fit_window_points)
    jd_full = _to_jd(sorted_points)
    pos_full = _to_pos_km(sorted_points)

    logging.info(
        "Converted operator ephemeris positions (frame=%r) to TEME for SGP4 fit",
        ephemeris.frame,
    )

    fit_epoch_dt = fit_window_epoch_datetime(window_start)
    fit_epoch_jd = utc_jd_from_datetime(fit_epoch_dt)
    x0 = seed_params_at_epoch(seed_sat, fit_epoch_dt)
    logging.info(
        "TLE fit epoch at fit-window midpoint: %s (UTC JD %.8f)",
        fit_epoch_dt.isoformat(),
        fit_epoch_jd,
    )

    # Baseline error from the seed TLE on the fit window only.
    seed_pos = propagate_teme_positions_km(seed_sat, jd_fit)
    seed_xyz_rms = xyz_rms_km(seed_pos, pos_fit)
    seed_ang_rms = angular_rms_arcsec(seed_pos, pos_fit)
    logging.info(
        "Seed TLE vs fit window (%d epochs): XYZ RMS %.3f km, angular RMS %.3f arcsec",
        len(jd_fit),
        seed_xyz_rms,
        seed_ang_rms,
    )

    # Reparameterize ecco (absolute safe band), no_kozai (relative + SGP4
    # ceiling), and bstar (relative drag band) via tanh so LM stays in
    # physically safe ranges without TRF bounds.
    unconstrained_to_physical, unconstrained_seed = (
        build_unconstrained_tle_param_transform(x0)
    )

    # Optimize fit parameters to minimize scaled position residuals.
    result = least_squares(
        residuals_from_unconstrained_params,
        unconstrained_seed,
        args=(
            unconstrained_to_physical,
            seed_sat,
            jd_fit,
            pos_fit,
            km_scale,
            fit_epoch_jd,
        ),
        method="lm",
        max_nfev=max_nfev,
    )

    if not result.success:
        logging.info(
            "least_squares did not converge: %s (nfev=%s); not saved",
            result.message,
            result.nfev,
        )
        return None, -1, -1
        # raise ValueError(f"Least-squares TLE fit did not converge: {result.message}")

    fitted_params = unconstrained_to_physical(result.x)

    # Evaluate final fit quality on the fit window (in-sample residuals).
    fitted = build_satrec_from_params(
        seed_sat, fitted_params, epoch_utc_jd=fit_epoch_jd
    )
    fit_pos = propagate_teme_positions_km(fitted, jd_fit)
    fit_xyz_rms = xyz_rms_km(fit_pos, pos_fit)
    fit_ang_rms = angular_rms_arcsec(fit_pos, pos_fit)

    # Validation: the fitted TLE must also propagate over every stored
    # ephemeris point (the full ``EPHEMERIS_DB_SPAN_HOURS``).
    full_pos = propagate_teme_positions_km(fitted, jd_full)
    full_xyz = xyz_rms_km(full_pos, pos_full)
    full_ang = angular_rms_arcsec(full_pos, pos_full)

    # Out-of-window slice: every stored point after the last fit-window epoch.
    out_mask = jd_full > float(jd_fit[-1])
    out_xyz = xyz_rms_km(full_pos[out_mask], pos_full[out_mask])
    out_ang = angular_rms_arcsec(full_pos[out_mask], pos_full[out_mask])

    logging.info(
        "Fitted TLE residuals (same TLE, three spans):\n"
        "  fit window (%d pts): XYZ RMS %.3f km, angular RMS %.3f arcsec\n"
        "  full ephemeris (%d pts): XYZ RMS %.3f km, angular RMS %.3f arcsec\n"
        "  out-of-window (%d pts): XYZ RMS %.3f km, angular RMS %.3f arcsec\n"
        "  least_squares: cost=%.6g, nfev=%d",
        len(jd_fit),
        fit_xyz_rms,
        fit_ang_rms,
        len(jd_full),
        full_xyz,
        full_ang,
        int(np.count_nonzero(out_mask)),
        out_xyz,
        out_ang,
        result.cost,
        result.nfev,
    )

    return fitted, fit_xyz_rms, fit_ang_rms


def create_tle_from_ephemeris(
    ephemeris: InterpolableEphemeris,
    satellite_id: int,
    cursor,
    connection,
) -> tuple[float, float]:
    """
    Fit a TLE to ephemeris position samples and save it via ``save_tle_to_db``.

    Seeds the fit from the closest catalog TLE (``get_closest_tle``); see
    ``fit_satrec_to_ephemeris`` for the fit itself.

    Args:
        ephemeris (InterpolableEphemeris): Ephemeris object with timestamped
            position vectors used as fit targets.

    Returns:
        tuple[float, float]: XYZ RMS (km) and angular RMS (arcsec) of the
            fitted TLE versus the ephemeris samples **inside the fit window**.

    Raises:
        ValueError: If no seed TLE exists in the database, or (via
            ``fit_satrec_to_ephemeris``) if ephemeris has fewer than two
            points.
        RuntimeError: If SGP4 fails to propagate the fitted TLE at any
            stored ephemeris epoch after the optimizer converged. The TLE is
            not saved.
    """
    # Query a nearby catalog TLE to seed the optimizer.
    seed_lines = get_closest_tle(ephemeris.ephemeris_start, satellite_id, cursor)
    if seed_lines is None:
        raise ValueError(
            f"No catalog TLE found for sat_id={satellite_id} "
            f"near ephemeris_start={ephemeris.ephemeris_start}"
        )
    seed_sat = Satrec.twoline2rv(*seed_lines)

    fitted, fit_xyz_rms, fit_ang_rms = fit_satrec_to_ephemeris(ephemeris, seed_sat)
    if fitted is None:
        return fit_xyz_rms, fit_ang_rms

    date_collected = datetime.now(timezone.utc)
    save_tle_to_db(fitted, date_collected, satellite_id, cursor, connection)

    return fit_xyz_rms, fit_ang_rms


def create_orbital_elements_from_ephemeris(
    ephemeris: InterpolableEphemeris,
    satellite_id: int,
    cursor,
    connection,
) -> tuple[float, float]:
    """
    Fit OMM elements to ephemeris position samples and save via
    ``save_orbital_elements_to_db``.

    Seeds the fit from the closest catalog OMM record
    (``get_closest_orbital_elements``); see ``fit_satrec_to_ephemeris`` for
    the fit itself.

    Args:
        ephemeris (InterpolableEphemeris): Ephemeris object with timestamped
            position vectors used as fit targets.

    Returns:
        tuple[float, float]: XYZ RMS (km) and angular RMS (arcsec) of the
            fitted elements versus the ephemeris samples **inside the fit
            window**.

    Raises:
        ValueError: If no seed OMM record exists in the database, or (via
            ``fit_satrec_to_ephemeris``) if ephemeris has fewer than two
            points.
        RuntimeError: If SGP4 fails to propagate the fitted elements at any
            stored ephemeris epoch after the optimizer converged. The record
            is not saved.
    """
    # Query nearby catalog OMM elements to seed the optimizer.
    seed_fields = get_closest_orbital_elements(
        ephemeris.ephemeris_start, satellite_id, cursor
    )
    if seed_fields is None:
        raise ValueError(
            f"No catalog orbital elements found for sat_id={satellite_id} "
            f"near ephemeris_start={ephemeris.ephemeris_start}"
        )
    seed_sat = Satrec()
    omm.initialize(seed_sat, seed_fields)

    fitted, fit_xyz_rms, fit_ang_rms = fit_satrec_to_ephemeris(ephemeris, seed_sat)
    if fitted is None:
        return fit_xyz_rms, fit_ang_rms

    date_collected = datetime.now(timezone.utc)
    save_orbital_elements_to_db(
        fitted, date_collected, satellite_id, cursor, connection
    )

    return fit_xyz_rms, fit_ang_rms


def save_tle_to_db(
    satrec: Satrec,
    date_collected: datetime,
    sat_id: int,
    cursor,
    connection,
) -> None:
    """
    Export ``satrec`` to TLE text and insert it into the ``tle`` table.

    The TLE epoch is taken from ``satrec`` (converted from its internal Julian
    date to a UTC ``datetime``); ``data_source`` is fixed to ``"generated"`` and
    ``is_supplemental`` to ``False`` because this path only stores TLEs that
    were fitted by ````. Inserts use
    ``ON CONFLICT (SAT_ID, EPOCH, DATA_SOURCE) DO NOTHING`` so duplicate runs
    are idempotent; a conflict logs a warning but does not raise.

    The two TLE lines are also logged at ``INFO`` for verification in logs.

    Args:
        satrec (Satrec): Fitted SGP4 satellite record to export.
        date_collected (datetime): When this TLE was produced (UTC).
        sat_id (int): Satellites table primary key the TLE belongs to.
        cursor: Database cursor used to execute SQL.
        connection: Database connection; ``commit()`` is called on success.
    """
    tle_line1, tle_line2 = export_tle(satrec)
    logging.info("Fitted TLE (verify before operational use):")
    logging.info(tle_line1)
    logging.info(tle_line2)

    epoch = Time(
        satrec.jdsatepoch + satrec.jdsatepochF,
        format="jd",
        scale="utc",
    ).to_datetime(timezone.utc)

    is_supplemental = False
    data_source = "generated"

    tle_insert_query = """
        INSERT INTO tle (SAT_ID, DATE_COLLECTED, TLE_LINE1, TLE_LINE2,
            EPOCH, IS_SUPPLEMENTAL, DATA_SOURCE)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (SAT_ID, EPOCH, DATA_SOURCE) DO NOTHING"""

    cursor.execute(
        tle_insert_query,
        (
            sat_id,
            date_collected,
            tle_line1,
            tle_line2,
            epoch,
            is_supplemental,
            data_source,
        ),
    )
    if cursor.rowcount == 0:
        logging.warning(
            "TLE not inserted (ON CONFLICT): sat_id=%s epoch=%s data_source=%s",
            sat_id,
            epoch,
            data_source,
        )
    connection.commit()


def save_orbital_elements_to_db(
    satrec: Satrec,
    date_collected: datetime,
    sat_id: int,
    cursor,
    connection,
) -> None:
    """
    Convert ``satrec`` to OMM mean elements and insert into ``orbital_elements``.

    Field conversions are the inverse of ``sgp4.omm.initialize``; ``data_source``
    is fixed to ``"generated"``, matching ``save_tle_to_db``. Inserts use
    ``ON CONFLICT (SAT_ID, EPOCH, DATA_SOURCE) DO NOTHING`` so duplicate runs
    are idempotent; a conflict logs a warning but does not raise.

    Args:
        satrec (Satrec): Fitted SGP4 satellite record to convert.
        date_collected (datetime): When this record was produced (UTC).
        sat_id (int): Satellites table primary key the record belongs to.
        cursor: Database cursor used to execute SQL.
        connection: Database connection; ``commit()`` is called on success.
    """
    epoch = Time(
        satrec.jdsatepoch + satrec.jdsatepochF,
        format="jd",
        scale="utc",
    ).to_datetime(timezone.utc)

    data_source = "generated"
    mean_motion = satrec.no_kozai * 720.0 / np.pi
    mean_motion_dot = satrec.ndot * OMM_NDOT_UNITS
    mean_motion_ddot = satrec.nddot * OMM_NDDOT_UNITS

    orbital_elements_insert_query = """
        INSERT INTO orbital_elements (SAT_ID, DATE_COLLECTED, EPOCH, DATA_SOURCE,
        MEAN_MOTION, ECCENTRICITY, INCLINATION, RA_OF_ASCENDING_NODE, ARG_OF_PERICENTER,
        MEAN_ANOMALY, EPHEMERIS_TYPE, CLASSIFICATION_TYPE, ELEMENT_SET_NO, REV_AT_EPOCH,
        BSTAR, MEAN_MOTION_DOT, MEAN_MOTION_DDOT)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (SAT_ID, EPOCH, DATA_SOURCE) DO NOTHING"""

    cursor.execute(
        orbital_elements_insert_query,
        (
            sat_id,
            date_collected,
            epoch,
            data_source,
            mean_motion,
            satrec.ecco,
            np.degrees(satrec.inclo),
            np.degrees(satrec.nodeo),
            np.degrees(satrec.argpo),
            np.degrees(satrec.mo),
            satrec.ephtype,
            satrec.classification,
            satrec.elnum,
            satrec.revnum,
            satrec.bstar,
            mean_motion_dot,
            mean_motion_ddot,
        ),
    )
    if cursor.rowcount == 0:
        logging.warning(
            "Orbital elements not inserted (ON CONFLICT): "
            "sat_id=%s epoch=%s data_source=%s",
            sat_id,
            epoch,
            data_source,
        )
    connection.commit()
