# ruff: noqa: S101
from datetime import datetime, timezone

import pytest
from astropy.time import Time
from flask import request

from api.common.exceptions import ValidationError
from api.services.validation_service import (
    extract_parameters,
    jd_arange,
    parse_tle,
    validate_parameters,
)


def test_extract_parameters_success(app):
    with app.test_request_context("/?latitude=1&longitude=2&elevation=3"):
        parameter_list = ["latitude", "longitude", "elevation"]
        parameters = extract_parameters(request, parameter_list)

        assert parameters["latitude"] == "1"
        assert parameters["longitude"] == "2"
        assert parameters["elevation"] == "3"


def test_extract_parameters_not_a_list(app):
    with pytest.raises(ValidationError):
        with app.test_request_context("/"):
            request.args = ""
            parameter_list = "latitude"

            parameters = extract_parameters(request, parameter_list)  # noqa: F841


def test_extract_parameters_no_parameters(app):
    with app.test_request_context("/?latitude="):
        parameter_list = "latitude"
    with pytest.raises(ValidationError):
        parameters = extract_parameters(request, parameter_list)  # noqa: F841


def test_validate_parameters_single_jd(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&min_altitude=30&data_source=spacetrack&julian_date=2459000"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "min_altitude",
            "max_altitude",
            "data_source",
            "julian_date",
        ]
        required_parameters = ["latitude", "longitude", "elevation", "julian_date"]

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["location"].lat.value == pytest.approx(1, rel=1e-9)
        assert parameters["location"].lon.value == pytest.approx(2, rel=1e-9)
        assert parameters["location"].height.value == pytest.approx(3, rel=1e-9)
        assert parameters["min_altitude"] == 30
        assert parameters["data_source"] == "spacetrack"
        assert parameters["julian_dates"][0].jd == 2459000


