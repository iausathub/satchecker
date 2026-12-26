# ruff: noqa: S101
import math
from datetime import datetime, timezone

import numpy as np
import pytest
from astropy import units as u
from astropy.coordinates import EarthLocation, SkyCoord
from astropy.time import Time
from astropy.utils import iers
from skyfield.api import EarthSatellite, load, wgs84
from tests.factories.satellite_factory import SatelliteFactory
from tests.factories.tle_factory import TLEFactory

from api.common.exceptions import ValidationError
from api.utils import coordinate_systems, time_utils
from api.utils.output_utils import position_data_to_json
from api.utils.propagation_strategies import (
    FOVParallelPropagationStrategy,
    SGP4PropagationStrategy,
    SkyfieldPropagationStrategy,
    process_satellite_batch,
)


def _tle_from_lines(tle_line_1: str, tle_line_2: str):
    from api.domain.models.tle import TLE
    from api.services.validation_service import parse_tle

    if len(tle_line_1) == 69 and len(tle_line_2) == 69:
        return parse_tle(f"{tle_line_1}\n{tle_line_2}")
    return TLE(
        date_collected=datetime(2020, 1, 1, tzinfo=timezone.utc),
        tle_line1=tle_line_1,
        tle_line2=tle_line_2,
        epoch=datetime(2020, 11, 28, 13, 9, 20, tzinfo=timezone.utc),
        is_supplemental=False,
        data_source="test",
        satellite=SatelliteFactory(sat_number="25544", sat_name="ISS"),
    )


def test_teme_to_ecef_vallado_appendix_c():
    # Vallado et al., AIAA 2006-6753 Rev 2, Appendix C, Eq. C-2 (p. 32).
    # https://celestrak.org/publications/AIAA/2006-6753/AIAA-2006-6753-Rev2.pdf
    import erfa

    epoch = Time("2004-04-06T07:51:28.386", scale="utc")
    epoch.delta_ut1_utc = -0.439961
    gmst = epoch.sidereal_time("mean", "greenwich", model="IAU1982").rad
    teme_km = [5094.18016210, 6127.64465950, 6380.34453270]
    pef_km = coordinate_systems.teme_to_ecef(teme_km, gmst)

    # The paper gives ITRF. Apply its polar motion only in the test, once.
    xp, yp = np.deg2rad(np.array([-0.140682, 0.333309]) / 3600)
    itrf_km = erfa.pom00(xp, yp, 0.0) @ pef_km
    # Allow 2 cm for single vs split Julian date rounding in the reference.
    np.testing.assert_allclose(
        itrf_km,
        [-1033.47938300, 7901.29527540, 6380.35659580],
        rtol=0,
        atol=2e-5,
    )


@pytest.mark.parametrize(
    ("lat", "lon"),
    [
        (18.0, -72.0),  # Mid-pass
        (15.3629, -76.1713),  # Near zenith at the first sample
        (-4.6371, -76.1713),  # Near the horizon
    ],
)
def test_sgp4_altaz_matches_skyfield(monkeypatch, lat, lon):
    from astropy.coordinates import angular_separation

    line1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
    line2 = "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000"
    tle = TLEFactory(tle_line1=line1, tle_line2=line2)
    ts = load.timescale(builtin=True)
    satellite = EarthSatellite(line1, line2, ts=ts)
    observer = wgs84.latlon(lat, lon)
    start = Time("2020-11-28T13:09:00", scale="utc").jd
    dates = [start, start + 60 / 86400]

    # Keep the test offline and independent of the solar ephemeris.
    monkeypatch.setattr(
        "api.utils.propagation_strategies.get_phase_angle", lambda *a: 0.0
    )
    monkeypatch.setattr(
        "api.utils.propagation_strategies.is_illuminated", lambda *a: True
    )
    with iers.conf.set_temp("auto_download", False):
        results = SGP4PropagationStrategy().propagate(dates, tle, lat, lon, 0.0)

    for jd, result in zip(dates, results, strict=True):
        t = ts.from_astropy(Time(jd, format="jd", scale="utc"))
        alt, az, _ = (satellite - observer).at(t).altaz()
        # Azimuth wraps at north and is ill-conditioned near zenith. Compare
        # sight lines, allowing 1 arcsec for differences in bundled UT1 data.
        separation = angular_separation(
            result.az * u.deg,
            result.alt * u.deg,
            az.degrees * u.deg,
            alt.degrees * u.deg,
        )
        assert separation.to_value(u.arcsec) < 1.0


def test_icrf2radec_degrees_unit():
    pos = np.array([1, 0, 0])
    expected_ra_deg = 0
    expected_dec_deg = 0
    ra_deg, dec_deg = coordinate_systems.icrf2radec(pos, unit_vector=True, deg=True)
    assert np.isclose(ra_deg, expected_ra_deg)
    assert np.isclose(dec_deg, expected_dec_deg)


def test_icrf2radec_radians_unit():
    pos = np.array([1, 0, 0])
    expected_ra_rad = 0
    expected_dec_rad = 0
    ra_rad, dec_rad = coordinate_systems.icrf2radec(pos, unit_vector=True, deg=False)
    assert np.isclose(ra_rad, expected_ra_rad)
    assert np.isclose(dec_rad, expected_dec_rad)


