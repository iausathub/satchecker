import concurrent.futures
import logging
import multiprocessing
import time
from abc import ABC, abstractmethod
from collections import namedtuple
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np

from api.adapters.repositories.ephemeris_repository import AbstractEphemerisRepository
from api.astro import Epoch, Geometry, Site, bodies, observe
from api.domain.models.interpolable_ephemeris import InterpolableEphemeris
from api.domain.models.orbital_data import OrbitalData
from api.domain.models.orbital_elements import OrbitalElements
from api.domain.models.tle import TLE
from api.utils import coordinate_systems, output_utils
from api.utils.coordinate_systems import (
    calculate_satellite_observer_relative,
    icrf2radec,
    phase_angles,
    shadow_mask,
)
from api.utils.interpolation_utils import (
    InterpolatedSplinesDict,
    generate_and_propagate_sigma_points,
    get_interpolated_sigma_points_KI,
    interpolate_sigma_pointsKI,
    reconstruct_covariance_at_time,
)
from api.utils.orbital_data_utils import omm_to_tle_lines

logger = logging.getLogger(__name__)

#: Time scale of the Julian dates SatChecker receives when none is given.
DEFAULT_TIME_SCALE = "ut1"


def _require_tle(orbital_data: OrbitalData) -> TLE:
    if not isinstance(orbital_data, TLE):
        raise ValueError(
            "SGP4 propagation requires TLE data; orbital elements are not supported"
        )
    return orbital_data


def _as_list(julian_dates) -> list[float]:
    if isinstance(julian_dates, (float, int, np.floating)):
        return [float(julian_dates)]
    return [float(jd) for jd in julian_dates]


"""
A named tuple containing the following fields:
    ra (float):
        The right ascension of the satellite relative to observer
        coordinates in ICRS reference frame in degrees. Range of response
        is [0, 360).
    dec (float):
        The declination of the satellite relative to observer
        coordinates in ICRS reference frame in degrees. Range of response
        is [-90, 90].
    alt (float):
        The altitude of the satellite relative to observer
        coordinates in ICRS reference frame in degrees. Range of response
        is [0, 90].
    az (float):
        The azimuth of the satellite relative to observer
        coordinates in ICRS reference frame in degrees. Range of response
        is [0, 360).
    distance (float):
        Range from observer to object in km.
    dracosdec (float):
        Rate of change of right ascension.
    ddec (float):
        Rate of change of declination.
    ddistance (float):
        Rate of change of distance.
    phase_angle (float):
        Phase angle between the satellite, observer, and the Sun.
    sat_altitude_km (float):
        Satellite altitude above Earth's surface in km.
    solar_elevation_deg (float):
        Solar elevation angle in degrees.
    solar_azimuth_deg (float):
        Solar azimuth angle in degrees.
    illuminated (bool):
        Whether the satellite is illuminated.
    satellite_gcrs (list):
        Satellite coordinates in GCRS.
    observer_gcrs (list):
        Observer coordinates in GCRS.
    julian_date (float):
        The input Julian date.
"""
satellite_position = namedtuple(
    "satellite_position",
    [
        "ra",
        "dec",
        "dracosdec",
        "ddec",
        "alt",
        "az",
        "distance",
        "ddistance",
        "phase_angle",
        "sat_altitude_km",
        "solar_elevation_deg",
        "solar_azimuth_deg",
        "illuminated",
        "satellite_gcrs",
        "observer_gcrs",
        "julian_date",
    ],
)


satellite_position_fov = namedtuple(
    "satellite_position_fov",
    [
        "ra",
        "dec",
        "covariance",
        "angle",
        "altitude",
        "azimuth",
        "range_km",
        "julian_date",
        "name",
        "norad_id",
        "orbital_data_epoch",
        "orbital_data_source",
    ],
)


