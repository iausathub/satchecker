FROM --platform=linux/amd64 python:3.11-slim as python

# -m creates a writable home so Astropy can use ~/.astropy if needed
RUN useradd -m api

WORKDIR /usr/src/app

COPY requirements.txt .
RUN apt-get update && apt-get install -y gcc python3-dev openssl libssl-dev curl
RUN apt-get install -y gosu
RUN pip install --no-cache-dir -r requirements.txt

# Pre-download the JPL DE440 ephemeris, the IERS Earth-orientation and
# leap-second files and the Astropy observatory sites so that runtime does not
# depend on outbound fetches.  The IERS files are refreshed at runtime (daily,
# best effort) into the same writable directory; see api/astro/datafiles.py.
RUN mkdir -p /app/astro-data /app/astropy-data \
    && curl -sfL -o /app/astro-data/de440.bsp \
    https://naif.jpl.nasa.gov/pub/naif/generic_kernels/spk/planets/de440.bsp \
    && curl -sfL -o /app/astro-data/finals2000A.all \
    https://datacenter.iers.org/data/latestVersion/finals.all.iau2000.txt \
    && curl -sfL -o /app/astro-data/Leap_Second.dat \
    https://hpiers.obspm.fr/iers/bul/bulc/Leap_Second.dat \
    && curl -sfL -o /app/astro-data/tai-utc.dat \
    https://maia.usno.navy.mil/ser7/tai-utc.dat \
    && curl -sfL -o /app/astropy-data/sites.json \
    https://www.astropy.org/astropy-data/coordinates/sites.json \
    && apt-get remove -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY . ./api

ENV FLASK_APP satchecker.py
ENV SATCHECKER_ASTRO_DATA_DIR=/app/astro-data
ENV ASTROPY_SITES_JSON=/app/astropy-data/sites.json
ENV ASTROPY_CACHE_DIR=/tmp/astropy_cache
ENV SERVICE_NAME=api

RUN chown -R api:api ./ /app/astro-data /app/astropy-data
USER api
EXPOSE 5000

RUN chmod +x /usr/src/app/api/start.sh

CMD ./api/start.sh