def test_icrf2radec():
    pos = np.array([101, 2000, -20])
    expected_ra_deg = 87.10901904
    expected_dec_deg = -0.57220957
    ra_deg, dec_deg = coordinate_systems.icrf2radec(pos, unit_vector=False, deg=True)
    assert np.isclose(ra_deg, expected_ra_deg)
    assert np.isclose(dec_deg, expected_dec_deg)

    pos = np.array([-1023, -302, 402])
    expected_ra_deg = 196.44713619
    expected_dec_deg = 20.65054402
    ra_deg, dec_deg = coordinate_systems.icrf2radec(pos, unit_vector=False, deg=True)
    assert np.isclose(ra_deg, expected_ra_deg)
    assert np.isclose(dec_deg, expected_dec_deg)


def test_icrf2radec_pos_ndim():
    pos = np.array([[1, 0, 0], [0, 1, 0], [0, 0, 1]])
    expected_ra_deg = [0, 90, 0]
    expected_dec_deg = [0, 0, 90]
    ra_deg, dec_deg = coordinate_systems.icrf2radec(pos, unit_vector=True, deg=True)
    assert np.allclose(ra_deg, expected_ra_deg)
    assert np.allclose(dec_deg, expected_dec_deg)

    ra_deg, dec_deg = coordinate_systems.icrf2radec(pos, unit_vector=False, deg=True)
    assert np.allclose(ra_deg, expected_ra_deg)
    assert np.allclose(dec_deg, expected_dec_deg)


def test_jd_to_gst():
    # Test against Astropy
    greenwich = EarthLocation(lat=0, lon=0)

    for jd in (2451545.0, 2451545.5):
        t = Time(jd, format="jd", scale="utc")
        gast_astropy = t.sidereal_time("apparent", greenwich)
        gmst_astropy = t.sidereal_time("mean", greenwich)
        equation_of_equinoxes_deg = (gast_astropy - gmst_astropy).to("deg").value
        expected_rad = gast_astropy.to("rad").value

        result = time_utils.jd_to_gst(jd, equation_of_equinoxes_deg)
        assert np.isclose(
            result, expected_rad
        ), f"jd={jd}: got {result}, expected {expected_rad}"


def test_calculate_lst():
    longitude = 32.0
    jd = 2451545.0
    expected_lst = 5.453466
    result = time_utils.calculate_lst(longitude, jd)
    assert np.isclose(result, expected_lst), f"Expected {expected_lst}, got {result}"

    longitude = -110.0
    jd = 2451545.5
    expected_lst = 6.125293
    result = time_utils.calculate_lst(longitude, jd)
    assert np.isclose(result, expected_lst), f"Expected {expected_lst}, got {result}"


def test_calc_correct_position():
    lat = 34.0522
    long = -118.2437
    height = 100
    expected_position = wgs84.latlon(lat, long, height)

    result = coordinate_systems.calculate_current_position(lat, long, height)
    assert result.latitude.degrees == lat
    assert result.longitude.degrees == long
    assert result.elevation.m == expected_position.elevation.m

    lat = "a"
    long = "b"
    height = "c"

    # any numeric input works since values are converted to correct ranges
    # in skyfield
    with pytest.raises(TypeError):
        result = coordinate_systems.calculate_current_position(lat, long, height)


def test_tle_to_icrf_state_with_epoch():
    tle_line_1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
    tle_line_2 = "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000"
    jd = 0  # Use epoch from TLE

    result = coordinate_systems.tle_to_icrf_state(tle_line_1, tle_line_2, jd)
    assert result[0] == pytest.approx(6439.4733751377125, rel=1e-9)
    assert result[5] == pytest.approx(5.726261362770601, rel=1e-9)
    assert result.shape == (6,)
    assert isinstance(result, np.ndarray)


def test_tle_to_icrf_state_with_jd():
    tle_line_1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
    tle_line_2 = "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000"
    jd = Time(2459000.5, format="jd")

    result = coordinate_systems.tle_to_icrf_state(tle_line_1, tle_line_2, jd)
    assert result[0] == pytest.approx(-6300.1587196871105, rel=1e-9)
    assert result[5] == pytest.approx(5.253949584720267, rel=1e-9)
    assert result.shape == (6,)
    assert isinstance(result, np.ndarray)


def test_tle_to_icrf_state_invalid_tle():
    tle_line_1 = "1"
    tle_line_2 = "2"
    jd = 0  # Use epoch from TLE

    with pytest.raises(ValidationError):
        coordinate_systems.tle_to_icrf_state(tle_line_1, tle_line_2, jd)