class BasePropagationStrategy(ABC):
    """Base class for all propagation strategies."""

    @abstractmethod
    def propagate(
        self,
        julian_dates: float | list[float] | np.ndarray,
        orbital_data: OrbitalData | None,
        latitude: float,
        longitude: float,
        elevation: float,
        **kwargs,
    ) -> (
        satellite_position
        | list[satellite_position]
        | list[satellite_position_fov]
        | list[dict[str, Any]]
    ):
        """
        Propagate satellite positions.

        Args:
            julian_dates: Single Julian date or array of Julian dates
            orbital_data: Domain orbital data (TLE or orbital elements). Required
                for strategies that propagate from orbital data; pass None for Krogh.
            latitude: Observer latitude in degrees
            longitude: Observer longitude in degrees
            elevation: Observer elevation in meters
            **kwargs: ``time_scale`` ("ut1", "utc", "tt", "tai", "tdb" or "gps")
                of ``julian_dates``; UT1 if not given.

        Returns:
            Propagated position(s) in the strategy's format
        """
        pass


class StandardPropagationStrategy(BasePropagationStrategy):
    def propagate(
        self,
        julian_dates: float | list[float] | np.ndarray,
        orbital_data: OrbitalData | None,
        latitude: float,
        longitude: float,
        elevation: float,
        **kwargs,
    ) -> list[satellite_position]:
        """
        Propagate an element set with SGP4 and observe it from a site.

        SGP4 output (TEME) is taken to the ITRS and GCRS with IERS Earth
        orientation (:mod:`api.astro`); the Sun comes from JPL DE440.  RA/Dec
        are geometric topocentric directions in the GCRS; rates are exact
        derivatives of the topocentric vector.

        Args:
            julian_dates: Single Julian date or array of Julian dates
            orbital_data: Domain orbital data (TLE or orbital elements).
            latitude: The observer WGS84 latitude in degrees
            longitude: The observers WGS84 longitude in degrees (positive value
                represents east, negative value represents west)
            elevation: The observer elevation above WGS84 ellipsoid in meters
            **kwargs: ``time_scale`` of ``julian_dates`` (default UT1) and
                ``light_time`` (bool, default False) for astrometric
                directions.

        Returns:
            List of propagated positions

        Raises:
            RuntimeError: If propagation fails due to invalid orbital data
            or numerical instability
        """
        if orbital_data is None:
            raise ValueError("orbital_data is required")
        time_scale = kwargs.get("time_scale") or DEFAULT_TIME_SCALE
        jds = _as_list(julian_dates)

        try:
            satellite = orbital_data.to_sgp4_satellite()
            site = Site(latitude, longitude, elevation)
        except Exception as e:
            raise RuntimeError(f"Failed to initialize propagation: {str(e)}") from e

        try:
            epoch = Epoch.from_jd(np.array(jds), time_scale)
            at_epoch = np.array(jds) == 0  # 0 means "at the element-set epoch"
            epoch.tt1[at_epoch] = satellite.epoch.tt1[0]
            epoch.tt2[at_epoch] = satellite.epoch.tt2[0]
            obs = observe(
                satellite, site, epoch, light_time=kwargs.get("light_time", False)
            )
        except Exception as e:
            raise RuntimeError(f"Propagation failed: {str(e)}") from e

        if np.any(obs.errors != 0):
            # SGP4 returns NaN states where it fails (e.g. a decayed orbit);
            # those instants come back as NaN and are dropped by the altitude
            # filter downstream, as they always have been.
            logger.warning(
                "SGP4 errors %s for %s",
                sorted(set(int(e) for e in obs.errors[obs.errors != 0])),
                getattr(orbital_data.satellite, "sat_name", "?"),
            )
        if np.any(obs.range_km == 0):
            raise RuntimeError("Zero magnitude position vector")

        ra, dec = obs.radec
        dracosdec, ddec = obs.radec_rates
        alt, az = obs.alt_az
        sun_geo = bodies.apparent_sun(epoch)
        # Apparent Sun (light time + annual aberration).  For the topocentric
        # Sun the geocentric light time is used: the 21 ms difference across
        # the Earth moves it by < 0.001 arcsec.
        sun_itrs = obs.rotation.to_itrs(sun_geo - obs.obs_gcrs)
        solar_alt, solar_az, _ = site.alt_az_range(sun_itrs)
        phase = phase_angles(obs.unit_vector, obs.sat_gcrs, sun_geo)
        illuminated = shadow_mask(obs.sat_gcrs, sun_geo)
        height = obs.height_km
        range_rate = obs.range_rate

        return [
            satellite_position(
                float(ra[k]),
                float(dec[k]),
                float(dracosdec[k]),
                float(ddec[k]),
                float(alt[k]),
                float(az[k]),
                float(obs.range_km[k]),
                float(range_rate[k]),
                float(phase[k]),
                float(height[k]),
                float(solar_alt[k]),
                float(solar_az[k]),
                bool(illuminated[k]),
                obs.sat_gcrs[k].tolist(),
                obs.obs_gcrs[k].tolist(),
                jds[k],
            )
            for k in range(len(jds))
        ]


