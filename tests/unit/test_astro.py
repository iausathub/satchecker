# ruff: noqa: S101
"""Validation of api.astro against ERFA (the IAU SOFA library), astropy and jplephem.

Tolerances are those of the implementation, not of the physics: given the
same inputs the routines reproduce SOFA to micro-arcseconds and nanoseconds.
"""

import re
from datetime import datetime, timedelta, timezone

import erfa
import numpy as np
import pytest
from sgp4.api import Satrec

from api.astro import Epoch, Geometry, SGP4Satellite, Site, bodies, frames, observe
from api.astro.eop import ARCSEC
from api.astro.observer import geodetic_to_itrs, itrs_to_geodetic
from api.astro.timescales import (
    DAY_S,
    MJD0,
    leap_seconds,
    tai_to_utc,
    tdb_minus_tt,
    utc_jd_to_datetime,
    utc_to_tai,
)

UAS = ARCSEC * 1e-6  # one micro-arcsecond in radians
ISS_L1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
ISS_L2 = "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000"
TT_DATES = np.linspace(2447892.5, 2462502.5, 97)  # 1990 - 2030


# --------------------------------------------------------------------------
# Time scales
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "jd",
    [
        2437300.5 + 0.3,  # 1961, rate-based TAI-UTC
        2441317.5 - 0.2,  # the day before the 1972 change of definition
        2457753.5 + 0.99999,  # 2016-12-31 23:59:59.1 (leap-second day)
        2457754.5 + 0.25,  # 2017-01-01 06:00
        2461402.75,
    ],
)
def test_utc_to_tai_matches_sofa(jd):
    t1, t2 = utc_to_tai(np.array([jd]), np.array([0.0]))
    s1, s2 = erfa.utctai(jd, 0.0)
    assert ((t1[0] - s1) + (t2[0] - s2)) * DAY_S == pytest.approx(0.0, abs=1e-9)
    u1, u2 = tai_to_utc(t1, t2)
    assert ((u1[0] - jd) + u2[0]) * DAY_S == pytest.approx(0.0, abs=1e-9)


def test_leap_second_tables_agree():
    table = leap_seconds()
    assert table.delta_at(np.array([57754.0]))[0] == 37.0
    assert table.delta_at(np.array([57753.9]))[0] == 36.0
    assert table.expires_mjd is None or table.expires_mjd > 57754


def test_tdb_minus_tt_matches_sofa():
    tt = TT_DATES
    ours = tdb_minus_tt(tt, np.zeros_like(tt))
    sofa = np.array([erfa.dtdb(t, 0.0, 0.0, 0.0, 0.0, 0.0) for t in tt])
    assert np.max(np.abs(ours - sofa)) < 10e-6  # 10 microseconds


def test_utc_and_ut1_readings_differ_by_ut1_minus_utc():
    jd = 2461402.75
    utc = Epoch.from_jd(jd, "utc")
    ut1 = Epoch.from_jd(jd, "ut1")
    dut1 = utc.eop.ut1_minus_utc(utc)[0]
    assert ((utc.tt1 - ut1.tt1) + (utc.tt2 - ut1.tt2))[0] * DAY_S == pytest.approx(
        dut1, abs=1e-6
    )
    # and UT1 round-trips
    assert ut1.jd("ut1")[0] == pytest.approx(jd, abs=1e-10)


def test_datetime_round_trip_keeps_microseconds():
    dt = datetime(2025, 10, 10, 19, 37, 42, 123456, tzinfo=timezone.utc)
    back = Epoch.from_datetime(dt).to_datetime()[0]
    assert abs(back - dt) < timedelta(microseconds=2)
    assert utc_jd_to_datetime(2451544.5, 0.5) == datetime(
        2000, 1, 1, 12, tzinfo=timezone.utc
    )