def test_skyfield_strategy_matches_astropy_reference():
    # End-to-end cross-check of the production SkyfieldPropagationStrategy
    # against an independent astropy pipeline (TEME -> ITRS -> GCRS) built from
    # the same SGP4 propagation.
    #
    # The tolerances reflect the physics of a TLE, not slack: a TEME position is
    # only frame-defined to ~1 km / a few tens of arcsec (the TEME-to-J2000
    # convention differs slightly between libraries), so the geocentric range is
    # checked to 50 m and the geocentric direction to 90". That ~1 km offset is
    # amplified in the topocentric direction as the satellite nears the
    # observer's zenith, so the returned topocentric RA/Dec is checked only
    # coarsely (0.1 deg). Even that coarse bound catches gross frame errors: a
    # missing precession/nutation term is ~0.36 deg, and unit or axis mistakes
    # are far larger.
    from astropy.coordinates import (
        GCRS,
        ITRS,
        TEME,
        CartesianRepresentation,
        EarthLocation,
    )
    from sgp4.api import Satrec

    # ISS -- the same TLE used by the tle_to_icrf_state tests above.
    tle_line_1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
    tle_line_2 = "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000"
    lat, lon, elevation = 32.0, -111.0, 2000.0
    location = EarthLocation(lat=lat * u.deg, lon=lon * u.deg, height=elevation * u.m)

    satrec = Satrec.twoline2rv(tle_line_1, tle_line_2)
    tle = _tle_from_lines(tle_line_1, tle_line_2)
    strategy = SkyfieldPropagationStrategy()

    def separation_arcsec(ra1, dec1, ra2, dec2):
        a, b, c, d = np.radians([ra1, dec1, ra2, dec2])
        cos_sep = np.sin(b) * np.sin(d) + np.cos(b) * np.cos(d) * np.cos(a - c)
        return np.degrees(np.arccos(np.clip(cos_sep, -1.0, 1.0))) * 3600.0

    for minutes in (0.0, 30.0, 60.0, 90.0):
        day_fraction = satrec.jdsatepochF + minutes / 1440.0
        jd = satrec.jdsatepoch + day_fraction
        position = strategy.propagate([jd], tle, lat, lon, elevation)[0]

        error, teme_km, _ = satrec.sgp4(satrec.jdsatepoch, day_fraction)
        assert error == 0
        obstime = Time(jd, format="jd", scale="ut1")
        sat_itrs = TEME(
            CartesianRepresentation(np.array(teme_km) * u.km), obstime=obstime
        ).transform_to(ITRS(obstime=obstime))

        # Geocentric position: tight (isolates propagation + TEME->GCRS).
        ref_gcrs = (
            sat_itrs.transform_to(GCRS(obstime=obstime)).cartesian.xyz.to(u.km).value
        )
        got_gcrs = np.array(position.satellite_gcrs)
        assert abs(np.linalg.norm(got_gcrs) - np.linalg.norm(ref_gcrs)) < 0.05
        cos_dir = np.dot(got_gcrs, ref_gcrs) / (
            np.linalg.norm(got_gcrs) * np.linalg.norm(ref_gcrs)
        )
        assert np.degrees(np.arccos(np.clip(cos_dir, -1.0, 1.0))) * 3600.0 < 90.0

        # Topocentric RA/Dec (the endpoint's headline output): coarse.
        topocentric = ITRS(
            sat_itrs.cartesian - location.get_itrs(obstime).cartesian, obstime=obstime
        ).transform_to(GCRS(obstime=obstime))
        assert (
            separation_arcsec(
                position.ra, position.dec, topocentric.ra.deg, topocentric.dec.deg
            )
            < 360.0
        )


def test_process_satellite_batch():
    # Use the same TLE values from the passing FOV tests (FENGYUN 1C DEB)
    # Create proper satellite and TLE objects like in the FOV tests
    satellite = SatelliteFactory(
        sat_name="FENGYUN 1C DEB",
        sat_number=31746,
        decay_date=None,
        has_current_sat_number=True,
    )

    tle = TLEFactory(
        satellite=satellite,
        tle_line1="1 31746U 99025CEV 24275.73908890  .00035853  00000-0  86550-2 0  9990",  # noqa: E501
        tle_line2="2 31746  98.5847  13.2387 0030132 143.9377 216.3858 14.52723026906685",  # noqa: E501
    )

    tle_batch = [tle]
    julian_dates = [Time("2024-10-01T18:19:13", format="isot", scale="utc").jd]
    latitude = 43.1929
    longitude = -81.3256
    elevation = 300
    fov_center = (24.797270, 75.774139)
    fov_radius = 2.0
    include_orbital_data = True
    convert_omm_to_tle = False
    illuminated_only = False

    args = (
        tle_batch,
        julian_dates,
        latitude,
        longitude,
        elevation,
        fov_center,
        fov_radius,
        include_orbital_data,
        convert_omm_to_tle,
        illuminated_only,
    )
    result = process_satellite_batch(args)

    assert result[0][0]["ra"] == pytest.approx(23.95167273, rel=1e-9)
    assert result[0][0]["dec"] == pytest.approx(75.60577991, rel=1e-9)

    illuminated_only = True
    args = (
        tle_batch,
        julian_dates,
        latitude,
        longitude,
        elevation,
        fov_center,
        fov_radius,
        include_orbital_data,
        convert_omm_to_tle,
        illuminated_only,
    )
    result = process_satellite_batch(args)

    assert result[0][0]["ra"] == pytest.approx(23.95167273, rel=1e-9)
    assert result[0][0]["dec"] == pytest.approx(75.60577991, rel=1e-9)