#: Former names of :class:`StandardPropagationStrategy`.  The Skyfield, SGP4
#: and test strategies computed the same quantities by different routes (the
#: SGP4 and test ones with approximate frame conversions); all now use the
#: single implementation above.
SkyfieldPropagationStrategy = StandardPropagationStrategy
SGP4PropagationStrategy = StandardPropagationStrategy
TestPropagationStrategy = StandardPropagationStrategy


def _fov_entries(
    orbital_data,
    obs,
    mask,
    angles,
    julian_dates,
    include_orbital_data,
    convert_omm_to_tle,
    date_times=None,
) -> list[dict[str, Any]]:
    """Result dictionaries for the instants in ``mask`` of one satellite.

    ``date_times`` are the UTC datetimes of ``julian_dates`` (whatever their
    time scale); they become each entry's ``date_time``.
    """
    idx = np.flatnonzero(mask)
    ra, dec = icrf2radec(obs.unit_vector[idx], unit_vector=True)
    alt, az, rng = obs.site.alt_az_range(obs.topo_itrs[idx])
    orbital_data_out = None
    if include_orbital_data:
        orbital_data_out = _orbital_data_dict(orbital_data, convert_omm_to_tle)
    entries = []
    for j, k in enumerate(idx):
        entry = {
            "ra": float(ra[j]),
            "dec": float(dec[j]),
            "altitude": float(alt[j]),
            "azimuth": float(az[j]),
            "range_km": float(rng[j]),
            "julian_date": julian_dates[k],
            "angle": float(np.degrees(angles[k])),
            **({"date_time": date_times[k]} if date_times is not None else {}),
            "name": orbital_data.satellite.sat_name,
            "norad_id": orbital_data.satellite.sat_number,
            "orbital_data_epoch": output_utils.format_date(orbital_data.epoch),
            "orbital_data_source": "tle" if isinstance(orbital_data, TLE) else "omm",
        }
        if orbital_data_out is not None:
            entry["orbital_data"] = orbital_data_out
        entries.append(entry)
    return entries


def _orbital_data_dict(orbital_data, convert_omm_to_tle: bool) -> dict[str, Any]:
    """The ``orbital_data`` block of an FOV result."""
    if isinstance(orbital_data, TLE):
        return {
            "tle_line1": orbital_data.tle_line1,
            "tle_line2": orbital_data.tle_line2,
            "source": orbital_data.data_source,
        }
    if convert_omm_to_tle and isinstance(orbital_data, OrbitalElements):
        line1, line2 = omm_to_tle_lines(orbital_data)
        return {
            "tle_line1": line1,
            "tle_line2": line2,
            "source": orbital_data.data_source,
        }
    return {
        "mean_motion": orbital_data.mean_motion,
        "eccentricity": orbital_data.eccentricity,
        "inclination": orbital_data.inclination,
        "ra_of_ascending_node": orbital_data.ra_of_ascending_node,
        "arg_of_pericenter": orbital_data.arg_of_pericenter,
        "mean_anomaly": orbital_data.mean_anomaly,
        "ephemeris_type": orbital_data.ephemeris_type,
        "classification_type": orbital_data.classification_type,
        "element_set_no": orbital_data.element_set_no,
        "rev_at_epoch": orbital_data.rev_at_epoch,
        "bstar": orbital_data.bstar,
        "mean_motion_dot": orbital_data.mean_motion_dot,
        "epoch": output_utils.format_date(orbital_data.epoch, fractional=True),
        "source": orbital_data.data_source,
    }


