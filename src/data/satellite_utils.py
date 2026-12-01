import logging
import re
import time
from datetime import datetime, timezone

import pandas as pd
import psycopg2
import requests
from bs4 import BeautifulSoup
from connections import get_spacetrack_login


def get_decayed_satellites(cursor, connection):
    with requests.Session() as session:
        username, password = get_spacetrack_login()
        site_cred = {
            "identity": username,
            "password": password,
        }
        base_uri = "https://www.space-track.org"
        resp = session.post(base_uri + "/ajaxauth/login", data=site_cred)
        if resp.status_code != 200:
            raise requests.HTTPError(resp, "failed on login")

        decayed_satellites = session.get(
            "https://www.space-track.org/basicspacedata/query/class/satcat_change/PREVIOUS_DECAY/null-val/CURRENT_DECAY/%3C%3Enull-val/orderby/CHANGE_MADE%20desc/format/json/change_made/%3Enow-1",
            timeout=60,
        )

        try:
            log_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            logging.info(f"{log_time}\tUpdating decayed satellites...")
            update_decayed_satellites(decayed_satellites, cursor)
            connection.commit()
        except Exception as err:
            log_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            logging.error(log_time + "\t" + "database ERROR:", err)
            connection.rollback()


def update_decayed_satellites(decayed_satellites, cursor):
    decayed_satellites = decayed_satellites.json()
    for sat in decayed_satellites:
        try:
            current_date_time = datetime.now(timezone.utc)

            decay_date = sat.get("CURRENT_DECAY", None)
            sat_name = sat.get("CURRENT_NAME", None)
            sat_number = int(sat.get("NORAD_CAT_ID", None))
            query = """
                UPDATE satellites SET DECAY_DATE = %s, DATE_MODIFIED = %s
                WHERE SAT_NAME = %s AND SAT_NUMBER = %s;
                """

            cursor.execute(query, (decay_date, current_date_time, sat_name, sat_number))
            logging.info(f"Query: {cursor.query}")
            # if cursor.rowcount == 0:
            #    logging.warning(
            #        f"Unable to update decay date for {sat_name} ({sat_number})"
            #    )  # noqa: E501
        except Exception as err:
            log_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            logging.error(log_time + "\t" + "database ERROR:", err)
            raise


def get_starlink_satellites(cursor: psycopg2.extensions.cursor) -> list[tuple]:
    """
    Get all Starlink satellites from the database.

    Args:
        cursor: Database cursor

    Returns:
        List of satellite tuples: (id, sat_number, sat_name, object_id).
    """
    cursor.execute(
        "SELECT id, sat_number, sat_name, object_id "
        "FROM satellites WHERE sat_name LIKE '%STARLINK%'"
    )
    return cursor.fetchall()


def extract_launch_number(launch_id: str | None) -> str:
    """
    Extract and clean the launch number.

    Args:
        launch_id: Raw launch ID string

    Returns:
        Cleaned launch number
    """
    if not launch_id:
        return ""

    # Normalize dash variants (Wikipedia uses en/em dashes) to a plain hyphen
    launch_id = launch_id.replace("–", "-").replace("—", "-")

    # Remove any letter characters (leave numbers and punctuation)
    return re.sub(r"[a-zA-Z]", "", launch_id)


# Wikimedia requires automated clients to use the API with a descriptive
# User-Agent identifying the tool and a contact URL.
WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"
WIKIPEDIA_USER_AGENT = (
    "SatChecker/1.0 (https://github.com/iausathub/satchecker) python-requests"
)