def test_process_satellite_batch_illuminated_only_filters_results(mocker):
    # Regression test: with illuminated_only=True, only the timesteps the
    # illumination model marks as lit may be returned. The results used to be
    # indexed by in_fov_mask rather than visible_mask, so non-illuminated
    # points leaked through whenever the satellite had any illuminated point
    # in the window.
    from api.utils import coordinate_systems as cs

    satellite = SatelliteFactory(
        sat_name="FENGYUN 1C DEB",
        sat_number=31746,
        decay_date=None,
        has_current_sat_number=True,
    )
    tle = TLEFactory(
        satellite=satellite,
        tle_line1="1 31746U 99025CEV 24275.73908890  .00035853  00000-0  86550-2 0  9990",  # noqa: E501
        tle_line2="2 31746  98.5847  13.2387 0030132 143.9377 216.3858 14.52723026906685",  # noqa: E501
    )

    # An 11-second window at 1 s cadence over which this object stays inside the
    # 2-degree FOV at every step, so both illuminated and dark steps below are
    # in-FOV and the filter's effect is observable.
    t0 = Time("2024-10-01T18:19:13", format="isot", scale="utc").jd
    n = 11
    half = (n - 1) // 2
    julian_dates = [t0 + (k - half) / 86400.0 for k in range(n)]
    jd_arr = np.array(julian_dates)

    base_args = (
        [tle],
        julian_dates,
        43.1929,
        -81.3256,
        300,
        (24.797270, 75.774139),
        2.0,
        True,  # include_orbital_data
        False,  # convert_omm_to_tle
    )

    def indices_of(results):
        return sorted(
            int(np.argmin(np.abs(jd_arr - r["julian_date"]))) for r in results
        )

    # Baseline (no illumination filter) establishes which steps are in the FOV.
    all_results, _, _ = process_satellite_batch((*base_args, False))
    base_indices = indices_of(all_results)
    # The test is only meaningful if the FOV window spans both an illuminated
    # (even index) and a dark (odd index) step.
    assert any(i % 2 == 0 for i in base_indices)
    assert any(i % 2 == 1 for i in base_indices)

    # Mark only even-indexed timesteps as illuminated. Sun/Earth geometry is
    # precomputed once per batch (compute_earthsun_norms) and the per-satellite
    # shadow check is is_illuminated_precomputed; mock both so the test controls
    # illumination without loading the real ephemeris.
    illuminated = np.array([i % 2 == 0 for i in range(n)])
    mocker.patch.object(cs, "compute_earthsun_norms", return_value=np.zeros((n, 3)))
    mocker.patch.object(cs, "is_illuminated_precomputed", return_value=illuminated)

    results, _, _ = process_satellite_batch((*base_args, True))

    # Only the illuminated in-FOV steps come back — no dark points leak through.
    expected = [i for i in base_indices if illuminated[i]]
    assert indices_of(results) == expected


def test_batch_executor_raises_without_serializer():
    strategy = FOVParallelPropagationStrategy()
    satellite = SatelliteFactory()
    tle = TLEFactory(satellite=satellite)
    location = EarthLocation(lat=0 * u.deg, lon=0 * u.deg, height=0 * u.m)

    with pytest.raises(ValueError, match="batch_serializer required"):
        strategy.propagate(
            all_objects=[tle],
            jd_times=[2460218.5],
            location=location,
            fov_center=(0, 0),
            fov_radius=2,
            batch_executor=lambda batches, args: [],
            batch_serializer=None,
        )


def test_batch_executor_serializes_and_aggregates(mocker):
    strategy = FOVParallelPropagationStrategy()
    satellite = SatelliteFactory()
    tle = TLEFactory(satellite=satellite)
    location = EarthLocation(lat=0 * u.deg, lon=0 * u.deg, height=0 * u.m)

    mock_serializer = mocker.Mock(side_effect=lambda b: [f"serialized_{len(b)}"])
    mock_executor = mocker.Mock(
        return_value=[
            ([{"ra": 100, "dec": 50}], 1),
            ([{"ra": 200, "dec": 60}], 1),
        ]
    )

    results, exec_time, sats = strategy.propagate(
        all_objects=[tle, tle],
        jd_times=[2460218.5],
        location=location,
        fov_center=(0, 0),
        fov_radius=2,
        batch_size=10,
        batch_executor=mock_executor,
        batch_serializer=mock_serializer,
    )

    mock_serializer.assert_called_once()
    mock_executor.assert_called_once()
    call_args = mock_executor.call_args

    # serialized_batches is list of serializer outputs (each batch -> list)
    assert call_args[0][0] == [["serialized_2"]]
    assert call_args[0][1]["jd_times"] == [2460218.5]
    assert call_args[0][1]["location_lat"] == 0
    assert call_args[0][1]["fov_center"] == (0, 0)
    assert len(results) == 2
    assert results[0]["ra"] == 100
    assert results[1]["ra"] == 200
    assert sats == 2


def test_batch_executor_serializer_per_batch(mocker):
    strategy = FOVParallelPropagationStrategy()
    satellite = SatelliteFactory()
    tles = [TLEFactory(satellite=satellite) for _ in range(3)]
    location = EarthLocation(lat=0 * u.deg, lon=0 * u.deg, height=0 * u.m)

    mock_serializer = mocker.Mock(side_effect=lambda b: [f"serialized_{len(b)}"])
    mock_executor = mocker.Mock(
        return_value=[
            ([{"ra": 1}], 2),
            ([{"ra": 2}], 1),
        ]
    )

    strategy.propagate(
        all_objects=tles,
        jd_times=[2460218.5],
        location=location,
        fov_center=(0, 0),
        fov_radius=2,
        batch_size=2,
        batch_executor=mock_executor,
        batch_serializer=mock_serializer,
    )

    assert mock_serializer.call_count == 2
    assert mock_executor.call_count == 1

    # serialized_batches is list of serializer outputs (each batch -> list)
    assert mock_executor.call_args[0][0] == [["serialized_2"], ["serialized_1"]]