class FOVPropagationStrategy(BasePropagationStrategy):
    def propagate(
        self,
        julian_dates: float | list[float] | np.ndarray,
        orbital_data: OrbitalData | None,
        latitude: float,
        longitude: float,
        elevation: float,
        fov_center: tuple[float, float] = (0.0, 0.0),  # Default to (0,0)
        fov_radius: float = 0.0,  # Default to 0 degrees
        **kwargs,
    ) -> list[dict[str, Any]]:
        """
        Propagate satellite positions and check if they fall within FOV.

        Args:
            julian_dates: Single Julian date or array of Julian dates
            orbital_data: Domain orbital data (TLE or orbital elements).
            latitude: Observer latitude in degrees
            longitude: Observer longitude in degrees
            elevation: Observer elevation in meters
            fov_center: Tuple of (RA, Dec) in degrees. Defaults to (0,0)
            fov_radius: FOV radius in degrees. Defaults to 0
            **kwargs: ``time_scale`` of ``julian_dates`` (default UT1).

        Returns:
            List of dictionaries containing position data for points in FOV

        Raises:
            RuntimeError: If propagation fails due to invalid orbital data
            or numerical instability
        """
        if orbital_data is None:
            raise ValueError("orbital_data is required")
        jds = _as_list(julian_dates)
        try:
            epoch = Epoch.from_jd(
                np.array(jds), kwargs.get("time_scale") or DEFAULT_TIME_SCALE
            )
            obs = observe(
                orbital_data.to_sgp4_satellite(),
                Site(latitude, longitude, elevation),
                epoch,
            )
            if np.any(obs.range_km == 0):
                raise RuntimeError("Zero magnitude position vector detected")
            center = coordinate_systems.radec2icrf(fov_center[0], fov_center[1])
            angles = np.arccos(np.clip(obs.unit_vector @ center, -1.0, 1.0))
            mask = np.degrees(angles) < fov_radius
            if not np.any(mask):
                return []
            entries = _fov_entries(orbital_data, obs, mask, angles, jds, False, False)
            for e in entries:  # this strategy has never returned satellite metadata
                for key in (
                    "name",
                    "norad_id",
                    "orbital_data_epoch",
                    "orbital_data_source",
                ):
                    e.pop(key)
            return entries
        except Exception as e:
            raise RuntimeError(f"FOV propagation failed: {str(e)}") from e