# --------------------------------------------------------------------------
# Earth orientation
# --------------------------------------------------------------------------
def test_eop_reproduces_table_rows():
    eop = Epoch.from_jd(2460000.5, "utc").eop
    i = len(eop.mjd) // 2
    mjd_tai = eop.mjd[i] + eop.tai_minus_utc[i] / DAY_S  # 0h UTC of row i
    assert eop.ut1_minus_tai(np.array([mjd_tai]))[0] == pytest.approx(
        eop.ut1_tai[i], abs=1e-9
    )
    xp, yp = eop.polar_motion(np.array([mjd_tai]))
    assert xp[0] == pytest.approx(eop.xp[i], abs=1e-15)


# --------------------------------------------------------------------------
# Frames
# --------------------------------------------------------------------------
def test_cip_series_matches_sofa_xy06_and_s06():
    t = (TT_DATES - 2451545.0) / 36525.0
    x, y, s = frames.cip_xys_series(t)
    xs, ys = np.array([erfa.xy06(a, 0.0) for a in TT_DATES]).T
    ss = np.array(
        [erfa.s06(a, 0.0, xx, yy) for a, xx, yy in zip(TT_DATES, xs, ys, strict=True)]
    )
    assert np.max(np.abs(x - xs)) < 0.01 * UAS
    assert np.max(np.abs(y - ys)) < 0.01 * UAS
    assert np.max(np.abs(s - ss)) < 0.01 * UAS


def test_cip_interpolation_matches_series():
    epoch = Epoch.from_jd(2461402.5 + np.arange(0, 3, 1 / 1440), "tt")
    xi, yi, si = frames.cip_xys(epoch)
    xd, yd, sd = frames.cip_xys_series(epoch.tt_centuries)
    for a, b in ((xi, xd), (yi, yd), (si, sd)):
        assert np.max(np.abs(a - b)) < 0.005 * UAS  # measured 0.0009 uas


def test_rotations_match_sofa():
    u1, u2 = np.full(5, 2461403.0), np.linspace(0.0, 1.0, 5)
    era = np.array([erfa.era00(a, b) for a, b in zip(u1, u2, strict=False)])
    gmst = np.array([erfa.gmst82(a, b) for a, b in zip(u1, u2, strict=False)])
    assert np.max(np.abs(frames.earth_rotation_angle(u1, u2) - era)) < 1e-12
    assert np.max(np.abs(frames.gmst82(u1, u2) - gmst)) < 1e-12
    rb, _, _ = erfa.bp00(2451545.0, 0.0)
    assert np.max(np.abs(frames.GCRS_TO_EME2000 - rb)) < 1e-15
    w = frames.polar_motion_matrix(
        np.array([1e-6]), np.array([-2e-6]), np.array([3e-9])
    )
    assert np.max(np.abs(w[0] - erfa.pom00(1e-6, -2e-6, 3e-9))) < 1e-15


def test_gcrs_to_itrs_matches_sofa_c2tcio():
    """Same X, Y, s, ERA and polar motion through SOFA's own assembly."""
    epoch = Epoch.from_jd(np.array([2458849.5, 2461402.75]), "utc")
    rot = frames.gcrs_to_itrs(epoch)
    eop = epoch.eop
    mjd_tai = epoch.tai[0] - MJD0 + epoch.tai[1]
    x, y, s = frames.cip_xys(epoch)
    dx, dy = eop.pole_offsets(mjd_tai)
    xp, yp = eop.polar_motion(mjd_tai)
    for k in range(len(epoch)):
        rc2i = erfa.c2ixys(x[k] + dx[k], y[k] + dy[k], s[k])
        era = erfa.era00(epoch.ut1[0][k], epoch.ut1[1][k])
        sp = erfa.sp00(epoch.tt1[k], epoch.tt2[k])
        rpom = erfa.pom00(xp[k], yp[k], sp)
        assert np.max(np.abs(rot.matrix[k] - erfa.c2tcio(rc2i, era, rpom))) < 1e-14


def test_eme2000_round_trip():
    r = np.array([[7000.0, -1200.0, 300.0]])
    assert np.allclose(frames.gcrs_to_eme2000(frames.eme2000_to_gcrs(r)), r, atol=1e-9)
    # the bias is a 23 mas rotation: about 1 m at 7000 km
    shift = np.linalg.norm(frames.eme2000_to_gcrs(r) - r)
    assert 0.3e-3 < shift < 1.2e-3


