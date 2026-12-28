r"""Observer sites on the WGS84 ellipsoid, and local horizon coordinates.

Geodetic latitude :math:`\varphi`, east longitude :math:`\lambda` and height
:math:`h` above the WGS84 ellipsoid (a = 6378.137 km, f = 1/298.257223563)
give the ITRS position

.. math::

    \mathbf r = \begin{pmatrix}(N + h)\cos\varphi\cos\lambda\\
                (N + h)\cos\varphi\sin\lambda\\
                (N(1-e^2) + h)\sin\varphi\end{pmatrix},\qquad
    N = \frac{a}{\sqrt{1 - e^2\sin^2\varphi}},\ e^2 = f(2-f).

Altitude and azimuth (north through east) are measured from the ellipsoid
normal at the site, in the ITRS, so they include polar motion.  No
atmospheric refraction is applied.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from api.astro import frames
from api.astro.timescales import Epoch

WGS84_A_KM = 6378.137
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)


def geodetic_to_itrs(lat_deg, lon_deg, height_m) -> np.ndarray:
    """ITRS position(s) [km] of geodetic latitude, east longitude, height."""
    lat, lon = np.radians(lat_deg), np.radians(lon_deg)
    h = np.asarray(height_m, float) / 1000.0
    n = WGS84_A_KM / np.sqrt(1.0 - WGS84_E2 * np.sin(lat) ** 2)
    return np.stack(
        [
            (n + h) * np.cos(lat) * np.cos(lon),
            (n + h) * np.cos(lat) * np.sin(lon),
            (n * (1.0 - WGS84_E2) + h) * np.sin(lat),
        ],
        axis=-1,
    )


def itrs_to_geodetic(r_km: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Geodetic latitude, longitude [deg] and height [km] of ITRS points (N, 3).

    Bowring's iteration; three passes give better than 0.1 mm from the
    surface to beyond GEO.
    """
    r = np.atleast_2d(r_km)
    x, y, z = r[:, 0], r[:, 1], r[:, 2]
    p = np.hypot(x, y)
    b = WGS84_A_KM * (1.0 - WGS84_F)
    ep2 = WGS84_E2 / (1.0 - WGS84_E2)
    lat = np.arctan2(z, p * (1.0 - WGS84_E2))
    for _ in range(3):
        beta = np.arctan2((1.0 - WGS84_F) * np.sin(lat), np.cos(lat))
        lat = np.arctan2(
            z + ep2 * b * np.sin(beta) ** 3,
            p - WGS84_E2 * WGS84_A_KM * np.cos(beta) ** 3,
        )
    n = WGS84_A_KM / np.sqrt(1.0 - WGS84_E2 * np.sin(lat) ** 2)
    with np.errstate(invalid="ignore", divide="ignore"):
        h = np.where(
            np.abs(np.cos(lat)) > 1e-10,
            p / np.cos(lat) - n,
            np.abs(z) - b,
        )
    return np.degrees(lat), np.degrees(np.arctan2(y, x)), h


def enu_matrix(lat_deg: float, lon_deg: float) -> np.ndarray:
    """Rows: east, north, up unit vectors of the site, in ITRS."""
    lat, lon = np.radians(lat_deg), np.radians(lon_deg)
    sl, cl, sp, cp = np.sin(lon), np.cos(lon), np.sin(lat), np.cos(lat)
    return np.array(
        [
            [-sl, cl, 0.0],
            [-sp * cl, -sp * sl, cp],
            [cp * cl, cp * sl, sp],
        ]
    )


@lru_cache(maxsize=256)
def _site_itrs(latitude: float, longitude: float, elevation: float) -> np.ndarray:
    r = np.asarray(geodetic_to_itrs(latitude, longitude, elevation), float)
    r.setflags(write=False)
    return r


@dataclass(frozen=True)
class Site:
    """An observer at fixed geodetic coordinates (WGS84)."""

    latitude: float  # deg
    longitude: float  # deg, east positive
    elevation: float  # m above the ellipsoid

    @property
    def itrs(self) -> np.ndarray:
        """ITRS position [km], shape (3,), read-only and cached per site."""
        return _site_itrs(
            float(self.latitude), float(self.longitude), float(self.elevation)
        )

    def gcrs(
        self, epoch: Epoch, rotation: frames.EarthRotation | None = None
    ) -> tuple[np.ndarray, np.ndarray]:
        """GCRS position and velocity [km, km/s], shape (N, 3) each."""
        rotation = rotation or frames.gcrs_to_itrs(epoch)
        r = np.broadcast_to(self.itrs, (len(epoch), 3))
        return rotation.from_itrs(r, np.zeros_like(r))

    def alt_az_range(self, topo_itrs: np.ndarray):
        """Altitude, azimuth [deg] and range [km] of ITRS vectors from the site."""
        enu = topo_itrs @ enu_matrix(self.latitude, self.longitude).T
        rng = np.linalg.norm(enu, axis=-1)
        alt = np.degrees(np.arcsin(np.clip(enu[:, 2] / rng, -1.0, 1.0)))
        az = np.degrees(np.arctan2(enu[:, 0], enu[:, 1])) % 360.0
        return alt, az, rng
