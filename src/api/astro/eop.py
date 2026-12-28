"""Earth orientation parameters (EOP) from IERS ``finals2000A.all``.

The file has one row per UTC day (MJD at 0h UTC) with polar motion
(x_p, y_p), UT1 - UTC and the celestial pole offsets (dX, dY) with respect to
the IAU 2006/2000A precession-nutation.  Bulletin B (final) values are used
where present, otherwise Bulletin A (rapid, then predicted) values.  Fixed
columns follow the file's readme (``readme.finals2000A``).

Between rows the values are interpolated with a 4-point Lagrange polynomial,
as recommended by the IERS (Conventions 2010, Section 5.5.1).  UT1 is
interpolated as UT1 - TAI, which, unlike UT1 - UTC, has no 1 s steps at
leap seconds.  Diurnal and sub-diurnal ocean-tide and libration terms
(< 0.1 ms in UT1, < 0.5 mas in polar motion) are not added; at LEO they move a
satellite by less than 0.01 arcsec.

Outside the table (before 1973 or past the end of the predictions, about a
year ahead) the nearest row's value is held and :meth:`EOPTable.flags`
reports it, so that callers can warn the user.
"""

from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np

from api.astro import datafiles, timescales

ARCSEC = np.pi / (180.0 * 3600.0)


@dataclass(frozen=True)
class EOPTable:
    """Daily IERS EOP, ready for interpolation."""

    mjd: np.ndarray  # UTC MJD at 0h, consecutive days
    xp: np.ndarray  # rad
    yp: np.ndarray  # rad
    ut1_tai: np.ndarray  # s
    dx: np.ndarray  # rad
    dy: np.ndarray  # rad
    predicted: np.ndarray  # bool: UT1 value is a Bulletin A prediction
    source: str
    tai_minus_utc: np.ndarray  # s, at each row (to map TAI MJD to UTC MJD)
    file_updated: float = 0.0  # POSIX time the local file was last written

    # ----- interpolation ------------------------------------------------
    def _interp(self, values: np.ndarray, mjd_tai: np.ndarray) -> np.ndarray:
        """4-point Lagrange interpolation on the daily grid (held at the ends).

        ``values`` has the days on its last axis; several quantities can be
        interpolated at once.  The rows are at 0h UTC, so the TAI argument is
        first mapped to UTC.
        """
        mjd_tai = np.asarray(mjd_tai, float)
        n = len(self.mjd)
        # TAI - UTC of the row's day.  In the last ~37 s of the UTC day before
        # a leap second the TAI date is already on the next row; that moves the
        # argument by 1 s, which changes UT1 - TAI by < 0.1 us.
        day = np.clip((mjd_tai - self.mjd[0]).astype(np.int64), 0, n - 1)
        mjd_utc = mjd_tai - self.tai_minus_utc[day] / 86400.0
        x = np.clip(mjd_utc - self.mjd[0], 0.0, n - 1.0)
        i = np.clip(np.floor(x).astype(int), 1, n - 3)  # nodes i-1 .. i+2
        p = x - i  # in [0, 1) inside the table, [-1, 2] at its ends
        w = (
            -p * (p - 1) * (p - 2) / 6,
            (p + 1) * (p - 1) * (p - 2) / 2,
            -(p + 1) * p * (p - 2) / 2,
            (p + 1) * p * (p - 1) / 6,
        )
        return sum(wk * values[..., i - 1 + k] for k, wk in enumerate(w))

    def at(self, mjd_tai) -> dict[str, np.ndarray]:
        """All interpolated quantities at once: ut1_tai [s], xp, yp, dx, dy [rad]."""
        stacked = self._stacked()
        ut1_tai, xp, yp, dx, dy = self._interp(stacked, mjd_tai)
        return {"ut1_tai": ut1_tai, "xp": xp, "yp": yp, "dx": dx, "dy": dy}

    def _stacked(self) -> np.ndarray:
        """(5, days) array of ut1_tai, xp, yp, dx, dy, built on first use."""
        cached = self.__dict__.get("_stacked_values")
        if cached is None:
            cached = np.stack([self.ut1_tai, self.xp, self.yp, self.dx, self.dy])
            object.__setattr__(self, "_stacked_values", cached)
        return cached

    def ut1_minus_tai(self, mjd_tai) -> np.ndarray:
        """UT1 - TAI [s]."""
        return self._interp(self.ut1_tai, mjd_tai)

    def polar_motion(self, mjd_tai) -> tuple[np.ndarray, np.ndarray]:
        """(x_p, y_p) [rad]."""
        return self._interp(self.xp, mjd_tai), self._interp(self.yp, mjd_tai)

    def pole_offsets(self, mjd_tai) -> tuple[np.ndarray, np.ndarray]:
        """(dX, dY) [rad], to be added to the IAU 2006/2000A CIP X, Y."""
        return self._interp(self.dx, mjd_tai), self._interp(self.dy, mjd_tai)

    def ut1_minus_utc(self, epoch: timescales.Epoch) -> np.ndarray:
        """UT1 - UTC [s] at the instants of ``epoch`` (for reporting)."""
        u1, u2 = epoch.utc
        b1, b2 = epoch.ut1
        return ((b1 - u1) + (b2 - u2)) * timescales.DAY_S

    def flags(self, mjd_tai) -> dict[str, np.ndarray]:
        """Where the EOP used are predicted or held beyond the table."""
        mjd = np.asarray(mjd_tai, float) - 37.0 / 86400.0  # to UTC, near enough
        i = np.clip(np.round(mjd - self.mjd[0]).astype(int), 0, len(self.mjd) - 1)
        return {
            "predicted": self.predicted[i],
            "outside_table": (mjd < self.mjd[0]) | (mjd > self.mjd[-1]),
        }