# --------------------------------------------------------------------------
# Observer
# --------------------------------------------------------------------------
def test_geodetic_round_trip_matches_sofa():
    lat, lon, h = -30.16606, -70.81489, 2215.0
    r = geodetic_to_itrs(lat, lon, h)
    ref = erfa.gd2gc(1, np.radians(lon), np.radians(lat), h) / 1000.0
    assert np.max(np.abs(r - ref)) < 1e-9
    la, lo, hh = itrs_to_geodetic(np.array([[7000.0, 100.0, 3000.0]]))
    elong, phi, hgt = erfa.gc2gd(1, np.array([7000e3, 100e3, 3000e3]))
    assert la[0] == pytest.approx(np.degrees(phi), abs=1e-10)
    assert lo[0] == pytest.approx(np.degrees(elong), abs=1e-12)
    assert hh[0] == pytest.approx(hgt / 1000.0, abs=1e-7)


# --------------------------------------------------------------------------
# Satellites
# --------------------------------------------------------------------------
def test_teme_to_gcrs_matches_astropy():
    astropy = pytest.importorskip("astropy.coordinates")
    import astropy.units as u
    from astropy.time import Time

    sat = SGP4Satellite.from_tle(ISS_L1, ISS_L2)
    jd = (
        sat.satrec.jdsatepoch + sat.satrec.jdsatepochF + np.arange(0, 3600, 600) / DAY_S
    )
    epoch = Epoch.from_jd(jd, "utc")
    r, v, _ = sat.teme(epoch)
    ours, _, _ = sat.gcrs(epoch)
    t = Time(jd, format="jd", scale="utc")
    ref = (
        astropy.TEME(astropy.CartesianRepresentation(r.T * u.km), obstime=t)
        .transform_to(astropy.GCRS(obstime=t))
        .cartesian.xyz.to(u.km)
        .value.T
    )
    # astropy interpolates its own IERS tables linearly: centimetres at most
    assert np.max(np.linalg.norm(ours - ref, axis=1)) < 0.05e-3 * 1e3


def test_sgp4_elapsed_time_spans_leap_second():
    """A TLE with an epoch before a leap second is propagated over the real
    elapsed time: one second more than the UTC Julian-date difference."""
    sat = Satrec.twoline2rv(
        "1 25544U 98067A   16366.50000000  .00016717  00000-0  10270-3 0  9006",
        "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1009",
    )
    ours = SGP4Satellite(sat)
    after = Epoch.from_jd(2457755.0, "utc")  # 2017-01-01 12:00 UTC
    r, _, _ = ours.teme(after)
    e, r_naive, _ = sat.sgp4(2457755.0, 0.0)  # UTC JD difference: 1 s short
    e, r_true, _ = sat.sgp4(2457755.0, 1.0 / DAY_S)
    assert np.linalg.norm(r[0] - np.array(r_true)) < 1e-6
    assert np.linalg.norm(r[0] - np.array(r_naive)) > 5.0  # km


def test_radec_rates_match_finite_differences():
    sat = SGP4Satellite.from_tle(ISS_L1, ISS_L2)
    site = Site(32.0, -111.0, 2000.0)
    frac = sat.satrec.jdsatepochF + 0.01
    h = 0.05 / DAY_S  # two-part dates: a single float JD resolves only 40 us
    epoch = Epoch.from_jd(
        np.full(3, sat.satrec.jdsatepoch), "utc", np.array([frac - h, frac, frac + h])
    )
    obs = observe(sat, site, epoch)
    ra, dec = obs.radec
    dra, ddec = obs.radec_rates
    fd_ra = (
        ((ra[2] - ra[0] + 180) % 360 - 180) / (2 * 0.05) * np.cos(np.radians(dec[1]))
    )
    fd_dec = (dec[2] - dec[0]) / (2 * 0.05)
    assert dra[1] == pytest.approx(fd_ra, abs=1e-6)
    assert ddec[1] == pytest.approx(fd_dec, abs=1e-6)


