Fixed the `*-jdstep` ephemeris endpoints exhausting worker memory when a tiny `stepjd` produced a huge date range; oversized ranges are now rejected with a 400 before the date list is built.