def _field(line: str, a: int, b: int) -> float:
    s = line[a:b].strip()
    return float(s) if s else np.nan


def parse_finals2000a(text: str, leap: timescales.LeapSecondTable) -> EOPTable:
    """Parse IERS ``finals2000A`` (fixed columns, 1-based ranges in comments)."""
    rows = []
    for line in text.splitlines():
        if len(line) < 79 or not line[7:15].strip():
            continue
        mjd = _field(line, 7, 15)  # 8-15
        a_xp, a_yp = _field(line, 18, 27), _field(line, 37, 46)  # 19-27, 38-46
        a_ut1 = _field(line, 58, 68)  # 59-68
        a_dx, a_dy = _field(line, 97, 106), _field(line, 116, 125)  # 98-106, 117-125
        b_xp, b_yp = _field(line, 134, 144), _field(line, 144, 154)  # 135-154
        b_ut1 = _field(line, 154, 165)  # 155-165
        b_dx, b_dy = _field(line, 165, 175), _field(line, 175, 185)  # 166-185
        ut1_flag = line[57:58]  # 58: I (IERS) or P (prediction)
        if np.isnan(a_ut1) and np.isnan(b_ut1):
            break  # past the end of the predictions
        final = not np.isnan(b_ut1)
        rows.append(
            (
                mjd,
                b_xp if final else a_xp,
                b_yp if final else a_yp,
                b_ut1 if final else a_ut1,
                b_dx if final else a_dx,
                b_dy if final else a_dy,
                (not final) and ut1_flag == "P",
            )
        )
    arr = np.array(rows, dtype=float)
    days: np.ndarray = arr[:, 0]
    if np.any(np.diff(days) != 1.0):
        raise ValueError("finals2000A rows are not consecutive days")
    dx = np.nan_to_num(arr[:, 4]) * 1e-3 * ARCSEC  # mas -> rad; 0 where missing
    dy = np.nan_to_num(arr[:, 5]) * 1e-3 * ARCSEC
    tai_minus_utc = leap.delta_at(days)
    return EOPTable(
        mjd=days,
        xp=arr[:, 1] * ARCSEC,
        yp=arr[:, 2] * ARCSEC,
        ut1_tai=arr[:, 3] - tai_minus_utc,
        dx=dx,
        dy=dy,
        predicted=arr[:, 6].astype(bool),
        source=f"IERS finals2000A.all ({len(days)} days to MJD {days[-1]:.0f})",
        tai_minus_utc=tai_minus_utc,
    )


def load_eop() -> EOPTable:
    """Read the local ``finals2000A.all``, downloading or refreshing it as needed."""
    path = datafiles.path(datafiles.FINALS)
    table = parse_finals2000a(path.read_text(), timescales.leap_seconds())
    return dataclasses.replace(table, file_updated=path.stat().st_mtime)


_cache = datafiles.DailyCache(load_eop)


def eop() -> EOPTable:
    """The process-wide EOP table, re-read at most once a day."""
    return _cache.get()


#: Warn in responses when the local EOP file is older than this [days]
STALE_AFTER_DAYS = 30.0


def time_system_info(epoch: timescales.Epoch, input_scale: str) -> dict:
    """What the API reports about the time scale and EOP behind a result.

    Args:
        epoch: The instants computed.
        input_scale: The time scale the request's Julian dates were read on.
    """
    table = epoch.eop
    mjd_tai = epoch.tai[0] - timescales.MJD0 + epoch.tai[1]
    flags = table.flags(mjd_tai)
    age_days = (time.time() - table.file_updated) / 86400.0
    warnings = []
    if table.file_updated and age_days > STALE_AFTER_DAYS:
        warnings.append(f"IERS EOP file is {age_days:.0f} days old")
    if flags["outside_table"].any():
        warnings.append("instants outside the IERS EOP table; nearest values used")
    leap = timescales.leap_seconds()
    if leap.expires_mjd is not None and float(mjd_tai.max()) > leap.expires_mjd:
        warnings.append("instants beyond the expiry of the IERS leap-second file")
    return {
        "input_time_scale": input_scale,
        "ut1_minus_utc_s": round(float(table.ut1_minus_utc(epoch[:1])[0]), 7),
        "eop_source": table.source,
        "eop_file_updated": (
            datetime.fromtimestamp(table.file_updated, timezone.utc).isoformat()
            if table.file_updated
            else None
        ),
        "eop_predicted": bool(flags["predicted"].any()),
        "warnings": warnings,
    }