def test_light_time_moves_leo_by_arcseconds():
    sat = SGP4Satellite.from_tle(ISS_L1, ISS_L2)
    site = Site(32.0, -111.0, 2000.0)
    epoch = Epoch.from_jd(sat.satrec.jdsatepoch + sat.satrec.jdsatepochF, "utc")
    geo = Geometry.at(site, epoch)
    a = observe(sat, geo)
    b = observe(sat, geo, light_time=True)
    tau = a.range_km[0] / 299792.458
    moved = (
        np.degrees(np.arccos(np.clip(np.sum(a.unit_vector * b.unit_vector), -1, 1)))
        * 3600
    )
    # the satellite moves (relative to the site) by tau * v_perp
    v_perp = np.linalg.norm(np.cross(a.topo_velocity[0], a.unit_vector[0]))
    assert moved == pytest.approx(
        np.degrees(tau * v_perp / a.range_km[0]) * 3600, rel=0.05
    )


# --------------------------------------------------------------------------
# JPL ephemeris
# --------------------------------------------------------------------------
def test_spk_matches_jplephem():
    jplephem = pytest.importorskip("jplephem.spk")
    eph = bodies.ephemeris()
    kernel = jplephem.SPK.open(str(eph.path))
    tdb = np.linspace(2440000.5, 2470000.5, 50)
    for target, center in [(10, 0), (3, 0), (399, 3), (301, 3)]:
        ours, vel = eph.position_velocity(target, center, tdb)
        ref, ref_v = kernel[center, target].compute_and_differentiate(tdb)
        assert np.max(np.abs(ours - ref.T)) < 1e-3  # 1 m
        assert np.max(np.abs(vel - ref_v.T / DAY_S)) < 1e-9


def test_sun_and_moon_distances():
    epoch = Epoch.from_jd(np.linspace(2451545.0, 2461545.0, 20), "tt")
    sun = np.linalg.norm(bodies.sun_position(epoch), axis=1)
    moon = np.linalg.norm(bodies.moon_position(epoch), axis=1)
    assert np.all((sun > 1.47e8) & (sun < 1.53e8))
    assert np.all((moon > 3.5e5) & (moon < 4.1e5))


@pytest.mark.parametrize(
    "dt",
    [
        datetime(2016, 12, 31, 23, 59, 59, 500000, tzinfo=timezone.utc),
        datetime(1965, 6, 1, 7, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 28, 6, 0, 0, 1, tzinfo=timezone.utc),
    ],
)
def test_datetime_to_tt_matches_sofa(dt):
    ours = Epoch.from_datetime(dt)
    sec = dt.second + dt.microsecond * 1e-6
    u1, u2 = erfa.dtf2d("UTC", dt.year, dt.month, dt.day, dt.hour, dt.minute, sec)
    t1, t2 = erfa.taitt(*erfa.utctai(u1, u2))
    assert ((ours.tt1[0] - t1) + (ours.tt2[0] - t2)) * DAY_S == pytest.approx(
        0, abs=1e-8
    )


def test_omm_with_non_utc_time_system_is_refused():
    fields = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "EPOCH": "2020-11-28T13:09:00.000288",
        "MEAN_MOTION": 15.49180547,
        "ECCENTRICITY": 0.0001363,
        "INCLINATION": 51.6442,
        "RA_OF_ASC_NODE": 21.4611,
        "ARG_OF_PERICENTER": 85.7861,
        "MEAN_ANOMALY": 74.4771,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "NORAD_CAT_ID": 25544,
        "ELEMENT_SET_NO": 900,
        "REV_AT_EPOCH": 100,
        "BSTAR": 0.0001027,
        "MEAN_MOTION_DOT": 0.00016717,
        "MEAN_MOTION_DDOT": 0.0,
    }
    assert (
        SGP4Satellite.from_omm(dict(fields, TIME_SYSTEM="UTC")).satrec.satnum == 25544
    )
    with pytest.raises(ValueError, match="TIME_SYSTEM"):
        SGP4Satellite.from_omm(dict(fields, TIME_SYSTEM="TAI"))