def fetch_wikipedia_page(page_title: str) -> BeautifulSoup:
    """
    Fetch a Wikipedia page's rendered HTML via the Wikimedia Action API.

    Using the API with a descriptive User-Agent is the access pattern the
    Wikimedia Foundation supports for automated clients; requesting the public
    HTML page directly returns HTTP 429 for traffic it flags as automated. The
    parsed HTML still contains the "wikitable" tables the caller parses.

    Args:
        page_title: The Wikipedia page title (e.g.
            "List_of_Starlink_and_Starshield_launches")

    Returns:
        BeautifulSoup object with the parsed page HTML

    Raises:
        requests.exceptions.RequestException: If the request fails
    """
    logging.info(f"Fetching Wikipedia page '{page_title}' via the Action API")

    params = {
        "action": "parse",
        "page": page_title,
        "prop": "text",
        "format": "json",
        "formatversion": "2",
        "redirects": "1",
    }
    headers = {"User-Agent": WIKIPEDIA_USER_AGENT}

    for attempt in range(3):
        try:
            response = requests.get(
                WIKIPEDIA_API_URL, params=params, headers=headers, timeout=30
            )
            response.raise_for_status()
            payload = response.json()
            if "error" in payload:
                info = payload["error"].get("info", payload["error"])
                raise requests.exceptions.RequestException(
                    f"Wikipedia API error: {info}"
                )
            try:
                html = payload["parse"]["text"]
            except (KeyError, TypeError) as e:
                # Treat an unexpected response shape as a retryable request
                # failure so the caller's RequestException handling still
                # degrades gracefully instead of crashing on a raw KeyError.
                raise requests.exceptions.RequestException(
                    f"Unexpected Wikipedia API response shape: {e}"
                ) from e
            return BeautifulSoup(html, "html.parser")
        except requests.exceptions.RequestException as e:
            if attempt == 2:
                logging.error(
                    f"Failed to fetch Wikipedia page '{page_title}' "
                    f"after 3 attempts: {e}"
                )
                raise
            else:
                logging.warning(
                    f"Attempt {attempt + 1} failed for '{page_title}', retrying: {e}"
                )
                time.sleep(1)


def clean_column_names(df: pd.DataFrame) -> pd.DataFrame:
    """
    Clean DataFrame column names, handling multi-level headers.

    Args:
        df: The DataFrame with columns to clean

    Returns:
        DataFrame with cleaned column names
    """
    cleaned_columns = []
    for col in df.columns:
        if isinstance(col, tuple):
            # Join multi-level column names
            col_str = "_".join([str(c).strip() for c in col if c])
        else:
            col_str = str(col)
        # Clean the resulting string
        cleaned_columns.append(col_str.strip().lower().replace(" ", "_"))

    df.columns = cleaned_columns
    return df


def clean_generation_name(generation: str) -> str:
    """
    Clean generation name by removing footnote references and parenthetical
    annotations (e.g. "v2 mini (?)" -> "v2 mini").

    Args:
        generation: Raw generation name

    Returns:
        Cleaned generation name
    """
    generation = re.sub(r"\[\d+\]", "", generation)
    generation = re.sub(r"\s*\([^)]*\)", "", generation)
    return generation.strip()


