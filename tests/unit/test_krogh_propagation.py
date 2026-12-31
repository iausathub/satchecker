# ruff: noqa: S101
import numpy as np
import pytest
from tests.conftest import FakeEphemerisRepository

from api.utils.propagation_strategies import KroghPropagationStrategy

# Observer at the sub-satellite point of STARLINK-31570 at index 30 of the
# fixture ephemeris (2025-10-10 19:37:42 UTC). Placing the observer directly
# below guarantees the satellite is overhead regardless of FOV orientation.
# Derived by running find_fov_params.py against the full MEME file.
TEST_JD = 2460959.317847  # 2025-10-10 19:37:42 UTC
OBSERVER_LAT = -0.808  # degrees
OBSERVER_LON = -1.084  # degrees
OBSERVER_ELEV = 0.0  # metres


@pytest.fixture(scope="module")
def loaded_krogh_strategy(starlink_ephemeris):
    """KroghPropagationStrategy with STARLINK-31570 ephemeris already loaded.

    Module-scoped to avoid repeating the expensive sigma-point and spline
    generation (O(n_points)) for every test.
    """
    strategy = KroghPropagationStrategy()
    repo = FakeEphemerisRepository([starlink_ephemeris])
    strategy.load_ephemeris(starlink_ephemeris, repo)
    return strategy


def test_sigma_points_generated(loaded_krogh_strategy, starlink_ephemeris):
    """Sigma points are created for every ephemeris time step."""
    assert loaded_krogh_strategy.sigma_points_dict is not None
    assert len(loaded_krogh_strategy.sigma_points_dict) == len(
        starlink_ephemeris.points
    )


def test_interpolated_splines_created(loaded_krogh_strategy):
    """Krogh splines are built for position and velocity components."""
    splines = loaded_krogh_strategy.interpolated_splines
    assert splines is not None
    assert "positions" in splines
    assert "velocities" in splines
    assert "time_range" in splines


def test_spline_time_range_covers_ephemeris(loaded_krogh_strategy, starlink_ephemeris):
    """Spline time range spans the full ephemeris window."""
    import julian

    time_range = loaded_krogh_strategy.interpolated_splines["time_range"]
    start_jd = julian.to_jd(starlink_ephemeris.ephemeris_start)
    stop_jd = julian.to_jd(starlink_ephemeris.ephemeris_stop)
    assert time_range[0] <= start_jd
    assert time_range[1] >= stop_jd


def test_propagate_returns_one_result_per_jd(loaded_krogh_strategy):
    """propagate() returns exactly one result for a single JD inside the ephemeris."""
    results = loaded_krogh_strategy.propagate(
        TEST_JD,
        None,
        latitude=OBSERVER_LAT,
        longitude=OBSERVER_LON,
        elevation=OBSERVER_ELEV,
    )
    assert len(results) == 1


def test_propagated_position_has_valid_ra_dec(loaded_krogh_strategy):
    """Each propagated position carries a valid RA and Dec."""
    results = loaded_krogh_strategy.propagate(
        TEST_JD,
        None,
        latitude=OBSERVER_LAT,
        longitude=OBSERVER_LON,
        elevation=OBSERVER_ELEV,
        time_scale="utc",  # TEST_JD is a UTC date
    )
    pos = results[0]
    # The MEME (EME2000) states now get the 23 mas frame bias to GCRS; at the
    # tabulated epochs the result agrees with r_GCRS - observer_GCRS from
    # astropy to < 10 mas.
    assert pos.ra == pytest.approx(312.65244599, rel=1e-7)
    assert pos.dec == pytest.approx(-0.91146877, rel=1e-7)


def test_satellite_overhead_at_sub_satellite_point(loaded_krogh_strategy):
    """Observer placed at the sub-satellite point sees the satellite near zenith."""
    results = loaded_krogh_strategy.propagate(
        TEST_JD,
        None,
        latitude=OBSERVER_LAT,
        longitude=OBSERVER_LON,
        elevation=OBSERVER_ELEV,
    )
    assert results[0].altitude is not None
    assert results[0].altitude > 60.0


def test_propagate_multiple_jds(loaded_krogh_strategy):
    """propagate() handles a list of Julian dates."""
    jds = [TEST_JD - 0.005, TEST_JD, TEST_JD + 0.005]  # ~7 min apart
    results = loaded_krogh_strategy.propagate(
        jds,
        None,
        latitude=OBSERVER_LAT,
        longitude=OBSERVER_LON,
        elevation=OBSERVER_ELEV,
    )
    assert len(results) == 3
    for pos in results:
        assert pos.ra is not None
        assert pos.dec is not None


def test_covariance_is_returned(loaded_krogh_strategy):
    """Propagated positions include a 6×6 covariance matrix."""
    results = loaded_krogh_strategy.propagate(
        TEST_JD,
        None,
        latitude=OBSERVER_LAT,
        longitude=OBSERVER_LON,
        elevation=OBSERVER_ELEV,
        time_scale="utc",
    )
    cov = results[0].covariance
    assert cov is not None
    assert cov.shape == (6, 6)
    # The operator covariance (UVW) is rotated into the inertial frame of the
    # states before the sigma points are formed, so the topocentric
    # covariance is full rather than block-sparse.
    assert cov[0, 0] == pytest.approx(3.643418586040759e-06, rel=1e-6)
    assert cov[0, 1] == pytest.approx(4.533631914522981e-06, rel=1e-6)
    assert cov[1, 1] == pytest.approx(8.360452982716605e-06, rel=1e-6)
    assert np.allclose(cov, cov.T)
    assert np.all(np.linalg.eigvalsh(cov) > -1e-15)


def test_uvw_covariance_rotation_preserves_eigenvalues():
    """The UVW -> inertial rotation is orthogonal and maps U onto r."""
    from api.utils.interpolation_utils import uvw_to_inertial_covariance

    r = np.array([[7000.0, 100.0, -300.0]])
    v = np.array([[0.1, 7.5, 0.4]])
    cov = np.diag([1.0, 4.0, 9.0, 0.01, 0.04, 0.09])[None]
    out = uvw_to_inertial_covariance(cov, r, v)[0]
    assert np.allclose(np.linalg.eigvalsh(out), np.linalg.eigvalsh(cov[0]))
    u = r[0] / np.linalg.norm(r[0])
    assert u @ out[:3, :3] @ u == pytest.approx(1.0)


def test_raises_without_loaded_ephemeris():
    """propagate() raises ValueError if load_ephemeris was never called."""
    strategy = KroghPropagationStrategy()
    with pytest.raises(ValueError, match="No ephemeris data loaded"):
        strategy.propagate(
            TEST_JD,
            None,
            latitude=OBSERVER_LAT,
            longitude=OBSERVER_LON,
            elevation=OBSERVER_ELEV,
        )