def test_check_utc_label():
    from api.astro.timescales import check_utc_label

    assert check_utc_label("UTC") == "utc"
    assert check_utc_label(" utc ") == "utc"
    assert check_utc_label("Z") == "utc"
    assert check_utc_label(None) == "unlabelled"
    assert check_utc_label("") == "unlabelled"
    assert check_utc_label("19:07:42") == "unknown"
    for scale in ("TAI", "GPS", "tt", "TDB", "UT1"):
        with pytest.raises(ValueError, match="not UTC"):
            check_utc_label(scale)


def test_operator_ephemeris_time_labels(caplog):
    from pathlib import Path

    from data.ephemeris_utils import parse_ephemeris_file

    path = Path(__file__).parents[1] / "fixtures" / "sample_starlink_ephemeris.txt"
    text = path.read_text()
    name = "MEME_57851_STARLINK-30405_1490204_Operational_1432778700_UNCLASSIFIED.txt"
    reference = parse_ephemeris_file(text, name)["timestamps"]
    assert len(reference) > 0
    # an explicit non-UTC scale is refused
    with pytest.raises(ValueError, match="not UTC"):
        parse_ephemeris_file(
            text.replace(" UTC ephemeris_stop", " TAI ephemeris_stop"), name
        )
    # a missing label is read as UTC, with a warning, and ingestion goes on
    caplog.clear()
    unlabelled = text.replace(" UTC ephemeris_stop", " ephemeris_stop")
    assert list(parse_ephemeris_file(unlabelled, name)["timestamps"]) == list(reference)
    assert "no UTC label" in caplog.text
    # ISO "Z" counts as UTC
    caplog.clear()
    iso = re.sub(
        r"ephemeris_start:(\S+) (\S+) UTC", r"ephemeris_start:\1T\2Z", text, count=1
    )
    parse_ephemeris_file(iso, name)
    assert "ephemeris_start" not in caplog.text


def test_record_ingest_refuses_non_utc_omm():
    from data.tle_utils import check_record_time_system

    check_record_time_system({"OBJECT_NAME": "X"})  # no TIME_SYSTEM: UTC
    check_record_time_system({"TIME_SYSTEM": "UTC"})
    with pytest.raises(ValueError, match="not UTC"):
        check_record_time_system({"TIME_SYSTEM": "GPS"})


def _angle(a, b):
    """Angle [rad] between vectors, accurate for tiny angles."""
    return np.arctan2(np.linalg.norm(np.cross(a, b)), a @ b)


def test_apparent_sun_matches_erfa_aberration_and_astropy():
    epoch = Epoch.from_jd(2461402.5 + np.linspace(0, 365, 7), "utc")
    app = bodies.apparent_sun(epoch)
    geo = bodies.sun_position(epoch)  # light time only
    _, v_earth = bodies.earth_barycentric(epoch)
    c = 299792.458
    for k in range(len(epoch)):
        n = geo[k] / np.linalg.norm(geo[k])
        beta = v_earth[k] / c
        ref = erfa.ab(n, beta, 1.0, np.sqrt(1 - beta @ beta))
        got = app[k] / np.linalg.norm(app[k])
        assert _angle(got, ref) < 1e-4 * ARCSEC  # first order vs erfa.ab
        # light time alone moves the Sun < 0.02 arcsec; aberration ~20.5 arcsec
        geometric = bodies.sun_position(epoch[k : k + 1], light_time=False)[0]
        g = geometric / np.linalg.norm(geometric)
        assert _angle(g, n) < 0.02 * ARCSEC
        assert 19.5 * ARCSEC < _angle(g, got) < 21.0 * ARCSEC
    coords = pytest.importorskip("astropy.coordinates")
    from astropy.time import Time

    t = Time(epoch.jd("utc"), format="jd", scale="utc")
    sun = coords.get_sun(t).cartesian.xyz.value.T
    for k in range(len(epoch)):
        a = sun[k] / np.linalg.norm(sun[k])
        b = app[k] / np.linalg.norm(app[k])
        assert _angle(a, b) < 0.1 * ARCSEC
