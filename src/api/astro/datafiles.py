"""Local copies of the external data files used by :mod:`api.astro`.

Every number that the astro package needs from outside comes from one of four
files, each fetched from the organisation that publishes it:

=====================  ======================================================
``finals2000A.all``    IERS Rapid Service / Prediction Centre: polar motion,
                       UT1-UTC and CIP offsets (IAU 2000A), daily since 1973,
                       about one year of predictions.  Mirrors: IERS data
                       centre (Frankfurt) and USNO (Washington).
``Leap_Second.dat``    IERS Earth Orientation Centre (Paris): leap seconds
                       since 1972 and the date this file expires.
``tai-utc.dat``        USNO: TAI-UTC since 1961, including the pre-1972
                       rate-based ("rubber second") offsets.
``de440.bsp``          JPL Solar System Dynamics group / NAIF: the DE440
                       planetary and lunar ephemeris (SPK, TDB, ICRF).
=====================  ======================================================

The files live in ``SATCHECKER_ASTRO_DATA_DIR`` (or the legacy
``SKYFIELD_DATA_DIR``), which must be set; see :func:`data_dir`.  A file that is
missing is downloaded on first use; a file older than its refresh interval is
re-downloaded at most once per interval and process, under a lock file, and
the old copy is kept if every mirror fails.  Downloads go to a temporary name
and are moved into place only after :func:`_looks_valid` accepts them, so a
truncated download never replaces a good file.
"""

from __future__ import annotations

import logging
import os
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DAY = 86400.0


@dataclass(frozen=True)
class DataFile:
    """One external data file: its local name, mirrors and refresh interval."""

    name: str
    urls: tuple[str, ...]
    max_age_s: float | None  # None: never refreshed once present
    min_bytes: int


FINALS = DataFile(
    "finals2000A.all",
    (
        "https://datacenter.iers.org/data/latestVersion/finals.all.iau2000.txt",
        "https://maia.usno.navy.mil/ser7/finals2000A.all",
    ),
    max_age_s=1 * DAY,
    min_bytes=1_000_000,
)
LEAP_SECONDS = DataFile(
    "Leap_Second.dat",
    ("https://hpiers.obspm.fr/iers/bul/bulc/Leap_Second.dat",),
    max_age_s=7 * DAY,
    min_bytes=500,
)
TAI_UTC = DataFile(
    "tai-utc.dat",
    ("https://maia.usno.navy.mil/ser7/tai-utc.dat",),
    max_age_s=7 * DAY,
    min_bytes=1_000,
)
DE440 = DataFile(
    "de440.bsp",
    (
        "https://naif.jpl.nasa.gov/pub/naif/generic_kernels/spk/planets/de440.bsp",
        "https://ssd.jpl.nasa.gov/ftp/eph/planets/bsp/de440.bsp",
    ),
    max_age_s=None,
    min_bytes=100_000_000,
)

_last_attempt: dict[str, float] = {}


def data_dir() -> Path:
    """Directory holding the astro data files (created if needed).

    Set by ``SATCHECKER_ASTRO_DATA_DIR`` (or the legacy ``SKYFIELD_DATA_DIR``);
    required.
    """
    configured = os.environ.get("SATCHECKER_ASTRO_DATA_DIR") or os.environ.get(
        "SKYFIELD_DATA_DIR"
    )
    if not configured:
        raise RuntimeError("SATCHECKER_ASTRO_DATA_DIR must be set.")
    d = Path(configured)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _looks_valid(spec: DataFile, path: Path) -> bool:
    """Cheap sanity check of a downloaded file before it replaces the old one."""
    if path.stat().st_size < spec.min_bytes:
        return False
    with path.open("rb") as f:
        head = f.read(8)
    if spec.name.endswith(".bsp"):
        return head.startswith(b"DAF/SPK")
    return not head.lstrip().startswith(b"<")  # an HTML error page


def _download(spec: DataFile, target: Path) -> bool:
    tmp = target.with_name(target.name + f".part{os.getpid()}")
    for url in spec.urls:
        try:
            logger.info("Downloading %s from %s", spec.name, url)
            if not url.startswith("https://"):
                raise ValueError(f"refusing non-HTTPS URL {url}")
            # the URLs are the fixed HTTPS mirrors above
            with (
                urllib.request.urlopen(url, timeout=120) as r,  # noqa: S310
                tmp.open("wb") as f,
            ):
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            if _looks_valid(spec, tmp):
                os.replace(tmp, target)
                return True
            logger.warning("Rejected download of %s from %s", spec.name, url)
        except OSError as e:
            logger.warning("Could not download %s from %s: %s", spec.name, url, e)
        finally:
            tmp.unlink(missing_ok=True)
    return False


def path(spec: DataFile, refresh: bool = True) -> Path:
    """Return the local path of ``spec``, downloading or refreshing it as needed.

    Args:
        spec: The data file.
        refresh: When False, an existing file is used however old it is.

    Raises:
        FileNotFoundError: The file is missing and no mirror could provide it.
    """
    target = data_dir() / spec.name
    exists = target.exists()
    stale = (
        exists
        and spec.max_age_s is not None
        and time.time() - target.stat().st_mtime > spec.max_age_s
    )
    if exists and not (refresh and stale):
        return target
    if exists and time.time() - _last_attempt.get(spec.name, 0.0) < 3600:
        return target  # refreshed (or tried) less than an hour ago
    _last_attempt[spec.name] = time.time()

    lock = target.with_name(target.name + ".lock")
    if lock.exists() and time.time() - lock.stat().st_mtime > 1800:
        lock.unlink(missing_ok=True)  # left behind by a process that died
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as e:  # another process is downloading it
        if exists or _wait_for(target):
            return target
        raise FileNotFoundError(
            f"{target} is being downloaded by another process"
        ) from e
    try:
        ok = _download(spec, target)
    finally:
        os.close(fd)
        lock.unlink(missing_ok=True)
    if not ok and not exists:
        raise FileNotFoundError(f"{spec.name} is missing and no mirror answered")
    if not ok:
        logger.warning("Using stale %s (refresh failed)", target)
    return target


class DailyCache:
    """Hold the result of ``loader()`` and call it again after ``max_age_s``.

    Parsed tables (EOP, leap seconds) are cached per process; re-loading once a
    day picks up the refreshed files without restarting the service.  If the
    reload fails, the old table is kept and the failure logged.
    """

    def __init__(self, loader, max_age_s: float = DAY):
        self._loader = loader
        self._max_age_s = max_age_s
        self._value: Any = None
        self._loaded_at = 0.0

    def get(self):
        now = time.time()
        if self._value is None or now - self._loaded_at > self._max_age_s:
            try:
                self._value = self._loader()
            except Exception:
                if self._value is None:
                    raise
                logger.exception("Reload failed; keeping the previous table")
            self._loaded_at = now
        return self._value

    def clear(self) -> None:
        self._value = None


def _wait_for(target: Path, timeout_s: float = 600.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if target.exists():
            return True
        time.sleep(1.0)
    return False