def test_skyfield_propagation_strategy():
    julian_date = 2459000.5
    tle_line_1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
    tle_line_2 = "2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000"
    latitude = 34.0522
    longitude = -118.2437
    elevation = 100

    strategy = SkyfieldPropagationStrategy()
    result = strategy.propagate(
        julian_dates=[julian_date],
        orbital_data=_tle_from_lines(tle_line_1, tle_line_2),
        latitude=latitude,
        longitude=longitude,
        elevation=elevation,
    )

    assert result[0].ra == pytest.approx(234.01865005681205, rel=1e-9)
    assert result[0].dec == pytest.approx(-51.424189307650366, rel=1e-9)
    assert result[0].alt == pytest.approx(-34.06892428236129, rel=1e-9)
    assert result[0].az == pytest.approx(133.08510694319676, rel=1e-9)
    assert result[0].ddec == pytest.approx(0.052750501583968656, rel=1e-9)
    assert result[0].ddistance == pytest.approx(-0.9569424023839184, rel=1e-9)
    assert result[0].distance == pytest.approx(7847.70289113159, rel=1e-9)
    assert result[0].dracosdec == pytest.approx(0.009594649342782794, rel=1e-9)
    assert result[0].illuminated is False
    assert result[0].julian_date == 2459000.5
    assert result[0].observer_gcrs == pytest.approx(
        [-3425.160358112812, 4025.640233578061, 3558.0063252620484], rel=1e-9
    )
    assert result[0].phase_angle == pytest.approx(31.472683052741548, rel=1e-9)
    assert result[0].sat_altitude_km == pytest.approx(432.19358087422665, rel=1e-9)
    assert result[0].solar_elevation_deg == pytest.approx(34.48609291068308, rel=1e-9)
    assert result[0].solar_azimuth_deg == pytest.approx(274.7653770807215, rel=1e-9)
    assert result[0].satellite_gcrs == pytest.approx(
        [-6300.1587196871105, 65.83457279009582, -2577.2006164157906], rel=1e-9
    )


def test_skyfield_propagation_strategy_error():
    julian_date = 2459000.5
    # Valid TLE line length/format, but eccentricity > 1 makes propagation unstable.
    tle_line_1 = "1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000"
    tle_line_2 = "2 25544  51.6442  21.4611 9999999  85.7861  74.4771 15.49180547  1000"
    latitude = 0
    longitude = 0
    elevation = 0

    strategy = SkyfieldPropagationStrategy()
    result = strategy.propagate(
        julian_dates=[julian_date],
        orbital_data=_tle_from_lines(tle_line_1, tle_line_2),
        latitude=latitude,
        longitude=longitude,
        elevation=elevation,
    )
    # Weird lat/long/elevation values will not cause errors -
    # they will be normalized to a valid range; invalid TLE data
    # will cause a NaN result, but not throw an exception
    assert math.isnan(result[0].ra)
    assert math.isnan(result[0].dec)


def test_position_data_to_json():
    name = "ISS (ZARYA)"
    catalog_id = 25544
    date_collected = datetime.now()
    tle_epoch = datetime.now()
    data_source = "spacetrack"
    intl_designator = "1998-067A"

    results = [
        (
            306.063400059889,
            -33.66579178108618,
            -0.06540086862265515,
            0.11862347867553424,
            -85.3068799143513,
            98.86517357440482,
            5942.835544462139,
            25.903436713068203,
            51.95659698598527,
            100.0,
            0.0,
            0.0,
            True,
            [-643.0446467211723, -0.01912640597469738, 166.51906642428338],
            [-3554.7354993588046, 3998.2681386590784, 3460.9157688886103],
            2459000.5,
        )
    ]

    api_source = "test"
    api_version = "v1"
    data_set = position_data_to_json(
        name,
        intl_designator,
        catalog_id,
        date_collected,
        tle_epoch,
        data_source,
        results,
        api_source,
        api_version,
    )

    assert data_set["data"][0][0] == name
    assert data_set["data"][0][4] == pytest.approx(306.063400059889)
    assert data_set["source"] == api_source
    assert data_set["version"] == api_version


def test_position_data_to_json_errors():
    pass


# This test only verifies the current implementation, and will need
# to be updated when teme_to_ecef is reviewed/corrected
def test_teme_to_ecef():
    r_teme = [1.0, 0.0, 0.0]
    theta_gst = 0.0
    expected_result = np.array([1.0, 0.0, 0.0])
    result = coordinate_systems.teme_to_ecef(r_teme, theta_gst)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    r_teme = [1.0, 0.0, 0.0]
    theta_gst = np.pi / 2
    expected_result = np.array([0.0, -1.0, 0.0])
    result = coordinate_systems.teme_to_ecef(r_teme, theta_gst)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    r_teme = [1.0, 0.0, 0.0]
    theta_gst = np.pi
    expected_result = np.array([-1.0, 0.0, 0.0])
    result = coordinate_systems.teme_to_ecef(r_teme, theta_gst)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    r_teme = [1.0, 0.0, 0.0]
    theta_gst = 3 * np.pi / 2
    expected_result = np.array([0.0, 1.0, 0.0])
    result = coordinate_systems.teme_to_ecef(r_teme, theta_gst)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    r_teme = [1.0, 0.0, 1.0]
    theta_gst = np.pi / 2
    expected_result = np.array([0.0, -1.0, 1.0])
    result = coordinate_systems.teme_to_ecef(r_teme, theta_gst)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)


