"""Time scales for satellite work: UTC, TAI, TT, TDB, UT1 and GPS time.

An :class:`Epoch` holds instants as two-part Julian dates in TT, ``tt1 + tt2``,
with ``tt1`` a whole day (JD at 0h or 12h) and ``tt2`` the remainder.  A single
float64 Julian date resolves only about 40 microseconds; two parts resolve
better than a nanosecond, so nothing is lost before the ms-class quantities
(UT1-UTC, TDB-TT, light time) are applied.

Relations used (IERS Conventions 2010, Chapter 10; USNO Circular 179):

* TAI = UTC + Delta AT, with Delta AT from USNO ``tai-utc.dat``.  From 1972
  Delta AT is a whole number of seconds that steps at leap seconds; from 1961
  to 1972 it is ``offset + (MJD - MJD_ref) * rate``.  A UTC day that holds a
  leap second has 86401 SI seconds: as in SOFA ``iauUtctai``, the fraction of
  such a day is stretched so that 23:59:60 is representable.
* TT = TAI + 32.184 s;  GPS = TAI - 19 s.
* TDB - TT = periodic series of Fairhead & Bretagnon (1990) truncated as in
  USNO Circular 179, eq. 2.6 (error < 10 microseconds, 1600-2200).
* UT1 = TAI + (UT1 - TAI), with UT1 - TAI interpolated from IERS EOP
  (:mod:`api.astro.eop`); UT1 - TAI is used rather than UT1 - UTC because it
  is continuous across leap seconds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import numpy as np

from api.astro import datafiles

DAY_S = 86400.0
MJD0 = 2400000.5
J2000 = 2451545.0
_DATE_2000_JAN_1 = date(2000, 1, 1)
_JD_2000_JAN_1_0H = 2451544.5
TT_MINUS_TAI = 32.184
TAI_MINUS_GPS = 19.0
SCALES = ("utc", "ut1", "tt", "tai", "tdb", "gps")


# --------------------------------------------------------------------------
# TAI - UTC
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class LeapSecondTable:
    """Delta AT = TAI - UTC as a step table (USNO ``tai-utc.dat``)."""

    mjd_start: np.ndarray  # UTC MJD at which each row starts
    offset: np.ndarray  # s
    mjd_ref: np.ndarray  # MJD of the drift reference
    rate: np.ndarray  # s/day (0 from 1972)
    expires_mjd: float | None  # from IERS Leap_Second.dat

    def delta_at(self, mjd_utc: np.ndarray) -> np.ndarray:
        """TAI - UTC [s] at UTC MJD ``mjd_utc`` (first row's value before 1961)."""
        i = np.maximum(np.searchsorted(self.mjd_start, mjd_utc, side="right") - 1, 0)
        return self.offset[i] + (mjd_utc - self.mjd_ref[i]) * self.rate[i]


def parse_tai_utc(text: str) -> tuple[np.ndarray, ...]:
    """Parse USNO ``tai-utc.dat`` rows such as

    ``1968 FEB  1 =JD 2439887.5  TAI-UTC=   4.2131700 S + (MJD - 39126.) X 0.002592 S``
    """
    pat = re.compile(
        r"=JD\s+([\d.]+)\s+TAI-UTC=\s*([\d.]+)\s*S\s*\+\s*\(MJD\s*-\s*([\d.]+)\s*\)"
        r"\s*X\s*([\d.]+)\s*S"
    )
    rows = [tuple(map(float, m.groups())) for m in pat.finditer(text)]
    if not rows:
        raise ValueError("no TAI-UTC rows found")
    jd, off, ref, rate = np.array(rows).T
    return jd - MJD0, off, ref, rate


def parse_leap_second_expiry(text: str) -> float | None:
    """MJD of the ``File expires on`` line of IERS ``Leap_Second.dat``."""
    m = re.search(r"File expires on\s+(\d+)\s+(\w+)\s+(\d{4})", text)
    if m is None:
        return None
    d = datetime.strptime(" ".join(m.groups()), "%d %B %Y")
    return float((d - datetime(1858, 11, 17)).days)


def load_leap_seconds() -> LeapSecondTable:
    """Read USNO ``tai-utc.dat`` and check it against IERS ``Leap_Second.dat``.

    Raises:
        ValueError: The two files disagree on a leap second.
    """
    mjd, off, ref, rate = parse_tai_utc(datafiles.path(datafiles.TAI_UTC).read_text())
    table = LeapSecondTable(mjd, off, ref, rate, None)
    try:
        text = datafiles.path(datafiles.LEAP_SECONDS).read_text()
    except FileNotFoundError:
        return table
    for m, dat in re.findall(r"^\s*(\d+\.\d)\s+\d+\s+\d+\s+\d+\s+(\d+)", text, re.M):
        if abs(table.delta_at(np.array([float(m)]))[0] - float(dat)) > 1e-9:
            raise ValueError(f"USNO and IERS leap seconds disagree at MJD {m}")
    return LeapSecondTable(mjd, off, ref, rate, parse_leap_second_expiry(text))


_leap_cache = datafiles.DailyCache(load_leap_seconds)


def leap_seconds() -> LeapSecondTable:
    """The process-wide Delta AT table, re-read at most once a day."""
    return _leap_cache.get()


def _split(jd1: np.ndarray, jd2: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Re-split a two-part JD into (JD at 0h, fraction of day in [0, 1))."""
    day0 = np.floor(jd1 - 0.5) + 0.5
    frac = (jd1 - day0) + jd2
    carry = np.floor(frac)
    return day0 + carry, frac - carry


_DAY_POINTS = np.array([0.0, 0.5, 1.0])  # start, middle and end of a UTC day


def utc_day_length(day0: np.ndarray) -> np.ndarray:
    """Length [SI s] of the UTC day starting at JD ``day0`` (86401 with a leap second).

    As in SOFA ``iauDtf2d``, a UTC Julian date's fraction on such a day counts
    86401 s, so 23:59:60.5 is representable.
    """
    table = leap_seconds()
    mjd0 = np.asarray(day0, float) - MJD0
    dat0, dat12, dat24 = table.delta_at(mjd0 + _DAY_POINTS[:, None])
    return DAY_S + (dat24 - (2.0 * dat12 - dat0))  # the leap only, not the drift


def utc_to_tai(jd1: np.ndarray, jd2: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """UTC two-part JD to TAI two-part JD (algorithm of SOFA ``iauUtctai``)."""
    table = leap_seconds()
    day0, fd = _split(np.asarray(jd1, float), np.asarray(jd2, float))
    mjd0 = day0 - MJD0
    dat0, dat12, dat24 = table.delta_at(mjd0 + _DAY_POINTS[:, None])
    dlod = 2.0 * (dat12 - dat0)  # pre-1972 drift over the day
    dleap = dat24 - (dat0 + dlod)  # leap second at the end of this day
    fd = fd * (DAY_S + dleap) / DAY_S
    fd = fd * (DAY_S + dlod) / DAY_S
    return day0, fd + dat0 / DAY_S


def tai_to_utc(jd1: np.ndarray, jd2: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """TAI two-part JD to UTC two-part JD (inverse of :func:`utc_to_tai`)."""
    u1, u2 = np.asarray(jd1, float), np.asarray(jd2, float)
    g2 = u2.copy()
    for _ in range(3):
        t1, t2 = utc_to_tai(u1, g2)
        g2 = g2 + ((u1 - t1) + (u2 - t2))
    return u1, g2


def utc_jd_to_datetime(jd1: float, jd2: float = 0.0) -> datetime:
    """Calendar conversion of a two-part UTC Julian date to a UTC datetime.

    No time-scale conversion is involved (an element-set epoch, for example,
    is already a UTC date); the result is rounded to the microsecond.
    """
    day0, frac = _split(np.atleast_1d(float(jd1)), np.atleast_1d(float(jd2)))
    date = _DATE_2000_JAN_1 + timedelta(days=int(day0[0] - _JD_2000_JAN_1_0H))
    midnight = datetime(date.year, date.month, date.day, tzinfo=timezone.utc)
    return midnight + timedelta(microseconds=round(frac[0] * DAY_S * 1e6))


# --------------------------------------------------------------------------
# TDB - TT
# --------------------------------------------------------------------------
def tdb_minus_tt(tt1: np.ndarray, tt2: np.ndarray) -> np.ndarray:
    """TDB - TT [s], geocentric, USNO Circular 179 eq. 2.6 (< 10 us, 1600-2200)."""
    t = ((tt1 - J2000) + tt2) / 36525.0
    return (
        0.001657 * np.sin(628.3076 * t + 6.2401)
        + 0.000022 * np.sin(575.3385 * t + 4.2970)
        + 0.000014 * np.sin(1256.6152 * t + 6.1969)
        + 0.000005 * np.sin(606.9777 * t + 4.0212)
        + 0.000005 * np.sin(52.9691 * t + 0.4444)
        + 0.000002 * np.sin(21.3299 * t + 5.5431)
        + 0.000010 * t * np.sin(628.3076 * t + 4.2490)
    )


# --------------------------------------------------------------------------
# Epoch
# --------------------------------------------------------------------------
#: Time-system labels (CCSDS ``TIME_SYSTEM`` values and common spellings) that
#: name a scale other than UTC.  Data carrying one of these is refused rather
#: than read as UTC, which would shift it by up to a minute.
NON_UTC_TIME_SYSTEMS = frozenset(
    {"TAI", "TT", "TDT", "ET", "TDB", "TCB", "TCG", "GPS", "GPST", "UT1", "GMST"}
)


def check_utc_label(label) -> str:
    """Classify a time-system label for data that SatChecker reads as UTC.

    Args:
        label: A CCSDS ``TIME_SYSTEM`` value, or the time-system word of an
            operator file's header (``"UTC"``, ``"Z"``...), or ``None``.

    Returns:
        ``"utc"`` for UTC (``UTC``, ``Z``), ``"unlabelled"`` when there is no
        label, ``"unknown"`` for any other word.  Callers treat the last two
        as UTC and may warn.

    Raises:
        ValueError: if the label names another time scale
            (:data:`NON_UTC_TIME_SYSTEMS`).
    """
    if label is None:
        return "unlabelled"
    word = str(label).strip().upper()
    if not word:
        return "unlabelled"
    if word in ("UTC", "Z"):
        return "utc"
    if word in NON_UTC_TIME_SYSTEMS:
        raise ValueError(f"time system {word!r} is not UTC")
    return "unknown"


class _LRU:
    """A small least-recently-used cache (dict order), safe enough for threads:
    a lost race only recomputes a value."""

    def __init__(self, size: int):
        self.size = size
        self.data: dict = {}

    def get(self, key):
        value = self.data.pop(key, None)
        if value is not None:
            self.data[key] = value
        return value

    def put(self, key, value):
        self.data[key] = value
        while len(self.data) > self.size:
            self.data.pop(next(iter(self.data)), None)
        return value


_SMALL = 16  # requests up to this many instants are cached
_small_epochs = _LRU(1024)


class Epoch:
    """A 1-D array of instants, held as two-part Julian dates in TT.

    Build one with :meth:`from_jd` or :meth:`from_datetime`.  UT1 needs Earth
    orientation data; it is computed on first use from :func:`api.astro.eop.eop`
    unless an :class:`~api.astro.eop.EOPTable` is passed in.
    """

    __slots__ = ("tt1", "tt2", "_eop", "_cache")

    def __init__(self, tt1, tt2, eop=None):
        self.tt1 = np.array(tt1, float, ndmin=1)  # always a private copy
        self.tt2 = np.broadcast_to(np.asarray(tt2, float), self.tt1.shape).copy()
        self._eop = eop
        self._cache: dict = {}

    # ----- constructors -------------------------------------------------
    @classmethod
    def from_jd(cls, jd, scale: str = "utc", jd2=0.0, eop=None) -> Epoch:
        """Instants from Julian dates in ``scale`` (one of :data:`SCALES`).

        ``jd`` may be a scalar or an array; pass the fraction of the day in
        ``jd2`` to keep full precision.
        """
        scale = scale.lower()
        a = np.atleast_1d(np.asarray(jd, float))
        if a.size <= _SMALL and np.ndim(jd2) == 0:
            # Short requests repeat (one instant per satellite, polling): keep
            # their conversion in a small cache keyed by the exact inputs and
            # by the leap-second and EOP tables in use.
            if eop is None and scale == "ut1":
                from api.astro.eop import eop as _eop

                eop = _eop()
            leaps = leap_seconds()
            key = (a.tobytes(), float(jd2), scale, id(leaps), id(eop))
            hit = _small_epochs.get(key)
            # the tables are held in the value, so their ids cannot be reused
            if hit is None or hit[2] is not leaps or hit[3] is not eop:
                built = cls._from_jd(a, scale, float(jd2), eop)
                tt1, tt2 = built.tt1.copy(), built.tt2.copy()
                tt1.setflags(write=False)
                tt2.setflags(write=False)
                hit = _small_epochs.put(key, (tt1, tt2, leaps, eop))
            return cls(hit[0], hit[1], eop)
        return cls._from_jd(a, scale, jd2, eop)

    @classmethod
    def _from_jd(cls, a: np.ndarray, scale: str, jd2, eop) -> Epoch:
        whole = np.floor(a - 0.5) + 0.5
        j1, j2 = whole, (a - whole) + np.asarray(jd2, float)
        if scale == "tt":
            return cls(j1, j2, eop)
        if scale == "tai":
            return cls(j1, j2 + TT_MINUS_TAI / DAY_S, eop)
        if scale == "gps":
            return cls(j1, j2 + (TAI_MINUS_GPS + TT_MINUS_TAI) / DAY_S, eop)
        if scale == "utc":
            t1, t2 = utc_to_tai(j1, j2)
            return cls(t1, t2 + TT_MINUS_TAI / DAY_S, eop)
        if scale == "tdb":  # TT = TDB - (TDB - TT)(TT); one iteration suffices
            return cls(j1, j2 - tdb_minus_tt(j1, j2) / DAY_S, eop)
        if scale == "ut1":
            from api.astro.eop import eop as _eop

            table = eop or _eop()
            tai2 = j2.copy()
            for _ in range(2):  # UT1 - TAI changes by < 4 ms/day
                tai2 = j2 - table.ut1_minus_tai(j1 - MJD0 + tai2) / DAY_S
            return cls(j1, tai2 + TT_MINUS_TAI / DAY_S, eop)
        raise ValueError(f"unknown time scale {scale!r}; expected one of {SCALES}")

    @classmethod
    def from_datetime(cls, times, eop=None) -> Epoch:
        """Instants from UTC ``datetime`` objects (naive ones are taken as UTC)."""
        times = [times] if isinstance(times, datetime) else list(times)
        day0, frac = np.empty(len(times)), np.empty(len(times))
        for k, t in enumerate(times):
            if t.tzinfo is not None:
                t = t.astimezone(timezone.utc).replace(tzinfo=None)
            day0[k] = _JD_2000_JAN_1_0H + (t.date() - _DATE_2000_JAN_1).days
            frac[k] = t.hour * 3600 + t.minute * 60 + t.second + t.microsecond * 1e-6
        frac /= utc_day_length(day0)  # SOFA quasi-JD fraction (see utc_day_length)
        t1, t2 = utc_to_tai(day0, frac)
        return cls(t1, t2 + TT_MINUS_TAI / DAY_S, eop)

    # ----- basic access -------------------------------------------------
    def __len__(self) -> int:
        return len(self.tt1)

    def __getitem__(self, idx) -> Epoch:
        return Epoch(self.tt1[idx], self.tt2[idx], self._eop)

    def shifted(self, seconds) -> Epoch:
        """The same instants moved by ``seconds`` (scalar or array) of TT."""
        return Epoch(self.tt1, self.tt2 + np.asarray(seconds, float) / DAY_S, self._eop)

    @property
    def tt(self) -> np.ndarray:
        """TT as a single float JD (about 40 microsecond resolution)."""
        return self.tt1 + self.tt2

    @property
    def tt_centuries(self) -> np.ndarray:
        """Julian centuries of TT since J2000.0."""
        return ((self.tt1 - J2000) + self.tt2) / 36525.0

    @property
    def tai(self) -> tuple[np.ndarray, np.ndarray]:
        return self.tt1, self.tt2 - TT_MINUS_TAI / DAY_S

    @property
    def tdb(self) -> tuple[np.ndarray, np.ndarray]:
        """TDB as a two-part JD (the time argument of JPL ephemerides)."""
        return self.tt1, self.tt2 + tdb_minus_tt(self.tt1, self.tt2) / DAY_S

    @property
    def utc(self) -> tuple[np.ndarray, np.ndarray]:
        """UTC as a two-part JD (leap-second days stretched as in SOFA)."""
        if "utc" not in self._cache:
            self._cache["utc"] = tai_to_utc(*self.tai)
        return self._cache["utc"]

    @property
    def eop(self):
        if self._eop is None:
            from api.astro.eop import eop as _eop

            self._eop = _eop()
        return self._eop

    @property
    def ut1(self) -> tuple[np.ndarray, np.ndarray]:
        """UT1 as a two-part JD, from IERS EOP."""
        if "ut1" not in self._cache:
            t1, t2 = self.tai
            self._cache["ut1"] = (t1, t2 + self._eop_values()["ut1_tai"] / DAY_S)
        return self._cache["ut1"]

    @property
    def mjd_tai(self) -> np.ndarray:
        """TAI as a single float MJD (the argument of the EOP interpolation)."""
        t1, t2 = self.tai
        return (t1 - MJD0) + t2

    def _eop_values(self) -> dict:
        """IERS EOP interpolated at these instants (computed once)."""
        if "eop" not in self._cache:
            self._cache["eop"] = self.eop.at(self.mjd_tai)
        return self._cache["eop"]

    def polar_motion(self) -> tuple[np.ndarray, np.ndarray]:
        """IERS (x_p, y_p) [rad] at these instants."""
        v = self._eop_values()
        return v["xp"], v["yp"]

    def pole_offsets(self) -> tuple[np.ndarray, np.ndarray]:
        """IERS (dX, dY) [rad] at these instants."""
        v = self._eop_values()
        return v["dx"], v["dy"]

    def jd(self, scale: str) -> np.ndarray:
        """Single-float Julian date in ``scale`` (for output only)."""
        scale = scale.lower()
        if scale == "tt":
            a, b = self.tt1, self.tt2
        elif scale == "gps":
            a, b = self.tt1, self.tt2 - (TT_MINUS_TAI + TAI_MINUS_GPS) / DAY_S
        elif scale in ("tai", "utc", "ut1", "tdb"):
            a, b = getattr(self, scale)
        else:
            raise ValueError(f"unknown time scale {scale!r}; expected one of {SCALES}")
        return a + b

    def to_datetime(self) -> list[datetime]:
        """UTC datetimes (a leap second 23:59:60 is shown as 23:59:59.999999)."""
        day0, frac = _split(*self.utc)
        seconds = frac * utc_day_length(day0)
        out = []
        for d, sec in zip(day0, seconds, strict=True):
            date = _DATE_2000_JAN_1 + timedelta(days=int(d - _JD_2000_JAN_1_0H))
            us = min(round(sec * 1e6), int(DAY_S * 1e6) - 1)
            midnight = datetime(date.year, date.month, date.day, tzinfo=timezone.utc)
            out.append(midnight + timedelta(microseconds=us))
        return out
