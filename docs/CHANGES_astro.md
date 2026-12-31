# Replacing Skyfield with `api.astro`

Based on `develop` at commit `b5e196d` (2026-12-28).

SatChecker no longer uses Skyfield. Time scales, Earth orientation, reference
frames and the solar-system ephemeris now come from a small in-house package,
`src/api/astro/` (about 1,900 lines of NumPy). It reads IERS, USNO and JPL data
directly from their sources. Every frame transformation from a TLE or operator
ephemeris to a topocentric GCRS direction is written out explicitly. The work
also fixed 15 time and frame errors, which ranged from 20 µs to 0.36°.

Contents:

1. [What changed for API users](#1-what-changed-for-api-users)
2. [The `api.astro` package](#2-the-apiastro-package)
3. [Changed Python functions](#3-changed-python-functions)
4. [Error inventory](#4-error-inventory)
5. [Numerical differences from the deployed code](#5-numerical-differences-from-the-deployed-code)
6. [Validation](#6-validation)
7. [Performance](#7-performance)
8. [Deployment and migration notes](#8-deployment-and-migration-notes)
9. [Not changed](#9-not-changed)

The tables in sections 4–7 are also available as CSV files in `docs/astro_tables/`
(`error_inventory.csv`, `benchmarks_old_vs_new.csv`,
`audit_rerun_same_tle.csv`, `gnss_truth_rerun.csv`,
`starlink_now_rerun.csv`).

---

## 1. What changed for API users

### New request parameter `time_scale`

The nine ephemeris and FOV routes accept `time_scale`:

| Value | Meaning of the input Julian date(s) |
| --- | --- |
| `ut1` (default) | UT1, as SatChecker always read them; existing clients get the same interpretation |
| `utc` | UTC, for example a FITS `DATE-OBS` converted to JD |
| `tt`, `tai`, `tdb` | the corresponding scales |

An invalid value returns HTTP 400. `julian_date=0` still means "at the element-set
epoch", and the epoch now includes its fraction of a day.

The default stays `ut1` so existing results keep their meaning. Most observing
metadata (FITS, MPC) is UTC, so clients that send such times should pass
`time_scale=utc`. On 2026-12-28 the difference is UT1−UTC = −0.119 s, which is
377″ for a Starlink at 481 km range.

### New response block `time_system`

```json
"time_system": {
  "input_time_scale": "utc",
  "ut1_minus_utc_s": -0.1194301,
  "eop_source": "IERS finals2000A.all (20087 days to MJD 61770)",
  "eop_file_updated": "2026-12-28T12:37:02+00:00",
  "eop_predicted": true,
  "warnings": []
}
```

`warnings` reports three conditions: an EOP file more than 30 days old, instants
outside the EOP table, and instants beyond the expiry of the IERS leap-second
file. `eop_predicted` is true when any instant uses Bulletin A predictions
rather than observed values.

### Output precision

- `julian_date` is returned to 1e-10 day (8.6 µs), instead of 1e-8 day (0.86 ms).
- `date_time` keeps fractional seconds.
- `orbital_data_epoch` keeps the OMM epoch's fractional seconds; before, they were truncated to whole seconds.

### Positions

Results are now consistent with the IAU 2006/2000A CIO-based transformation and
current IERS EOP, including polar motion. Sections 4 and 5 give the sizes.

Satellite positions remain geometric GCRS directions, as before: neither light
time nor aberration is applied. A position measured on an image against
catalogue stars (the astrometric place) differs from them by about
`−(v_sat + v_earth)·ρ/c`:

- the annual aberration, up to 20.5″ at any range;
- the satellite's motion during the light time, about 5″ at LEO.

Compare measured streaks with that in mind. Light time is available in the
library (`observe(..., light_time=True)`); neither correction is exposed as an
API parameter yet.

The Sun used for illumination, phase angle and solar elevation is now the
apparent geocentric Sun (light time and annual aberration), 20.8″ from the
geometric Sun used before.

---

## 2. The `api.astro` package

| Module | Content |
| --- | --- |
| `timescales.py` | `Epoch`: instants held as a two-part TT Julian date. Conversions to and from UTC, UT1, TAI, GPS and TDB. UTC↔TAI follows SOFA `iauUtctai`, with leap seconds and the 1961–1971 rate offsets from USNO `tai-utc.dat`, checked against the expiry date in IERS `Leap_Second.dat`. TDB−TT uses the series of USNO Circular 179, eq. 2.6 (< 10 µs). |
| `eop.py` | Reads IERS `finals2000A` (Bulletin B values where present, otherwise A). Interpolates UT1−TAI, polar motion and dX, dY with 4-point Lagrange interpolation, and reports predicted values and file age. |
| `frames.py` | GCRS→CIRS from X, Y, s (IAU 2006/2000A, 1311 frequencies, 4079 terms, built from SOFA `xy06.c` and `s06.c`), evaluated on an hourly TT grid and interpolated. Also the Earth rotation angle, GMST82, polar motion with s′, TEME→ITRS, and the EME2000 frame bias. |
| `spk.py` | Minimal memory-mapped reader for JPL SPK type-2 (Chebyshev) segments. |
| `bodies.py` | Sun, Moon and Earth from DE440, at TDB, with optional light-time iteration. |
| `observer.py` | WGS84 geodetic↔ITRS (Bowring inverse), the ENU matrix, and the `Site` class. |
| `satellite.py` | `SGP4Satellite` (from TLE or OMM; propagates on elapsed TT), `Observation`, `Geometry` (all quantities that do not depend on the satellite, computed once per batch), `observe()`, and vectorised propagation of many satellites. |
| `datafiles.py` | Downloads and refreshes the data files over HTTPS, under a lock file, from the IERS, USNO and NAIF servers. |
| `tools/build_cip_series.py` | Rebuilds `data/iau2006_cip_series.npz` from the SOFA C sources (release 2023-10-11). |

The full mathematics is in the paper (`docs/paper/astro_frames.pdf`, source `astro_frames.tex`).

Data sources and refresh intervals:

| File | Source | Refresh |
| --- | --- | --- |
| `finals2000A.all` | IERS data centre (`datacenter.iers.org`); USNO mirror as fallback | daily |
| `Leap_Second.dat` | IERS (`hpiers.obspm.fr`) | weekly |
| `tai-utc.dat` | USNO (`maia.usno.navy.mil`) | weekly |
| `de440.bsp` | JPL NAIF (`naif.jpl.nasa.gov`); JPL SSD as fallback | once (114 MB, 1550–2650) |

---

## 3. Changed Python functions

### Removed

| Removed | Replacement |
| --- | --- |
| `api.utils.skyfield_loader` | `api.astro.datafiles`, `api.astro.bodies.ephemeris()` |
| `OrbitalData.to_earth_satellite(ts)` (TLE, OrbitalElements) | `to_sgp4_satellite()` → `api.astro.SGP4Satellite` |
| `coordinate_systems.load_earth_sun()` | `api.astro.bodies` |
| `propagation_strategies.get_timescale()`, `_get_timescale()` | not needed |
| `SGP4PropagationStrategy`, `TestPropagationStrategy` (unused) | `StandardPropagationStrategy` |
| `orbital_data_generation.ut1_jd_from_datetime`, `sgp4_epoch_days_from_ut1_jd` | `utc_jd_from_datetime`, `sgp4_epoch_days_from_utc_jd` (the fit is now on UTC) |

`SkyfieldPropagationStrategy` remains as an alias of
`StandardPropagationStrategy`, so existing imports keep working.

### Changed signature or behaviour

All new parameters are optional and keyword-compatible.

| Function | Change |
| --- | --- |
| `coordinate_systems.tle_to_icrf_state(l1, l2, jd, time_scale="ut1")` | Full IAU 2006/2000A transformation. `jd == 0` now means the element-set epoch including its day fraction. |
| `coordinate_systems.ecef_to_itrs(r)` | Now the identity (ECEF *is* ITRS here). Before, x was divided by 1+f. Raises `IndexError` for non-3-vectors. |
| `coordinate_systems.itrs_to_gcrs(r, jd, time_scale="ut1")` | Full GCRS↔ITRS rotation. Before, it applied GAST only, with no precession-nutation, bias or polar motion. |
| `coordinate_systems.az_el_to_ra_dec(...)` | Goes through ITRS→GCRS. Before, the hour angle came from `arccos`, so its sign was lost east of the meridian. |
| `coordinate_systems.calculate_satellite_observer_relative(...)` | Uses the full Earth rotation. |
| `coordinate_systems.calculate_current_position(lat, lon, h)` | Returns an `api.astro.Site` instead of a Skyfield `GeographicPosition`. |
| `coordinate_systems.get_earth_sun_positions(t, time_scale="ut1")` | DE440 instead of DE430t. Results are cached per instant and returned read-only. |
| `coordinate_systems.is_illuminated`, `is_illuminated_vectorized`, `compute_earthsun_norms`, `get_phase_angle` | Apparent DE440 Sun (light time and annual aberration, `api.astro.bodies.apparent_sun`); take `time_scale`. |
| new: `coordinate_systems.as_epoch`, `shadow_mask`, `phase_angles`, `SHADOW_RADIUS_KM` | Vectorised helpers. |
| `time_utils.jd_to_gst(jd_utc, eqeq_deg)` | GMST at UT1 from IERS EOP plus the equation of the equinoxes. Before, it added Δψ and assumed TT−UTC = 69.184 s. |
| `time_utils.get_ut1_utc(...)` | From IERS finals via `api.astro.eop`. |
| new: `time_utils.utc_datetime(jd, time_scale="ut1")` | |
| `propagation_strategies.StandardPropagationStrategy.propagate(..., time_scale=, light_time=False)` | Errors from SGP4 give NaN rows with a logged warning, as before. |
| `propagation_strategies.process_satellite_batch(args)` | Optional 11th element `time_scale`. One vectorised SGP4 screen per batch, then full results for satellites in the field only. |
| `propagation_strategies.FOVParallelPropagationStrategy.propagate(..., time_scale=)` | |
| `propagation_strategies.PropagationInfo(..., time_scale=)` | |
| `interpolation_utils` (Krogh) | Reads input JDs on the same scale as the TLE path. Applies the EME2000→GCRS frame bias to operator positions and velocities. New `uvw_to_inertial_covariance` rotates UVW covariances to the inertial frame instead of adding them unrotated. |
| `output_utils.format_date(date, fractional=False)`; `fov_data_to_json(..., precision_date=10, time_scale=)`; `position_data_to_json(..., precision_date=10, time_system=)` | |
| `validation_service.jd_arange(a, b, dr, decimals=11, time_scale="ut1")`; new `_time_scale(request)` | |
| `orbital_data_utils.omm_to_tle_lines` | Built from `to_sgp4_satellite().satrec`. |
| `data.frame_transforms`: new `operator_gcrs`, `gcrs_to_teme`, `EME2000_LABELS` | |
| `data.orbital_data_generation` | Fits on UTC epochs with WGS72 constants. The seed elements come from the TEME state (new `osculating_elements`, `jday_datetime`). |
| `data.tle_utils.insert_record` | Lost its unused `timescale` argument. |
| `data.ephemeris_utils.parse_ephemeris_file` | Keeps timestamps to the microsecond. Refuses a file whose header times name a scale other than UTC (TAI, GPS, TT, ...); a missing or unfamiliar label is read as UTC with a warning, so a header-format change does not stop ingestion. |
| `api.astro.SGP4Satellite.from_omm`; new `data.tle_utils.check_record_time_system` (called for every ingested record) | Refuse an OMM whose `TIME_SYSTEM` names a scale other than UTC; a record without `TIME_SYSTEM` is taken as UTC. A refused record is skipped and logged by the existing per-record path. |
| new `api.astro.timescales.check_utc_label`, `NON_UTC_TIME_SYSTEMS` | Shared classification of time-system labels (`utc`, `unlabelled`, `unknown`; raises for a named non-UTC scale). |

---

## 4. Error inventory

Each error was measured with an independent reference (ERFA's IAU 2006/2000A,
SGP4 and IERS finals2000A), applying the error the way the old code made it.
Two geometries:

- **LEO:** STARLINK-4162 at the peak of its highest pass over Rubin on 2026-12-28 (range 481 km, elevation 77.5°).
- **GEO-like:** SYNCOM 1 (1.16 rev/day, |r| = 35,087 km) from a site 30° S under it (range 29,243 km).

"Time" is the size of the error as a time offset where it is one.
"Position" is the displacement of the topocentric vector.

| # | Error | Where | Time | LEO | LEO position | GEO | GEO position |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `itrs_to_gcrs` rotated by GAST only (no precession-nutation, bias) | `coordinate_systems` (observer GCRS) | – | 11,524″ (3.2°) | 26.9 km | 182″ | 26.0 km |
| 2 | Leap second between element epoch and request not counted | SGP4 time since epoch | 1 s | 3,271″ | 7.6 km | 24.7″ | 3.5 km |
| 3 | OMM epoch truncated to whole seconds (worst case) | OMM ingest | ≤ 1 s | ≤ 3,271″ | ≤ 7.6 km | ≤ 24.7″ | ≤ 3.5 km |
| 4 | `ecef_to_itrs` divided x by 1+f | `coordinate_systems` | – | 2,296″ | 6.1 km | 21.3″ | 3.1 km |
| 5 | Skyfield 1.53's bundled UT1−UTC (0.251 s off IERS on 2026-12-28) | all propagation | 0.251 s | 821″ | 1.9 km | 6.2″ | 879 m |
| 6 | Generated TLE epoch: UT1 stored as UTC | TLE fitting | 0.119 s | 391″ | 911 m | 2.9″ | 418 m |
| 7 | Input JD silently read as UT1 when it was UTC | ephemeris, FOV | 0.119 s | 377″ | 879 m | 2.6″ | 375 m |
| 8 | Krogh path read the same JD as UTC (inconsistent with the TLE path) | Krogh interpolation | 0.119 s | 377″ | 879 m | 2.6″ | 375 m |
| 9 | `jd_to_gst`: GMST + Δψ instead of + equation of the equinoxes | `time_utils` | 59 ms of rotation | 10.0″ | 24 m (observer) | 0.17″ | 24 m |
| 10 | No polar motion at the observer | observer ITRS→GCRS | – | 4.8″ | 11.2 m | 0.072″ | 11.3 m |
| 11 | Returned `julian_date` rounded to 1e-8 d (worst case) | API output | 0.43 ms | 1.4″ | 3.3 m | 0.011″ | 1.5 m |
| 12 | MEME/EME2000 used as GCRS (no frame bias) | Starlink operator ephemerides | – | 0.30″ | 0.72 m | 0.021″ | 2.9 m |
| 13 | Single-float JD (half the 2.4e6 d float spacing) | time handling | 20 µs | 0.065″ | 0.15 m | 0.0005″ | 0.07 m |
| 14 | Geometric Sun used, not the apparent Sun (20.8″, almost all annual aberration; light time alone is 0.007″) | illumination, phase angle, solar elevation | – | shadow edge 0.69 km, entry/exit 0.09 s | | shadow edge 3.5 km, ~1 s | |
| 15 | TT used where TDB belongs at the JPL ephemeris (1.7 ms) | Sun/Moon lookup | 1.7 ms | Sun 0.07 mas, Moon 0.93 mas | | | |

All 15 are fixed on this branch. These errors were also fixed but are not
single-number position errors:

- **RA rate wrap:** a finite difference across RA 0/360 gave rates such as −168°/s. The rates are now analytic.
- **UVW covariance:** it was added to inertial states without rotation; it is now rotated to the inertial frame.
- **WGS84 constants in TLE fitting:** SGP4 element sets are defined with WGS72, so a fit made with WGS84 is wrong when read back. The same STARLINK-4162 elements propagated with WGS84 instead of WGS72 differ by 17 m at epoch, 24–49 m within a day and 88 m after three days.
- **Seed elements from GCRS:** the TLE fit's seed elements came from the GCRS state, not the TEME state. The fit converges either way, but more slowly.
- **astropy IERS data:** `astropy-iers-data` is pinned at 2025.5 in the API requirements. Positions no longer depend on it. astropy still converts request times to UTC datetimes to choose element sets from the database, where 0.25 s does not matter.

Errors 1, 4 and 9 sat in helper functions on the observer and alt/az paths.
They did not touch the main RA/Dec path, which ran through Skyfield. Errors 5
and 7 dominated every deployed position; the earlier audit measured 396–732″
for STARLINK-4162.

---

## 5. Numerical differences from the deployed code

Golden comparison: 40 TLEs (dates in 2019, 2023, 2025 and 2026) × 3 sites × 61 instants at 10 s spacing.

| Compared with | Topocentric RA/Dec | Satellite GCRS | Observer GCRS | Phase angle | Illumination flag |
| --- | --- | --- | --- | --- | --- |
| Skyfield, same IERS EOP | ≤ 4.76″ (polar motion at close range) | ≤ 0.52 m | 4.5–14 m (polar motion) | ≤ 0.0059° (apparent Sun) | identical |
| Deployed code (Skyfield 1.53 built-in UT1−UTC) | up to 819″ (2026 Starlinks) | up to 1.9 km | | | |

Solar elevation differs from Skyfield's by 8–20.5″, because the Sun is now the apparent Sun (annual aberration). It agrees with astropy's AltAz to 0.17″; the remainder is diurnal aberration, which is not applied.

---

## 6. Validation

Unit tests in `tests/unit/test_astro.py` (27 tests; pyerfa, astropy and jplephem are used only there, and are all installed in CI so every row below actually runs):

| Quantity | Reference | Agreement |
| --- | --- | --- |
| UTC→TAI and back, incl. leap days and 1961–1971 | ERFA `utctai` | < 1 ns |
| CIP X, Y, s from the series | ERFA `xy06`, `s06` | < 0.01 µas |
| Hourly-grid interpolation of X, Y, s | direct series | 0.0009 µas |
| CIP X, Y vs the IAU 2006/2000A matrix | ERFA `xys06a` | X 1.0 µas, Y 2.1 µas |
| GCRS→ITRS matrix | ERFA `c2tcio` | < 1e-14 |
| ERA, GMST82, frame bias, polar-motion matrix | ERFA | exact |
| TEME→GCRS of SGP4 states | astropy | ~1 cm |
| Observer GCRS | astropy | 5 mm |
| Geodetic↔ITRS | ERFA `gd2gc`, `gc2gd` | < 1 µm, < 1e-10° |
| DE440 Sun, Earth / Moon | jplephem | 0.014 mm, 0.0125 mm / 1.0 mm |
| Topocentric RA/Dec | astropy, same EOP | ≤ 5 mas |
| Aberration of the apparent Sun | ERFA `ab` | < 1e-4″ |
| Apparent Sun, end to end | astropy `get_sun` | < 0.1″ |
| RA/Dec rates | central finite differences, two-part JD | < 1e-6 (absolute, rate units) |

Re-run of the SatChecker audit on the new code (same inputs as the audit,
reference = SGP4 + astropy with IERS EOP):

| Check | Result |
| --- | --- |
| Same-TLE replication, 521 objects in 72 queries (2019–2025, 3 sites), JDs read as UTC | median 0.3 mas, max 3.8 mas (deployed code: median 3.66″) |
| Same, JDs read as UT1 | median 0.5 mas, max 71 mas; the excess is UT1−UTC interpolation (4-point Lagrange vs astropy's linear, ≤ 28 µs) |
| IGS final orbits, 6 GPS satellites × 2 readings, 2025-03-15 | new code within 0.8 mas of the TLE's own error (median 19.24″) in both readings; deployed code off by up to 1.4″ more in the UTC reading |
| Today's case (2026-12-28, CTIO) | STARLINK-4162 0.002″ (deployed 398.6″), STARLINK-30345 0.002″ (386.5″), SYNCOM 1 0.00004″ (3.5″) |

---

## 7. Performance

Mean times, same machine. "Repo" rows are SatChecker's own
`tests/benchmark` suite. The other rows propagate 1,000 catalogue TLEs from
CTIO.

| Benchmark | Old | New | Speed-up |
| --- | --- | --- | --- |
| repo: `tle_to_icrf_state` | 1.93 ms | 0.091 ms | 21× |
| repo: `jd_to_gst` | 0.31 ms | 0.073 ms | 4.2× |
| repo: `fov_propagation_strategy` | 0.53 ms | 0.19 ms | 2.7× |
| repo: standard (formerly Skyfield) strategy | 1.51 ms | 0.70 ms | 2.2× |
| repo: `is_illuminated` | 5.4 µs | 1.9 µs | 2.9× |
| repo: `get_phase_angle` | 4.5 µs | 3.0 µs | 1.5× |
| repo: `get_satellites_above_horizon_complete` | 3.10 ms | 2.14 ms | 1.45× |
| repo: full single-position pipeline | 0.165 ms | 0.158 ms | 1.05× |
| repo: `get_earth_sun_positions` (cache hit) | 0.06 µs | 0.22 µs | 0.25× |
| repo: `icrf2radec`, `calculate_lst`, setup benchmarks (code unchanged) | | | 0.90–1.03× (noise) |
| ephemeris, 1 instant | 1.48 ms | 0.70 ms | 2.1× |
| ephemeris, 100 instants | 138 ms | 2.2 ms | 63× |
| ephemeris, 1,000 instants | 3.24 s | 27 ms | 118× |
| FOV batch, 1,000 satellites × 30 instants, 5° field | 122 ms | 22 ms | 5.5× |
| FOV batch, 1,000 × 300, 5° field | 318 ms | 178 ms | 1.8× |
| FOV batch, 1,000 × 30, 180° field | 400 ms | 206 ms | 1.9× |
| FOV batch, 1,000 × 300, 180° field | 2.59 s | 1.07 s | 2.4× |

`get_satellites_above_horizon_complete` failed on `101c512` (missing argument).
It was fixed on this branch and timed on both trees with the fixed test.

Where the speed comes from:

- the CIP X, Y, s are evaluated on a cached hourly grid;
- rotations are cached per `Epoch`, with a small LRU for short repeated epochs;
- the EOP columns are interpolated together;
- FOV batches use one vectorised `SatrecArray` call for all satellites;
- single-position helpers use scalar fast paths.

---

## 8. Deployment and migration notes

- **Requirements:** `skyfield` is removed from `src/api/requirements.txt` and `src/data/requirements.txt`. `sgp4` and `numpy` are the only *runtime* dependencies of `api.astro`; `jplephem` is no longer a runtime dependency but remains in `src/api/requirements.txt` as a **test-only** dependency, because it is the independent reference the SPK reader is validated against in `tests/unit/test_astro.py` and CI must install it for that test to run.
- **Data directory:** `SATCHECKER_ASTRO_DATA_DIR`, falling back to `SKYFIELD_DATA_DIR`, then the working directory. The API and Celery Dockerfiles download the four files into `/app/astro-data` at build time and set the variable. The data image copies `api/astro` and stores the IERS and USNO files in the same way, without DE440, which its jobs do not use. At run time the files refresh themselves (EOP daily, leap seconds weekly). If a download fails, the existing file is kept, with a warning in the logs and in `time_system.warnings` once the file is older than 30 days.
- **Disk:** DE440 is 114 MB, replacing DE430t (128 MB). DE440s (32 MB, 1849–2150) would also do if disk matters; change `datafiles.DE440`.
- **Clients:** nothing breaks. Clients that send UTC times should add `time_scale=utc`. The response gains the `time_system` key.
- **Astropy's IERS table is not used.** Request times on UT1 are converted with `api.astro`, so the service does not depend on Astropy downloading a second copy of the EOP data.
- **Changelog fragments:** `src/api/changes/+astro-replaces-skyfield.changed.md`, `+time-scale-parameter.feature.md`, `+astro-time-frame-fixes.bugfix.md`, `+eop-single-source.bugfix.md`, `+remove-skyfield.removal.md`.

---

## 9. Not changed

- **Nearest-epoch TLE selection.** SatChecker can still pick an element set whose epoch is after the requested time. This is a separate change.
- **Krogh and sigma-point covariance mathematics.** Unchanged beyond the frame calls and the UVW rotation.
- **Default time scale.** It stays UT1. Making UTC the default would match FITS `DATE-OBS`, but would change existing results.
- **Positions.** They stay geometric (no aberration, no light time); see section 1 for what that means against star-calibrated astrometry. Light time is available in the library only.
