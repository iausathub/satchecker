"""Time scales, reference frames and ephemerides for SatChecker.

This package replaces Skyfield.  It implements the IERS Conventions 2010
directly in NumPy and reads its data from the organisations that publish it
(see :mod:`api.astro.datafiles`):

* :mod:`~api.astro.timescales` -- UTC, TAI, TT, TDB, UT1, GPS; :class:`Epoch`.
* :mod:`~api.astro.eop` -- IERS polar motion, UT1-UTC and pole offsets.
* :mod:`~api.astro.frames` -- GCRS/ITRS (IAU 2006/2000A, CIO based), TEME,
  EME2000.
* :mod:`~api.astro.observer` -- WGS84 sites, altitude and azimuth.
* :mod:`~api.astro.spk` and :mod:`~api.astro.bodies` -- JPL DE440 Sun, Moon
  and Earth.
* :mod:`~api.astro.satellite` -- SGP4 element sets observed from a site.

Typical use::

    from api.astro import Epoch, Site, SGP4Satellite, observe

    epoch = Epoch.from_jd(jd_array, scale="utc")
    obs = observe(SGP4Satellite.from_tle(l1, l2), Site(lat, lon, h_m), epoch)
    ra, dec = obs.radec
"""

from api.astro.observer import Site
from api.astro.satellite import Geometry, Observation, SGP4Satellite, observe
from api.astro.timescales import SCALES, Epoch

__all__ = [
    "SCALES",
    "Epoch",
    "Geometry",
    "Observation",
    "SGP4Satellite",
    "Site",
    "observe",
]