def process_satellite_batch(
    args: tuple[Any, ...],
) -> tuple[list[dict[str, Any]], int, float]:
    """Process a batch of satellites for FOV calculations.

    The observer, Earth orientation and Sun are computed once for the batch
    (:class:`api.astro.Geometry`); each satellite then costs one SGP4 call
    and a few matrix products.

    Args:
        args: ``(orbital_data_batch, julian_dates, lat, lon, elev, fov_center,
            fov_radius, include_orbital_data, convert_omm_to_tle,
            illuminated_only[, time_scale])``

    Returns:
        tuple: (batch_results, satellites_processed, execution_time)
    """
    batch_start = time.time()
    (
        orbital_data_batch,
        julian_dates,
        lat,
        lon,
        elev,
        fov_center,
        fov_radius,
        include_orbital_data,
        convert_omm_to_tle,
        illuminated_only,
        *rest,
    ) = args
    time_scale = (rest[0] if rest else None) or DEFAULT_TIME_SCALE

    jds = _as_list(julian_dates)
    epoch = Epoch.from_jd(np.array(jds), time_scale)
    geometry = Geometry.at(Site(lat, lon, elev), epoch)
    center = coordinate_systems.radec2icrf(fov_center[0], fov_center[1])
    sun_dirs = (
        coordinate_systems.compute_earthsun_norms(epoch) if illuminated_only else None
    )
    date_times = epoch.to_datetime()

    # Build the SGP4 objects; a malformed element set is skipped with a warning.
    items, satellites = [], []
    for orbital_data in orbital_data_batch:
        try:
            satellites.append(orbital_data.to_sgp4_satellite())
            items.append(orbital_data)
        except Exception as e:
            logger.warning(
                "Error processing satellite %s: %s", orbital_data.satellite.sat_name, e
            )
    satellites_processed = len(orbital_data_batch)

    # Screen all satellites at once: positions only, one vectorised SGP4 call.
    batch_results: list[dict[str, Any]] = []
    if not satellites:
        return batch_results, satellites_processed, time.time() - batch_start
    sat_gcrs, topo, errors = geometry.topocentric_many(satellites)
    cos_sep = np.einsum("sni,i->sn", topo, center) / np.linalg.norm(topo, axis=-1)
    in_field = (cos_sep > np.cos(np.radians(fov_radius * 1.2))) & (errors == 0)
    if sun_dirs is not None:  # illuminated_only
        for k in np.flatnonzero(in_field.any(axis=1)):
            in_field[k] &= coordinate_systems.is_illuminated_precomputed(
                sat_gcrs[k].T, sun_dirs
            )

    # Full observation (velocities, rates, alt/az) only for what is in the field.
    for k in np.flatnonzero(in_field.any(axis=1)):
        orbital_data = items[k]
        try:
            obs = observe(satellites[k], geometry)
            angles = np.arccos(np.clip(obs.unit_vector @ center, -1.0, 1.0))
            batch_results.extend(
                _fov_entries(
                    orbital_data,
                    obs,
                    in_field[k],
                    angles,
                    jds,
                    include_orbital_data,
                    convert_omm_to_tle,
                    date_times,
                )
            )
        except Exception as e:
            logger.warning(
                "Error processing satellite %s: %s", orbital_data.satellite.sat_name, e
            )

    execution_time = time.time() - batch_start
    logger.info(
        "process_satellite_batch: %d satellites, %d results, %.2fs",
        satellites_processed,
        len(batch_results),
        execution_time,
    )
    return batch_results, satellites_processed, execution_time


def _run_batches_threadpool(
    args_list: list[tuple],
    max_workers: int,
    progress_callback: Callable[..., None] | None,
) -> tuple[list[dict[str, Any]], int]:
    """
    Run batches using ThreadPoolExecutor (sync path).
    """
    all_results = []
    satellites_processed = 0
    total_batches = len(args_list)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        completed = 0
        futures = [executor.submit(process_satellite_batch, args) for args in args_list]

        for future in concurrent.futures.as_completed(futures):
            try:
                batch_results, batch_sats, _ = future.result()
                all_results.extend(batch_results)
                satellites_processed += batch_sats
                completed += 1
                if progress_callback:
                    progress_percent = int((completed / total_batches) * 100)
                    progress_callback(
                        progress_percent, completed, total_batches, satellites_processed
                    )
            except Exception as e:
                logger.exception("Error processing batch: %s", e)

    return all_results, satellites_processed


