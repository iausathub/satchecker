#image for updating TLEs
FROM --platform=linux/amd64 python:3.11-slim

WORKDIR /usr/src/app

COPY src/data/ ./

COPY src/data/docker_context_stubs/api/__init__.py ./api/__init__.py
COPY src/api/domain/models/satellite.py ./api/domain/models/satellite.py
COPY src/api/domain/models/interpolable_ephemeris.py ./api/domain/models/interpolable_ephemeris.py
COPY src/api/astro/ ./api/astro/

ENV PYTHONPATH=/usr/src/app

# install dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Store the IERS Earth-orientation and leap-second files in the image, so that
# a job started in a new container does not depend on downloading them.  They
# are refreshed at run time when out of date; see api/astro/datafiles.py.
# DE440 is left out: the data jobs do not use the Sun, Moon or planets.
ENV SATCHECKER_ASTRO_DATA_DIR=/app/astro-data
RUN python -c "from api.astro import datafiles as d; [d.path(f) for f in (d.FINALS, d.LEAP_SECONDS, d.TAI_UTC)]"
#