def test_validate_parameters_multiple_jd(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&min_altitude=30&data_source=spacetrack&startjd=2459000&stopjd=2459001&stepjd=0.5"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "min_altitude",
            "data_source",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["location"].lat.value == pytest.approx(1, rel=1e-9)
        assert parameters["location"].lon.value == pytest.approx(2, rel=1e-9)
        assert parameters["location"].height.value == pytest.approx(3, rel=1e-9)
        assert parameters["min_altitude"] == 30
        assert parameters["data_source"] == "spacetrack"
        assert len(parameters["julian_dates"]) == 3
        assert parameters["julian_dates"][1].jd == 2459000.5


def test_validate_parameters_multiple_jd_default_step(app):
    # stepjd omitted: extract_parameters sets it to None, so the default
    # step (2 minutes) must be used instead of failing on float(None)
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&startjd=2459000&stopjd=2459000.01"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["julian_dates"][0].jd == 2459000
        assert parameters["julian_dates"][1].jd == pytest.approx(
            2459000.00138889, abs=1e-8
        )


@pytest.mark.parametrize("stepjd", ["abc", "0", "-0.1"])
def test_validate_parameters_invalid_stepjd(app, stepjd):
    with app.test_request_context(
        f"/?latitude=1&longitude=2&elevation=3&startjd=2459000&stopjd=2459001&stepjd={stepjd}"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        with pytest.raises(ValidationError, match="'stepjd'") as exc_info:
            validate_parameters(request, parameter_list, required_parameters)

        assert exc_info.value.status_code == 400


def test_validate_parameters_invalid_location(app):
    with app.test_request_context(
        "/?latitude=-500&longitude=2&elevation=3&min_altitude=30&data_source=spacetrack&julian_date=2459000"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
        ]
        required_parameters = ["latitude", "longitude", "elevation"]

        with pytest.raises(ValidationError, match="Invalid location"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_missing_parameter(app):
    with app.test_request_context("/?latitude=1&longitude=2"):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
        ]
        required_parameters = ["latitude", "longitude", "elevation"]

        with pytest.raises(ValidationError, match="Missing parameter: elevation"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_invalid_format(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&min_altitude=test"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "min_altitude",
        ]
        required_parameters = []

        with pytest.raises(ValidationError) as exc_info:
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )

        assert "could not convert string to float" in str(
            exc_info.value.original_exception
        )


def test_validate_parameters_invalid_jd(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&julian_date=2024-07-01"
    ):
        parameter_list = ["latitude", "longitude", "elevation", "julian_date"]
        required_parameters = ["latitude", "longitude", "elevation", "julian_date"]

        with pytest.raises(ValidationError, match="Invalid Julian Date"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_invalid_id_type(app):
    with app.test_request_context(
        "/?id=1&id_type=invalid&start_date_jd=2459000&end_date_jd=2459001"
    ):
        parameter_list = ["id", "id_type", "start_date_jd", "end_date_jd"]
        required_parameters = ["id", "id_type"]

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_invalid_group_by(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&group_by=invalid"
    ):
        parameter_list = ["latitude", "longitude", "elevation", "group_by"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_fov_obs_time(app):
    with app.test_request_context(
        "?start_time_jd=2459000&mid_obs_time_jd=2459001&duration=30"
    ):
        parameter_list = ["start_time_jd", "mid_obs_time_jd", "duration"]
        required_parameters = ["duration"]

        with pytest.raises(
            ValidationError,
            match="Cannot specify both mid_obs_time_jd and start_time_jd",
        ):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )

    with app.test_request_context("?duration=30"):
        parameter_list = ["start_time_jd", "mid_obs_time_jd", "duration"]
        required_parameters = ["duration"]

        with pytest.raises(
            ValidationError,
            match="Must specify either mid_obs_time_jd or start_time_jd",
        ):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )

    with app.test_request_context("?start_time_jd=test&duration=30"):
        parameter_list = ["start_time_jd", "mid_obs_time_jd", "duration"]
        required_parameters = ["duration"]

        with pytest.raises(ValidationError, match="Invalid Julian Date"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_too_many_times(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&startjd=2459000&stopjd=2459001&stepjd=0.000001"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        with pytest.raises(ValidationError, match="Too many results to return"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_invalid_data_source(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&data_source=invalid"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "data_source",
        ]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid data source"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_invalid_object_type(app):
    with app.test_request_context("/?object_type=invalid"):
        parameter_list = ["object_type"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_constellation(app):
    with app.test_request_context("/?constellation=invalid"):
        parameter_list = ["constellation"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )

    with app.test_request_context("/?constellation=starlink"):
        parameter_list = ["constellation"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["constellation"] == "starlink"


def test_validate_parameters_tle(app):
    # valid TLE
    with app.test_request_context(
        "/?elevation=150&longitude=-110&julian_date=2459000.5&tle=ISS (ZARYA) \\n \
            1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997\\n\
            2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"
    ):
        parameter_list = [
            "elevation",
            "longitude",
            "julian_date",
            "tle",
        ]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["tle"] is not None


def test_validate_parameters_name(app):
    with app.test_request_context("/?name=test"):
        parameter_list = ["name"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["name"] == "TEST"


def test_start_end_date_jd(app):
    with app.test_request_context("/?start_date_jd=2459000&end_date_jd=2459001"):
        parameter_list = ["start_date_jd", "end_date_jd"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["start_date_jd"] == datetime(
            2020, 5, 30, 12, 0, tzinfo=timezone.utc
        )
        assert parameters["end_date_jd"] == datetime(
            2020, 5, 31, 12, 0, tzinfo=timezone.utc
        )


def test_start_end_date_jd_invalid(app):
    with app.test_request_context("/?start_date_jd=invalid&end_date_jd=2459001"):
        parameter_list = ["start_date_jd", "end_date_jd"]
        required_parameters = []

        with pytest.raises(ValidationError):
            parameters = validate_parameters(
                request, parameter_list, required_parameters
            )

    with app.test_request_context("/?start_date_jd=2459000&end_date_jd=invalid"):
        parameter_list = ["start_date_jd", "end_date_jd"]
        required_parameters = []

        with pytest.raises(ValidationError):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_jd_arange():
    a = 2459000.0
    b = 2459001.0
    dr = 0.5
    expected = [2459000.0, 2459000.5, 2459001.0]
    result = jd_arange(a, b, dr)
    assert result.jd.tolist() == expected

    a = 2459000.0
    b = 2459000.1
    dr = 0.05
    expected = [2459000.0, 2459000.05, 2459000.1]
    result = jd_arange(a, b, dr)
    assert result.jd.tolist() == expected

    a = 2459000.0
    b = 2459001.0
    dr = 2.0
    expected = [2459000.0]
    result = jd_arange(a, b, dr)
    assert result.jd.tolist() == expected


def test_jd_arange_invalid_jd():
    a = "invalid"
    b = 2459001.0
    dr = 0.5
    with pytest.raises(ValidationError):
        jd_arange(a, b, dr)


def test_jd_arange_rounding():
    a = 2459000.0
    b = 2459000.1
    dr = 0.033333333333
    expected = [2459000.0, 2459000.03333333333, 2459000.06666666667, 2459000.1]
    result = jd_arange(a, b, dr, decimals=11)
    assert result.jd.tolist() == expected


def test_jd_arange_no_results():
    a = 2459000.0
    b = 2459000.0
    dr = 0.5
    expected = [2459000.0]
    result = jd_arange(a, b, dr)
    assert result.jd.tolist() == expected


def test_parse_tle():
    tle = "ISS (ZARYA) \\n \
            1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997\\n\
            2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"
    result = parse_tle(tle)
    assert result.satellite.sat_name == "ISS (ZARYA)"
    assert result.satellite.sat_number == 25544
    assert (
        result.tle_line1
        == "1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997"
    )  # noqa: E501
    assert (
        result.tle_line2
        == "2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"
    )  # noqa: E501
    assert result.data_source == "user"


def test_parse_tle_trailing_newline():
    line1 = "1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997"
    line2 = "2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"

    # Two-line TLE with a trailing newline
    result = parse_tle(f"{line1}\n{line2}\n")
    assert result.tle_line1 == line1
    assert result.tle_line2 == line2

    # Three-line TLE with a trailing newline
    result = parse_tle(f"ISS (ZARYA)\n{line1}\n{line2}\n")
    assert result.satellite.sat_name == "ISS (ZARYA)"
    assert result.tle_line1 == line1
    assert result.tle_line2 == line2


def test_parse_tle_invalid_format():
    tle = "ISS (ZARYA) \\n \
            1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997\\n\
            2 25544  51.6416 290.4299 0005730  30.7454 132.9751"
    with pytest.raises(ValidationError, match="Invalid TLE format"):
        parse_tle(tle)

    tle = None
    with pytest.raises(ValidationError, match="Invalid TLE format"):
        parse_tle(tle)


def test_parse_tle_missing_data():
    tle = "ISS (ZARYA) 1 25544U 98067A   23248.54842295  .00012769  00000+0  22936-3 0  9997 2 25544  51.6416 290.4299 0005730  30.7454 132.9751 15.50238117414255"  # noqa: E501
    with pytest.raises(ValidationError, match="Invalid TLE format"):
        parse_tle(tle)


def test_validate_parameters_site(app):
    with app.test_request_context("/?site=greenwich"):
        parameter_list = ["site"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["location"].lat.deg == pytest.approx(51.477811, rel=1e-9)
        assert parameters["location"].lon.deg == pytest.approx(-0.001475, rel=1e-9)
        assert parameters["location"].height.value == pytest.approx(46, rel=1e-9)


def test_validate_parameters_site_invalid(app):
    with app.test_request_context("/?site=invalid"):
        parameter_list = ["site"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid site") as exc_info:
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )
        assert exc_info.value.status_code == 400


def test_validate_parameters_site_and_location(app):
    with app.test_request_context(
        "/?site=greenwich&latitude=1&longitude=2&elevation=3"
    ):
        parameter_list = ["site", "latitude", "longitude", "elevation"]
        required_parameters = []

        with pytest.raises(
            ValidationError, match="Cannot specify both site and location parameters"
        ):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_ra_dec(app):
    with app.test_request_context("/?ra=1"):
        parameter_list = ["ra"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["ra"] == pytest.approx(1, rel=1e-9)

    with app.test_request_context("/?ra=a"):
        parameter_list = ["ra"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )

    with app.test_request_context("/?dec=1"):
        parameter_list = ["dec"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)
        assert parameters["dec"] == pytest.approx(1, rel=1e-9)

    with app.test_request_context("/?dec=a"):
        parameter_list = ["dec"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_duration(app):
    with app.test_request_context("/?duration=1"):
        parameter_list = ["duration"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["duration"] == pytest.approx(1, rel=1e-9)

    with app.test_request_context("/?duration=a"):
        parameter_list = ["duration"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


def test_validate_parameters_fov_radius(app):
    with app.test_request_context("/?fov_radius=1"):
        parameter_list = ["fov_radius"]
        required_parameters = []

        parameters = validate_parameters(request, parameter_list, required_parameters)

        assert parameters["fov_radius"] == pytest.approx(1, rel=1e-9)

    with app.test_request_context("/?fov_radius=a"):
        parameter_list = ["fov_radius"]
        required_parameters = []

        with pytest.raises(ValidationError, match="Invalid parameter format"):
            parameters = validate_parameters(  # noqa: F841
                request, parameter_list, required_parameters
            )


@pytest.mark.parametrize(
    "path,parameter_list,required,key,expected",
    [
        # catalog lookups convert id to an integer NORAD ID...
        (
            "/tools/get-tle-data/?id=25544&id_type=catalog",
            ["id", "id_type"],
            ["id", "id_type"],
            "id",
            25544,
        ),
        # ...but id_type=name is a satellite name and must stay a string
        (
            "/tools/get-tle-data/?id=ISS&id_type=name",
            ["id", "id_type"],
            ["id", "id_type"],
            "id",
            "ISS",
        ),
        # names-from-norad-id takes a NORAD ID with no id_type
        (
            "/tools/names-from-norad-id/?id=25544",
            ["id"],
            ["id"],
            "id",
            25544,
        ),
        # norad_id is always an integer NORAD ID
        ("/?norad_id=25544", ["norad_id"], [], "norad_id", 25544),
        # the catalog-number endpoints pass the NORAD ID as "catalog"
        (
            "/ephemeris/catalog-number/?catalog=25544",
            ["catalog"],
            ["catalog"],
            "catalog",
            25544,
        ),
    ],
    ids=["catalog_id", "name_id", "names_from_norad_id", "norad_id", "catalog"],
)
def test_validate_parameters_norad_id_conversion(
    app, path, parameter_list, required, key, expected
):
    with app.test_request_context(path):
        parameters = validate_parameters(request, parameter_list, required)
        assert parameters[key] == expected


@pytest.mark.parametrize(
    "path,parameter_list,required",
    [
        (
            "/tools/get-tle-data/?id=test&id_type=catalog",
            ["id", "id_type"],
            ["id", "id_type"],
        ),
        ("/tools/names-from-norad-id/?id=test", ["id"], ["id"]),
        ("/?norad_id=test", ["norad_id"], []),
        (
            "/ephemeris/catalog-number/?catalog=test",
            ["catalog"],
            ["catalog"],
        ),
    ],
    ids=["catalog_id", "names_from_norad_id", "norad_id", "catalog"],
)
def test_validate_parameters_norad_id_non_integer(app, path, parameter_list, required):
    with app.test_request_context(path):
        with pytest.raises(ValidationError, match="must be an integer NORAD ID") as exc:
            validate_parameters(request, parameter_list, required)
        assert exc.value.status_code == 400


def test_validate_parameters_search_invalid_date_returns_400(app):
    # A calendar-style date (not Julian Date) on search-satellites must 400, not 500
    with app.test_request_context(
        "/tools/search-satellites/?launch_date_start=2024-01-01"
    ):
        with pytest.raises(ValidationError, match="Julian Date") as exc:
            validate_parameters(request, ["launch_date_start"], [])
        assert exc.value.status_code == 400


def test_validate_parameters_search_valid_jd_date(app):
    with app.test_request_context(
        "/tools/search-satellites/?decay_date_start=2451571.517396"
    ):
        parameters = validate_parameters(request, ["decay_date_start"], [])
        assert parameters["decay_date_start"] is not None


def test_validate_parameters_epoch_invalid_jd_returns_400(app):
    # A calendar-style date (not Julian Date) on the epoch parameter must 400,
    # not 500 -- it is invalid client input, not a server error.
    with app.test_request_context("/tools/get-nearest-omm/?epoch=2024-01-01"):
        with pytest.raises(ValidationError, match="Julian Date") as exc:
            validate_parameters(request, ["epoch"], [])
        assert exc.value.status_code == 400


def test_validate_parameters_epoch_valid_jd(app):
    with app.test_request_context("/tools/get-nearest-omm/?epoch=2451571.517396"):
        parameters = validate_parameters(request, ["epoch"], [])
        assert parameters["epoch"] is not None


def test_validate_parameters_obs_time_invalid_jd_returns_400(app):
    # A calendar-style date (not Julian Date) on mid_obs_time_jd/start_time_jd
    # must 400, not 500 -- it is invalid client input, not a server error.
    with app.test_request_context("/tools/fov/?mid_obs_time_jd=2024-01-01"):
        with pytest.raises(ValidationError, match="Julian Date") as exc:
            validate_parameters(request, ["mid_obs_time_jd"], [])
        assert exc.value.status_code == 400


def test_validate_parameters_obs_time_valid_jd(app):
    with app.test_request_context("/tools/fov/?mid_obs_time_jd=2451571.517396"):
        parameters = validate_parameters(request, ["mid_obs_time_jd"], [])
        assert parameters["mid_obs_time_jd"] is not None


def test_validate_parameters_future_date_rejected(app):
    current_jd = Time(datetime.now(timezone.utc)).jd
    future_jd = current_jd + 15.0  # > 2 weeks in future
    with app.test_request_context(
        f"/?latitude=1&longitude=2&elevation=3&julian_date={future_jd}"
    ):
        parameter_list = ["latitude", "longitude", "elevation", "julian_date"]
        required_parameters = ["latitude", "longitude", "elevation", "julian_date"]

        with pytest.raises(ValidationError, match="Date too far in future") as exc:
            validate_parameters(request, parameter_list, required_parameters)
        assert exc.value.status_code == 400


def test_validate_parameters_future_date_within_limit_allowed(app):
    current_jd = Time(datetime.now(timezone.utc)).jd
    future_jd = current_jd + 5.0  # within 2 weeks in future
    with app.test_request_context(
        f"/?latitude=1&longitude=2&elevation=3&julian_date={future_jd}"
    ):
        parameter_list = ["latitude", "longitude", "elevation", "julian_date"]
        required_parameters = ["latitude", "longitude", "elevation", "julian_date"]

        parameters = validate_parameters(request, parameter_list, required_parameters)
        assert len(parameters["julian_dates"]) == 1


def test_validate_parameters_future_range_rejected(app):
    current_jd = Time(datetime.now(timezone.utc)).jd
    start_jd = current_jd + 1.0
    stop_jd = current_jd + 15.0  # > 2 weeks in future
    with app.test_request_context(
        f"/?latitude=1&longitude=2&elevation=3&startjd={start_jd}&stopjd={stop_jd}&stepjd=1.0"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        with pytest.raises(ValidationError, match="Date too far in future") as exc:
            validate_parameters(request, parameter_list, required_parameters)
        assert exc.value.status_code == 400


def test_validate_parameters_fov_future_date_rejected(app):
    current_jd = Time(datetime.now(timezone.utc)).jd
    future_jd = current_jd + 15.0  # > 2 weeks in future
    with app.test_request_context(f"/tools/fov/?mid_obs_time_jd={future_jd}"):
        with pytest.raises(ValidationError, match="Date too far in future") as exc:
            validate_parameters(request, ["mid_obs_time_jd"], [])
        assert exc.value.status_code == 400

    with app.test_request_context(f"/tools/fov/?start_time_jd={future_jd}"):
        with pytest.raises(ValidationError, match="Date too far in future") as exc:
            validate_parameters(request, ["start_time_jd"], [])
        assert exc.value.status_code == 400


@pytest.mark.parametrize(
    ("start_jd", "stop_jd", "step_jd"),
    [
        pytest.param(2459000.0, 2459014.5, 1.0, id="past-span-over-14-days"),
        pytest.param(2459000.0, 2459020.0, 30.0, id="large-step-span-over-14-days"),
    ],
)
def test_validate_parameters_jd_range_over_14_days_rejected(
    app, start_jd, stop_jd, step_jd
):
    with app.test_request_context(
        f"/?latitude=1&longitude=2&elevation=3&startjd={start_jd}&stopjd={stop_jd}&stepjd={step_jd}"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        with pytest.raises(ValidationError, match="Date range too large") as exc:
            validate_parameters(request, parameter_list, required_parameters)
        assert exc.value.status_code == 400


def test_validate_parameters_jd_range_within_14_days_allowed(app):
    with app.test_request_context(
        "/?latitude=1&longitude=2&elevation=3&startjd=2459000.0&stopjd=2459014.0&stepjd=7.0"
    ):
        parameter_list = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
            "stepjd",
        ]
        required_parameters = [
            "latitude",
            "longitude",
            "elevation",
            "startjd",
            "stopjd",
        ]

        parameters = validate_parameters(request, parameter_list, required_parameters)
        assert len(parameters["julian_dates"]) == 3