class FOVParallelPropagationStrategy:
    """
    Propagate satellite positions and check if they fall within FOV.

    Supports two execution modes:
    - In-process: uses ThreadPoolExecutor (sync path; GIL-limited)
    - Distributed: batch_executor runs batches (e.g. Celery chord in fov_service);
      batch_serializer converts TLE batches to serializable form for the executor
    """

    def propagate(
        self,
        all_objects,
        jd_times,
        location,
        fov_center,
        fov_radius,
        batch_size=1000,
        max_workers=None,
        include_orbital_data=True,
        convert_omm_to_tle=False,
        illuminated_only=False,
        progress_callback=None,
        *,
        time_scale: str = DEFAULT_TIME_SCALE,
        batch_executor: Callable[..., list[tuple[list, int, float]]] | None = None,
        batch_serializer: Callable[[list], list] | None = None,
    ) -> tuple[list[dict[str, Any]], float, int]:
        """
        Propagate satellite positions and check if they fall within FOV.

        Args:
            all_tles: List of TLE objects
            jd_times: Array of Julian dates
            location: Observer's location
            fov_center: Tuple of (RA, Dec) in degrees. Defaults to (0,0)
            fov_radius: FOV radius in degrees. Defaults to 0
            batch_size: Number of satellites to process in each batch
            max_workers: Maximum number of workers (in-process mode only)
            include_orbital_data: Whether to include TLE data in results
            convert_omm_to_tle: Whether to return OMM orbital elements as an
                equivalent TLE in the results
            illuminated_only: Whether to only include illuminated satellites
            progress_callback: Optional callback for progress updates
            time_scale: Time scale of ``jd_times`` (default UT1)
            batch_executor: Callable(serialized_batches, common_args) -> list of
                (results, sats). When provided, runs distributed (e.g. Celery).
            batch_serializer: Callable(batch) -> serialized_batch. Required when
                batch_executor is provided; converts TLE batches for message passing.

        Returns:
            tuple: (
                results: List of dictionaries containing position data for points
                in FOV,
                execution_time: Total execution time in seconds,
                satellites_processed: Number of satellites processed
            )
        """
        all_results = []
        start_time = time.time()
        satellites_processed = 0
        lat = location.lat.value
        lon = location.lon.value
        elev = location.height.value

        satellite_batches = [
            all_objects[i : i + batch_size]
            for i in range(0, len(all_objects), batch_size)
        ]

        if batch_executor is not None:
            # Distributed mode
            if batch_serializer is None:
                raise ValueError("batch_serializer required when using batch_executor")
            serialized_batches = [
                batch_serializer(batch) for batch in satellite_batches
            ]
            common_args = {
                "jd_times": jd_times,
                "location_lat": lat,
                "location_lon": lon,
                "location_height": elev,
                "fov_center": fov_center,
                "fov_radius": fov_radius,
                "include_orbital_data": include_orbital_data,
                "convert_omm_to_tle": convert_omm_to_tle,
                "illuminated_only": illuminated_only,
                "time_scale": time_scale,
            }
            batch_results = batch_executor(serialized_batches, common_args)
            for item in batch_results:
                batch_result = item[0]
                batch_sats = item[1]
                all_results.extend(batch_result)
                satellites_processed += batch_sats
        else:
            # In-process mode (sync)
            if max_workers is None:
                max_workers = min(multiprocessing.cpu_count(), 16)
            args_list = [
                (
                    batch,
                    jd_times,
                    lat,
                    lon,
                    elev,
                    fov_center,
                    fov_radius,
                    include_orbital_data,
                    convert_omm_to_tle,
                    illuminated_only,
                    time_scale,
                )
                for batch in satellite_batches
            ]

            logger.debug(
                "Processing %d satellites in %d batches (%d workers)",
                len(all_objects),
                len(satellite_batches),
                max_workers,
            )
            all_results, satellites_processed = _run_batches_threadpool(
                args_list, max_workers, progress_callback
            )

        execution_time = time.time() - start_time
        logger.debug("Total execution time: %.2f seconds", execution_time)
        return all_results, execution_time, satellites_processed