# This test only verifies the current implementation, and will need
# to be updated when ecef_to_enu is reviewed/corrected
def test_ecef_to_enu():
    r_ecef = [1.0, 0.0, 0.0]
    lat = 0.0
    lon = 0.0
    expected_result = np.array([0.0, 0.0, 1.0])
    result = coordinate_systems.ecef_to_enu(r_ecef, lat, lon)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # 90 degrees latitude
    r_ecef = [0.0, 0.0, 1.0]
    lat = 90.0
    lon = 0.0
    expected_result = np.array([0.0, 0.0, 1.0])
    result = coordinate_systems.ecef_to_enu(r_ecef, lat, lon)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # 90 degrees longitude
    r_ecef = [0.0, 1.0, 0.0]
    lat = 0.0
    lon = 90.0
    expected_result = np.array([0.0, 0.0, 1.0])
    result = coordinate_systems.ecef_to_enu(r_ecef, lat, lon)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # 45 degrees latitude and longitude
    r_ecef = [1.0, 1.0, 1.0]
    lat = 45.0
    lon = 45.0
    expected_result = np.array([0, -0.2928932, 1.707107])
    result = coordinate_systems.ecef_to_enu(r_ecef, lat, lon)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # -90 degrees latitude
    r_ecef = [0.0, 0.0, -1.0]
    lat = -90.0
    lon = 0.0
    expected_result = np.array([0.0, 0.0, 1.0])
    result = coordinate_systems.ecef_to_enu(r_ecef, lat, lon)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # with error
    r_ecef = [1.0, 0.0]
    lat = 0.0
    lon = 0.0
    with pytest.raises(ValueError):
        result = coordinate_systems.ecef_to_enu(r_ecef, lat, lon)


# This test only verifies the current implementation, and will need
# to be updated when ecef_to_itrs is reviewed/corrected
def test_ecef_to_itrs():
    # with zero coordinates
    r_ecef = np.array([0.0, 0.0, 0.0])
    expected_result = np.array([0.0, 0.0, 0.0])
    result = coordinate_systems.ecef_to_itrs(r_ecef)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # with one non-zero coordinate
    r_ecef = np.array([6378137.0, 0.0, 0.0])  # Earth's semi-major axis in meters
    expected_result = np.array([6378137.0 / (1 + 1 / 298.257223563), 0.0, 0.0])
    result = coordinate_systems.ecef_to_itrs(r_ecef)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # with arbitrary coordinates
    r_ecef = np.array([1000.0, 2000.0, 3000.0])
    expected_result = np.array([1000.0 / (1 + 1 / 298.257223563), 2000.0, 3000.0])
    result = coordinate_systems.ecef_to_itrs(r_ecef)
    np.testing.assert_almost_equal(result, expected_result, decimal=6)

    # with error
    r_ecef = np.array([1000.0, 2000.0])
    with pytest.raises(IndexError):
        result = coordinate_systems.ecef_to_itrs(r_ecef)


# This test only verifies the current implementation, and will need
# to be updated when itrs_to_gcrs is reviewed/corrected
def test_itrs_to_gcrs():
    # with zero coordinates
    r_itrs = np.array([0.0, 0.0, 0.0])
    julian_date = 2451545.0  # Example Julian date
    expected_result = np.array([0.0, 0.0, 0.0])
    result = coordinate_systems.itrs_to_gcrs(r_itrs, julian_date)
    np.testing.assert_almost_equal(result, expected_result, decimal=4)

    # with one non-zero coordinate
    r_itrs = np.array([1.0, 0.0, 0.0])
    expected_result = np.array([0.181493, -0.983392, 0.0])
    result = coordinate_systems.itrs_to_gcrs(r_itrs, julian_date)
    np.testing.assert_almost_equal(result, expected_result, decimal=4)

    # with arbitrary coordinates
    r_itrs = np.array([1.0, 1.0, 1.0])
    expected_result = np.array([1.164885, -0.801899, 1.0])
    result = coordinate_systems.itrs_to_gcrs(r_itrs, julian_date)
    np.testing.assert_almost_equal(result, expected_result, decimal=4)

    # with error
    r_itrs = np.array([1.0, 1.0])
    with pytest.raises(IndexError):
        result = coordinate_systems.itrs_to_gcrs(r_itrs, julian_date)

    r_itrs = np.array([1.0, 1.0, 1.0])
    julian_date = "date"
    with pytest.raises(TypeError):
        result = coordinate_systems.itrs_to_gcrs(r_itrs, julian_date)