def scrape_starlink_data(
    sat_number_and_launch: list[tuple[int, int, str, str]],
) -> dict:
    """
    Scrape Starlink generation data from Wikipedia and match with satellite information.

    Args:
        sat_number_and_launch: List of tuples containing satellite information:
            - sat_id: Satellite database ID
            - sat_number: NORAD catalog number
            - sat_name: Satellite name
            - launch_number: Launch identifier

    Returns:
        Dictionary with satellite data matched to Starlink generations
    """
    page_title = "List_of_Starlink_and_Starshield_launches"
    url = f"https://en.wikipedia.org/wiki/{page_title}"

    try:
        soup = fetch_wikipedia_page(page_title)
    except requests.exceptions.RequestException as e:
        logging.error(f"Failed to fetch Wikipedia data: {e}")
        logging.info(
            "Skipping Starlink generation data due to Wikipedia access failure"
        )
        return {"error": "Wikipedia access failed"}

    # The page has several "wikitable" tables (Falcon 9, Starshield, and
    # Starship launches). Newer generations such as v3 only appear in the
    # Starship table, so scan every wikitable that exposes the generation
    # column instead of only the first one.
    tables = soup.find_all("table", {"class": "wikitable"})
    if not tables:
        logging.error("Failed to find wikitable on the page")
        return {"error": "Table not found"}

    gen_col = "sat._ver._sat._ver."
    launch_col = "cospar_id_cospar_id"

    # Extract generation info from every table that has the columns we need
    generation_sets = []
    for table in tables:
        try:
            df = clean_column_names(pd.read_html(str(table))[0])
        except ValueError as e:
            logging.warning(f"Skipping unparseable wikitable: {e}")
            continue
        if gen_col not in df.columns or launch_col not in df.columns:
            continue
        for _, row in df.iterrows():
            try:
                generation = row.get(gen_col, "")
                launch_number = row.get(launch_col, "")
                if pd.isna(generation) or pd.isna(launch_number):
                    continue

                # Clean up the generation string
                generation = clean_generation_name(str(generation))

                # Skip mixed-manifest simulator flights (e.g. "v3,v2"); those
                # payloads were simulators that reentered and are not tracked
                # as Starlink satellites.
                if "," in generation:
                    continue

                # Only accept version-like values (e.g. v1, v1.5, v2 mini, v3).
                # Other tables (notably Starshield) put mission descriptions in
                # this column, which must not be treated as a generation.
                if not re.match(r"v\d", generation, re.IGNORECASE):
                    continue

                # Normalize the launch number the same way the satellite side is
                # normalized so the two can be compared (handles dash variants
                # and piece-letter suffixes).
                generation_info = {
                    "launch_number": extract_launch_number(str(launch_number)),
                    "generation": generation,
                }
                generation_sets.append(generation_info)
            except (ValueError, AttributeError) as e:
                logging.warning(f"Error processing row {row}: {e}")

    # Keep a list of all generation names
    generation_names = list(
        {entry["generation"] for entry in generation_sets if entry["generation"]}
    )
    logging.info(f"Found {len(generation_names)} different Starlink generations")

    # Match satellites with their generations
    satellites = []
    total_matched = 0
    for entry in generation_sets:
        satellites_from_this_launch = []
        for sat in sat_number_and_launch:
            try:
                if sat[3] == entry["launch_number"]:
                    satellites_from_this_launch.append(sat)
            except (IndexError, TypeError) as e:
                logging.warning(f"Error matching satellite {sat}: {e}")

        # Create entry for each satellite
        generation = entry["generation"]
        for satellite in satellites_from_this_launch:
            satellite_entry = {
                "launch_number": entry["launch_number"],
                "generation": generation,
                "sat_id": satellite[0],
                "sat_number": satellite[1],
                "sat_name": satellite[2],
            }
            satellites.append(satellite_entry)

        total_matched += len(satellites_from_this_launch)

    logging.info(f"Matched {total_matched} satellites to their generations")

    # Create final structure
    data = {
        "metadata": {
            "last_updated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M"),
            "source": url,
        },
        "satellites": satellites,
        "satellite_count": len(satellites),
        "generations": generation_names,
    }

    return data


def get_starlink_generations(cursor, connection):
    """
    Update Starlink satellite generations in the database by scraping Wikipedia data.

    Args:
        cursor: Database cursor
        connection: Database connection
    """
    current_starlink_satellites = get_starlink_satellites(cursor)

    # Prepare satellite data for matching. Columns come from the explicit SELECT
    # in get_starlink_satellites: (id, sat_number, sat_name, object_id).
    sat_id_number_and_launch = []
    for satellite in current_starlink_satellites:
        launch_number = extract_launch_number(satellite[3])
        sat_id_number_and_launch.append(
            (satellite[0], satellite[1], satellite[2], launch_number)
        )

    # Use existing function to scrape and process data
    data = scrape_starlink_data(sat_id_number_and_launch)
    if "error" in data:
        logging.error(f"Failed to scrape Starlink data: {data['error']}")
        return

    # Update database with generation information
    total_matched = 0
    for satellite in data["satellites"]:
        cursor.execute(
            "UPDATE satellites SET generation = %s WHERE id = %s",
            (satellite["generation"], satellite["sat_id"]),
        )
        total_matched += 1

    connection.commit()
    logging.info(
        f"Updated generation information for {total_matched} Starlink satellites"
    )
    unmatched = len(current_starlink_satellites) - total_matched
    if unmatched > 0:
        logging.warning(
            f"{unmatched} of {len(current_starlink_satellites)} Starlink satellites "
            "were not matched to a generation"
        )