class KroghPropagationStrategy(BasePropagationStrategy):  # pragma: no cover
    def __init__(self):
        """Initialize the Krogh propagation strategy."""
        self.ephemeris_data: InterpolableEphemeris | None = None
        self.sigma_points_dict: dict | None = None
        self.interpolated_splines: InterpolatedSplinesDict | None = None

    def load_ephemeris(
        self, ephemeris: InterpolableEphemeris, ephem_repo: AbstractEphemerisRepository
    ) -> None:
        """
        Load and parse ephemeris data from a file.

        Args:
            sat_number: Satellite NORAD number
            epoch: Epoch time for the ephemeris
        """
        self.ephemeris_data = ephemeris

        # Generate sigma points for this specific ephemeris
        import time

        start_time = time.time()
        print(f"Generating sigma points for ephemeris {ephemeris.id}")
        self.sigma_points_dict = generate_and_propagate_sigma_points(
            self.ephemeris_data
        )
        sigma_time = time.time() - start_time
        print(f"Sigma points generation took {sigma_time:.2f} seconds")

        # Generate splines on-demand since we disabled database storage
        start_time = time.time()
        print(f"Generating interpolated splines for ephemeris {ephemeris.id}")
        if ephemeris.id is None:
            raise ValueError(
                "Ephemeris ID is None, cannot retrieve interpolator splines"
            )
        interpolated_splines_obj = ephem_repo.get_interpolator_splines(ephemeris.id)
        if interpolated_splines_obj is None:
            interpolated_splines = interpolate_sigma_pointsKI(self.sigma_points_dict)
        else:
            interpolated_splines = interpolated_splines_obj.get_interpolated_splines()
        self.interpolated_splines = interpolated_splines
        spline_time = time.time() - start_time
        print(f"Spline generation took {spline_time:.2f} seconds")

    def propagate(
        self,
        julian_dates: float | list[float] | np.ndarray,
        orbital_data: OrbitalData | None,
        latitude: float,
        longitude: float,
        elevation: float,
        **kwargs,
    ) -> list[satellite_position_fov]:
        """
        Propagate satellite positions using Krogh interpolation.

        Ephemeris must be loaded first via load_ephemeris(). Pass ``None`` for
        ``orbital_data``; interpolation uses the loaded ephemeris only.

        The operator ephemeris is tabulated in UTC and its states are in the
        GCRS (see ``interpolation_utils.generate_and_propagate_sigma_points``),
        so the requested instants are converted to UTC Julian dates for the
        interpolation, whatever ``time_scale`` they were given in.

        Args:
            julian_dates: Single Julian date or array of Julian dates
            orbital_data: Unused; pass None
            latitude: Observer latitude in degrees
            longitude: Observer longitude in degrees
            elevation: Observer elevation in meters
            **kwargs: ``time_scale`` of ``julian_dates`` (default UT1).

        Returns:
            List of satellite positions
        """
        _ = orbital_data
        if self.interpolated_splines is None:
            raise ValueError("No ephemeris data loaded. Call load_ephemeris() first.")

        jds = _as_list(julian_dates)
        epoch = Epoch.from_jd(
            np.array(jds), kwargs.get("time_scale") or DEFAULT_TIME_SCALE
        )
        jd_utc = epoch.jd("utc")
        site = Site(latitude, longitude, elevation)
        obs_gcrs, _ = site.gcrs(epoch)

        results = []
        for k, jd in enumerate(jds):
            points = get_interpolated_sigma_points_KI(
                self.interpolated_splines, jd_utc[k]
            )
            topocentric = points.copy()
            topocentric[:, :3] -= obs_gcrs[k]  # velocities are kept geocentric
            mean_state, covariance = reconstruct_covariance_at_time(topocentric)
            topocentric_gcrs = mean_state[:3]
            ra, dec = icrf2radec(topocentric_gcrs)
            altitude, azimuth, range_km = calculate_satellite_observer_relative(
                topocentric_gcrs, latitude, longitude, epoch[k]
            )
            results.append(
                satellite_position_fov(
                    ra=ra,
                    dec=dec,
                    covariance=covariance,
                    angle=None,
                    altitude=altitude,
                    azimuth=azimuth,
                    range_km=range_km,
                    julian_date=float(jd),
                    name=None,  # added in fov_service
                    norad_id=None,  # added in fov_service
                    orbital_data_epoch=None,  # fov_service / fov_tasks when ephemeris
                    orbital_data_source=None,  # added in fov_service
                )
            )

        return results


class PropagationInfo:
    def __init__(
        self,
        propagation_strategy,
        julian_date,
        latitude,
        longitude,
        elevation,
        orbital_data: OrbitalData,
        time_scale: str = DEFAULT_TIME_SCALE,
    ):
        self.propagation_strategy = propagation_strategy
        self.julian_date = julian_date
        self.latitude = latitude
        self.longitude = longitude
        self.elevation = elevation
        self.orbital_data = orbital_data
        self.time_scale = time_scale

    def propagate(self):
        return self.propagation_strategy.propagate(
            self.julian_date,
            self.orbital_data,
            self.latitude,
            self.longitude,
            self.elevation,
            time_scale=self.time_scale,
        )
