"""Two-line place labels for photos, built from the reverse-geocoding tables.

geo_places (~110 m cells) and geo_places_detail (~1 m cells) are built by
scripts/reverse_geocode.py. The labels are used by the gallery cards, the photo
page heading, and the /search results, so they all follow one rule:

  primary   the most specific name: street-level feature (park, trail, ...) or
            road from geo_places_detail, else the first part of geo_places'
            display_name (e.g. "Meadowsweet"), else the city
  secondary short context for cards: city, state
  full      longer context for the photo page: city, county, state, country

Exposed to templates as the Jinja global place_labels(geo, detail).
"""

from datasette import hookimpl


def _get(row, key):
    if row is None:
        return ""
    try:
        value = row[key]
    except (KeyError, IndexError):
        return ""
    return (value or "").strip() if isinstance(value, str) else ""


def _context(primary, parts):
    """Join parts, dropping blanks, duplicates, and the primary name itself."""
    seen = {primary.casefold()} if primary else set()
    kept = []
    for part in parts:
        if part and part.casefold() not in seen:
            seen.add(part.casefold())
            kept.append(part)
    return ", ".join(kept)


def place_labels(geo=None, detail=None):
    """Return {"primary", "secondary", "full"}; all empty when there is no place."""
    city = _get(geo, "city") or _get(detail, "city") or _get(geo, "neighbourhood")
    county = _get(geo, "county")
    state = _get(geo, "state")
    country = _get(geo, "country")

    # Nominatim sometimes names a point with just a number (house or gate
    # number, e.g. "1"); that is no use as a label, so fall back to the road.
    feature = _get(detail, "feature_name")
    if not any(ch.isalpha() for ch in feature):
        feature = ""
    display_first = _get(geo, "display_name").split(",")[0].strip()
    primary = feature or _get(detail, "road") or display_first or city or county
    if not primary:
        return {"primary": "", "secondary": "", "full": ""}

    secondary = _context(primary, [city, state]) or _context(primary, [country])
    full = _context(primary, [city, county, state, country])
    return {"primary": primary, "secondary": secondary, "full": full}


# Only real GPS fixes: numeric coordinates (empty strings round to 0) and not
# the bogus 0,0 fix. Matches has_gps on the photo page. Use in JOIN ... ON.
VALID_GPS_SQL = (
    "typeof(e.GPSLatitude) IN ('real', 'integer') "
    "AND typeof(e.GPSLongitude) IN ('real', 'integer') "
    "AND NOT (e.GPSLatitude = 0 AND e.GPSLongitude = 0)"
)

GEO_COLUMNS = ("display_name", "neighbourhood", "city", "county", "state", "country")
DETAIL_COLUMNS = ("feature_name", "road", "city")


def place_labels_from_row(row):
    """Same as place_labels, for one joined row with geo_* and detail_* columns."""
    geo = {c: _get(row, "geo_" + c) for c in GEO_COLUMNS}
    detail = {c: _get(row, "detail_" + c) for c in DETAIL_COLUMNS}
    return place_labels(geo, detail)


@hookimpl
def prepare_jinja2_environment(env):
    env.globals["place_labels"] = place_labels
    env.globals["place_labels_from_row"] = place_labels_from_row
    env.globals["place_valid_gps_sql"] = VALID_GPS_SQL