# This test only verifies the current implementation, and will need
# to be updated when enu_to_az_el is reviewed/corrected
def test_enu_to_az_el():
    # ENU coordinates with zero elevation
    r_enu = np.array([1.0, 0.0, 0.0])
    expected_az = 90.0  # Azimuth in degrees
    expected_el = 0.0  # Elevation in degrees
    az, el = coordinate_systems.enu_to_az_el(r_enu)
    assert np.isclose(az, expected_az, atol=1e-6)
    assert np.isclose(el, expected_el, atol=1e-6)

    # ENU coordinates with 45 degrees elevation
    r_enu = np.array([1.0, 1.0, 1.0])
    expected_az = 45.0  # Azimuth in degrees
    expected_el = 35.264389682754654  # Elevation in degrees (arctan2(1, sqrt(2)))
    az, el = coordinate_systems.enu_to_az_el(r_enu)
    assert np.isclose(az, expected_az, atol=1e-6)
    assert np.isclose(el, expected_el, atol=1e-6)

    # ENU coordinates with negative azimuth
    r_enu = np.array([-1.0, 0.0, 0.0])
    expected_az = 270.0
    expected_el = 0.0
    az, el = coordinate_systems.enu_to_az_el(r_enu)
    assert np.isclose(az, expected_az, atol=1e-6)
    assert np.isclose(el, expected_el, atol=1e-6)

    # ENU coordinates with zero azimuth and elevation
    r_enu = np.array([0.0, 0.0, 0.0])
    expected_az = 0.0
    expected_el = 0.0
    az, el = coordinate_systems.enu_to_az_el(r_enu)
    assert np.isclose(az, expected_az, atol=1e-6)
    assert np.isclose(el, expected_el, atol=1e-6)

    # with error
    r_enu = np.array([1.0, 1.0])
    with pytest.raises(IndexError):
        az, el = coordinate_systems.enu_to_az_el(r_enu)


# This test only verifies the current implementation, and will need
# to be updated when ecef_to_eci is reviewed/corrected
def test_ecef_to_eci():
    r_ecef = [1.0, 0.0, 0.0]

    # theta_gst = 0 degrees
    theta_gst = 0.0
    expected_eci = np.array([1.0, 0.0, 0.0])
    result = coordinate_systems.ecef_to_eci(r_ecef, theta_gst)
    np.testing.assert_almost_equal(result, expected_eci, decimal=6)

    # theta_gst = 90 degrees
    theta_gst = 90.0
    expected_eci = np.array([0.0, -1.0, 0.0])
    result = coordinate_systems.ecef_to_eci(r_ecef, theta_gst)
    np.testing.assert_almost_equal(result, expected_eci, decimal=6)

    # theta_gst = 180 degrees
    theta_gst = 180.0
    expected_eci = np.array([-1.0, 0.0, 0.0])
    result = coordinate_systems.ecef_to_eci(r_ecef, theta_gst)
    np.testing.assert_almost_equal(result, expected_eci, decimal=6)

    # theta_gst = 270 degrees
    theta_gst = 270.0
    expected_eci = np.array([0.0, 1.0, 0.0])
    result = coordinate_systems.ecef_to_eci(r_ecef, theta_gst)
    np.testing.assert_almost_equal(result, expected_eci, decimal=6)

    # theta_gst = 41 degrees
    r_ecef = [1.235, 0.3712, 22.0]
    theta_gst = 41.0
    expected_eci = np.array([1.175595, -0.530085, 22.0])
    result = coordinate_systems.ecef_to_eci(r_ecef, theta_gst)
    np.testing.assert_almost_equal(result, expected_eci, decimal=6)

    # with error
    r_ecef = [1.0, 0.0]
    with pytest.raises(ValueError):
        result = coordinate_systems.ecef_to_eci(r_ecef, theta_gst)


# This test only verifies the current implementation, and will need
# to be updated when az_el_to_ra_dec is reviewed/corrected
def test_az_el_to_ra_dec():
    az = 45.0
    el = 30.0
    lat = 40.0
    lon = -75.0
    jd = 2451545.0
    expected_ra = 114.46864445153196
    expected_dec = 52.23210340306717

    ra, dec = coordinate_systems.az_el_to_ra_dec(az, el, lat, lon, jd)
    assert np.isclose(ra, expected_ra, atol=1e-6)
    assert np.isclose(dec, expected_dec, atol=1e-6)

    az = 0.0
    el = 0.0
    lat = 0.0
    lon = 0.0
    expected_ra = 190.46061837000005
    expected_dec = 90.0

    ra, dec = coordinate_systems.az_el_to_ra_dec(az, el, lat, lon, jd)
    assert np.isclose(ra, expected_ra, atol=1e-6)
    assert np.isclose(dec, expected_dec, atol=1e-6)

    az = None
    with pytest.raises(TypeError):
        ra, dec = coordinate_systems.az_el_to_ra_dec(az, el, lat, lon, jd)


