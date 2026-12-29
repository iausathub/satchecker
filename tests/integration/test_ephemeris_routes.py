# ruff: noqa: E501, S101, F841
from datetime import datetime, timezone

import pytest
from astropy.time import TimeDelta
from tests.factories.satellite_factory import SatelliteFactory
from tests.factories.tle_factory import TLEFactory

from api.adapters.repositories.tle_repository import SqlAlchemyTLERepository
from api.common import error_messages


def test_get_ephemeris_by_name(client, session, services_available):
    satellite = SatelliteFactory(sat_name="ISS")
    tle = TLEFactory(satellite=satellite, epoch=datetime(2020, 5, 30))
    tle_repo = SqlAlchemyTLERepository(session)
    tle_repo.add(tle)
    session.commit()

    response = client.get(
        "/ephemeris/name/?name=ISS&latitude=0&longitude=0&elevation=0&julian_date=2459000.5"
    )
    assert response.status_code == 200


def test_get_ephemeris_by_name_jd_step(client, session, services_available):
    satellite = SatelliteFactory(sat_name="ISS")
    tle = TLEFactory(satellite=satellite, epoch=datetime(2020, 5, 30))
    tle_repo = SqlAlchemyTLERepository(session)
    tle_repo.add(tle)
    session.commit()  # Commit to ensure data is saved

    response = client.get(
        "/ephemeris/name-jdstep/?name=ISS&latitude=0&longitude=0&elevation=0"
        "&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    assert response.status_code == 200


def test_get_ephemeris_by_catalog_number(client, session, services_available):
    satellite = SatelliteFactory(sat_number="25544")
    tle = TLEFactory(satellite=satellite, epoch=datetime(2020, 5, 30))
    tle_repo = SqlAlchemyTLERepository(session)
    tle_repo.add(tle)
    session.commit()

    response = client.get(
        "/ephemeris/catalog-number/?catalog=25544&latitude=0&longitude=0&elevation=0&julian_date=2459000.5"
    )
    assert response.status_code == 200


def test_get_ephemeris_by_catalog_number_jdstep(client, session, services_available):
    satellite = SatelliteFactory(sat_number="25544")
    tle = TLEFactory(satellite=satellite, epoch=datetime(2020, 5, 30))
    tle_repo = SqlAlchemyTLERepository(session)
    tle_repo.add(tle)
    session.commit()

    response = client.get(
        "/ephemeris/catalog-number-jdstep/?catalog=25544&latitude=0&longitude=0&elevation=0&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    assert response.status_code == 200


def test_get_ephemeris_no_tle(client, services_available):
    response = client.get(
        "/ephemeris/name/?name=ISS&latitude=0&longitude=0&elevation=0&julian_date=2459000.5"
    )
    assert response.status_code == 422
    assert "No TLE found" in response.text

    response = client.get(
        "/ephemeris/name-jdstep/?name=ISS&latitude=0&longitude=0&elevation=0&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    assert response.status_code == 422
    assert "No TLE found" in response.text

    response = client.get(
        "/ephemeris/catalog-number-jdstep/?catalog=25544&latitude=0&longitude=0&elevation=0&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    assert response.status_code == 422
    assert "No TLE found" in response.text

    response = client.get(
        "/ephemeris/catalog-number-jdstep/?catalog=25544&latitude=0&longitude=0&elevation=0&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    assert response.status_code == 422
    assert "No TLE found" in response.text


def test_get_ephemeris_data_from_tle(client, services_available):
    tle = "ISS (ZARYA) \\n \
            1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997\\n\
            2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"
    response = client.get(f"/ephemeris/tle/?elevation=150&latitude=32&longitude=-110\
            &julian_date=2459000.5&tle={tle}")
    assert response.status_code == 200


def test_get_ephemeris_data_from_tle_jdstep(client, services_available):
    tle = "ISS (ZARYA) \\n \
            1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997\\n\
            2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"
    response = client.get(
        f"/ephemeris/tle-jdstep/?elevation=150&latitude=32&longitude=-110\
            &startjd=2460193.1&startjd=2459000.5&stopjd=2459001.5&stepjd=.5&tle={tle}"
    )
    assert response.status_code == 200


def test_get_ephemeris_missing_parameter(client):
    # Missing 'latitude' parameter
    response = client.get(
        "/ephemeris/name/?name=ISS&longitude=0&elevation=0&julian_date=2459000.5"
    )
    # Check that the correct error code was returned
    assert response.status_code == 400
    assert "Missing parameter" in response.text

    response = client.get(
        "/ephemeris/name-jdstep/?name=ISS&longitude=0&elevation=0&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    # Check that the correct error code was returned
    assert response.status_code == 400
    assert "Missing parameter" in response.text

    response = client.get(
        "/ephemeris/catalog-number/?catalog=25544&longitude=0&elevation=0&julian_date=2459000.5"
    )
    # Check that the correct error code was returned
    assert response.status_code == 400
    assert "Missing parameter" in response.text

    response = client.get(
        "/ephemeris/catalog-number-jdstep/?catalog=25544&longitude=0&elevation=0&startjd=2459000.5&stopjd=2459001.5&stepjd=0.5"
    )
    # Check that the correct error code was returned
    assert response.status_code == 400
    assert "Missing parameter" in response.text

    tle = "ISS (ZARYA) \\n \
            1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997\\n\
            2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"
    response = client.get(
        f"/ephemeris/tle/?elevation=150&longitude=-110&julian_date=2459000.5&tle={tle}"
    )
    # Check that the correct error code was returned
    assert response.status_code == 400
    assert "Missing parameter" in response.text

    response = client.get(f"/ephemeris/tle-jdstep/?elevation=150&longitude=-110\
            &startjd=2460193.1&startjd=2459000.5&stopjd=2459001.5&stepjd=.5&tle={tle}")
    # Check that the correct error code was returned
    assert response.status_code == 400
    assert "Missing parameter" in response.text


def test_get_ephemeris_by_tle_incorrect_format(client):
    tle = "tle"
    response = client.get(
        f"/ephemeris/tle-jdstep/?elevation=150&latitude=32&longitude=-110\
            &startjd=2460193.1&startjd=2459000.5&stopjd=2459001.5&stepjd=.5&tle={tle}"
    )
    assert response.status_code == 500
    assert "Invalid TLE format" in response.text


def test_get_ephemeris_tle_date_out_of_range(
    client, session, test_time, services_available
):
    # Use a fixed Julian date as the base time to avoid any timezone issues
    base_jd = test_time
    base_datetime = base_jd.to_datetime(timezone=timezone.utc)

    satellite = SatelliteFactory(sat_name="TEST_ISS_DATE_RANGE")
    tle = TLEFactory(satellite=satellite, epoch=base_datetime)
    tle_repo = SqlAlchemyTLERepository(session)
    tle_repo.add(tle)
    session.commit()

    # Test past date more than 30 days before TLE epoch
    past_jd = base_jd - TimeDelta(31, format="jd")
    response = client.get(
        f"/ephemeris/name/?name=TEST_ISS_DATE_RANGE&latitude=0&longitude=0&elevation=0&julian_date={past_jd.jd}"
    )
    assert response.status_code == 422
    assert error_messages.TLE_DATE_OUT_OF_RANGE in response.text

    # Test future date more than 30 days after TLE epoch
    future_jd = base_jd + TimeDelta(31, format="jd")
    response = client.get(
        f"/ephemeris/name/?name=TEST_ISS_DATE_RANGE&latitude=0&longitude=0&elevation=0&julian_date={future_jd.jd}"
    )
    assert response.status_code == 422
    assert error_messages.TLE_DATE_OUT_OF_RANGE in response.text


def test_get_ephemeris_tle_date_in_range(client, session, test_time):
    # Use a fixed Julian date as the base time to avoid any timezone issues
    base_jd = test_time
    base_datetime = base_jd.to_datetime(timezone=timezone.utc)

    satellite = SatelliteFactory(sat_name="TEST_ISS_DATE_RANGE")
    tle = TLEFactory(satellite=satellite, epoch=base_datetime)
    tle_repo = SqlAlchemyTLERepository(session)
    tle_repo.add(tle)
    session.commit()

    # Test valid date within 30 days after TLE epoch
    valid_future_jd = base_jd + TimeDelta(29, format="jd")
    response = client.get(
        f"/ephemeris/name/?name=TEST_ISS_DATE_RANGE&latitude=0&longitude=0&elevation=0&julian_date={valid_future_jd.jd}"
    )
    assert response.status_code == 200

    # Test valid date within 30 days before TLE epoch
    valid_past_jd = base_jd - TimeDelta(29, format="jd")
    response = client.get(
        f"/ephemeris/name/?name=TEST_ISS_DATE_RANGE&latitude=0&longitude=0&elevation=0&julian_date={valid_past_jd.jd}"
    )
    assert response.status_code == 200


def test_get_ephemeris_time_scale_parameter(client, session, services_available):
    """time_scale selects how julian_date is read and is reported back."""
    satellite = SatelliteFactory(sat_name="ISS")
    tle = TLEFactory(
        satellite=satellite,
        tle_line1="1 25544U 98067A   20333.54791667  .00016717  00000-0  10270-3 0  9000",
        tle_line2="2 25544  51.6442  21.4611 0001363  85.7861  74.4771 15.49180547  1000",
        epoch=datetime(2020, 11, 28, 13, 9),
    )
    SqlAlchemyTLERepository(session).add(tle)
    session.commit()

    base = (
        "/ephemeris/name-jdstep/?name=ISS&latitude=0&longitude=0&elevation=0"
        "&startjd=2459182.0&stopjd=2459182.1&stepjd=0.01&min_altitude=-90"
    )
    ut1 = client.get(base)
    utc = client.get(f"{base}&time_scale=utc")
    assert ut1.status_code == 200 and utc.status_code == 200
    assert ut1.json["time_system"]["input_time_scale"] == "ut1"
    assert utc.json["time_system"]["input_time_scale"] == "utc"
    dut1 = utc.json["time_system"]["ut1_minus_utc_s"]
    assert -0.9 < dut1 < 0.9
    # same Julian dates, read on scales that differ by UT1-UTC: the satellite
    # positions differ by |UT1-UTC| times the orbital speed (~7.7 km/s)
    i = ut1.json["fields"].index("satellite_gcrs_km")
    a = ut1.json["data"][0][i]
    b = utc.json["data"][0][i]
    moved = sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5
    assert moved == pytest.approx(abs(dut1) * 7.7, rel=0.1)


def test_get_ephemeris_invalid_time_scale(client, session, services_available):
    response = client.get(
        "/ephemeris/name/?name=ISS&latitude=0&longitude=0&elevation=0"
        "&julian_date=2459000.5&time_scale=gmt"
    )
    assert response.status_code == 400


def test_get_ephemeris_without_astropy_iers_table(
    client, session, services_available, monkeypatch
):
    """Requests must not fail when astropy cannot update its own IERS table."""

    def no_table(*args, **kwargs):
        raise AssertionError("astropy's IERS table was used")

    monkeypatch.setattr("astropy.utils.iers.earth_orientation_table.get", no_table)
    satellite = SatelliteFactory(sat_name="ISS")
    tle = TLEFactory(satellite=satellite, epoch=datetime(2020, 5, 30))
    SqlAlchemyTLERepository(session).add(tle)
    session.commit()

    response = client.get(
        "/ephemeris/name/?name=ISS&latitude=0&longitude=0&elevation=0&julian_date=2459000.5"
    )
    assert response.status_code == 200