def test_is_illuminated():
    # Examples from SatChecker and checked with Privateer's GlintEvader
    # https://satchecker.cps.iau.org/ephemeris/name/?name=STARLINK-2617&elevation=100
    # &latitude=33&longitude=-110&julian_date=2460546.599502
    # STARLINK-1477, STARLINK-3154, STARLINK-2617, STARLINK-1986
    # STARLINK-2291, STARLINK-30263, STARLINK-31166

    # should be illuminated
    sat_gcrs = np.array([-1807.4145165806299, -5481.865083864486, 3817.782079208943])
    julian_date = 2460546.599502
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert is_illuminated

    sat_gcrs = np.array([-1726.6525239983253, -5556.764988629915, 3732.6312069408664])
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert is_illuminated

    sat_gcrs = np.array([-2788.9344500353254, -6082.063324305135, 1780.452113395069])
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert is_illuminated

    sat_gcrs = np.array([-6285.693766146678, -2883.510160329265, 372.90511732453666])
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert is_illuminated

    # should not be illuminated
    sat_gcrs = np.array([2148.476260974862, -5720.341032518884, 3250.5047622565057])
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert not is_illuminated

    sat_gcrs = np.array([1239.1815032279183, -6748.906100431373, 1012.4062279591224])
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert not is_illuminated

    sat_gcrs = np.array([-145.69690994172956, -6807.470474898967, 877.3659084400132])
    is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)
    assert not is_illuminated

    # with error
    sat_gcrs = np.array([1.0, 0.0])
    with pytest.raises(ValueError):
        is_illuminated = coordinate_systems.is_illuminated(sat_gcrs, julian_date)


def test_is_illuminated_vectorized():
    # should be illuminated
    sat_gcrs = np.array([-1807.4145165806299, -5481.865083864486, 3817.782079208943])
    julian_date = 2460546.599502
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert is_illuminated[0]

    sat_gcrs = np.array([-1726.6525239983253, -5556.764988629915, 3732.6312069408664])
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert is_illuminated[0]

    sat_gcrs = np.array([-2788.9344500353254, -6082.063324305135, 1780.452113395069])
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert is_illuminated[0]

    sat_gcrs = np.array([-6285.693766146678, -2883.510160329265, 372.90511732453666])
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert is_illuminated[0]

    # should not be illuminated
    sat_gcrs = np.array([2148.476260974862, -5720.341032518884, 3250.5047622565057])
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert not is_illuminated[0]

    sat_gcrs = np.array([1239.1815032279183, -6748.906100431373, 1012.4062279591224])
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert not is_illuminated[0]

    sat_gcrs = np.array([-145.69690994172956, -6807.470474898967, 877.3659084400132])
    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [sat_gcrs], [julian_date]
    )
    assert not is_illuminated[0]

    # with error
    sat_gcrs = [1, 2, 3, 4]
    with pytest.raises(ValueError):
        is_illuminated = coordinate_systems.is_illuminated_vectorized(
            sat_gcrs, [julian_date]
        )

    is_illuminated = coordinate_systems.is_illuminated_vectorized(
        [], [julian_date, julian_date]
    )
    assert is_illuminated == []


def test_ensure_datetime():
    # Test date string in YYYY-MM-DD format
    date_str = "2025-01-01"
    result = time_utils.ensure_datetime(date_str)
    assert result == datetime(2025, 1, 1, tzinfo=timezone.utc)

    # Test date string in YYYY-MM-DD HH:MM:SS format
    date_str = "2025-01-01 12:00:00"
    result = time_utils.ensure_datetime(date_str)
    assert result == datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Test timezone-aware datetime
    dt = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    result = time_utils.ensure_datetime(dt)
    assert result == dt

    # Test naive datetime
    dt = datetime(2025, 1, 1, 12, 0, 0)
    result = time_utils.ensure_datetime(dt)
    assert result == datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Test Julian date
    jd = 2460677.0
    result = time_utils.ensure_datetime(jd)
    assert result == datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Test invalid input types
    with pytest.raises(TypeError):
        time_utils.ensure_datetime(123)

    with pytest.raises(ValueError):
        time_utils.ensure_datetime("invalid-date")

    with pytest.raises(ValueError):
        time_utils.ensure_datetime(1.0)


def test_angular_separation():
    # Identical points -> zero separation.
    assert coordinate_systems.angular_separation(
        10.0, 20.0, 10.0, 20.0
    ) == pytest.approx(0.0, abs=1e-9)

    # A range of cases checked against astropy's spherical separation, including
    # ones where a flat-sky sqrt((dra)**2 + (ddec)**2) is wrong: high
    # declination (cos(dec) foreshortening) and the RA 0/360 wraparound.
    cases = [
        (10.0, 20.0, 11.0, 20.0),  # 1 deg of RA near the equator
        (10.0, 85.0, 20.0, 85.0),  # 10 deg of RA at high declination
        (359.5, 0.0, 0.5, 0.0),  # straddles RA = 0
        (359.0, 88.0, 1.0, 89.0),  # wrap and high declination together
        (123.4, -45.6, 200.0, 60.0),  # widely separated points
    ]
    for ra1, dec1, ra2, dec2 in cases:
        expected = (
            SkyCoord(ra1 * u.deg, dec1 * u.deg)
            .separation(SkyCoord(ra2 * u.deg, dec2 * u.deg))
            .deg
        )
        result = coordinate_systems.angular_separation(ra1, dec1, ra2, dec2)
        assert result == pytest.approx(expected, abs=1e-6)

    # The two cases the old flat-sky formula got wrong should have small true
    # separations, not the large values sqrt((dra)**2 + (ddec)**2) would give.
    assert coordinate_systems.angular_separation(10.0, 85.0, 20.0, 85.0) < 1.0
    assert coordinate_systems.angular_separation(359.5, 0.0, 0.5, 0.0) == pytest.approx(
        1.0, abs=1e-6
    )
