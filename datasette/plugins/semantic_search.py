import asyncio
import struct
import sqlite3
import math
import os
import re
import threading
from contextlib import closing
from urllib.parse import quote

from datasette import hookimpl
from datasette.utils import module_from_path
from datasette.utils.asgi import Response

_model = None
_embeddings_cache = None
_lock = threading.Lock()

# Allow database paths to be configured via environment variables, with
# sensible defaults based on the current file location.
_default_database_dir = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "database")
)
EMBEDDINGS_DB_PATH = os.getenv(
    "EMBEDDINGS_DB_PATH",
    os.path.join(_default_database_dir, "embeddings-vlm2.db"),
)
MEDIAMETA_DB_PATH = os.getenv(
    "MEDIAMETA_DB_PATH",
    os.path.join(_default_database_dir, "mediameta.db"),
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_QUERY_LENGTH = 500


def _connect_mediameta():
    """Read-only connection to mediameta.db, closed when the with-block ends.

    mode=ro makes a wrong MEDIAMETA_DB_PATH fail with an error instead of
    silently creating an empty database file.
    """
    uri = "file:" + quote(os.path.abspath(MEDIAMETA_DB_PATH)) + "?mode=ro"
    return closing(sqlite3.connect(uri, uri=True))


def _query_date_range(start_date, end_date):
    """SourceFile -> effective_date for photos in the date range."""
    sql = "SELECT SourceFile, effective_date FROM exif_with_effective_date WHERE effective_date IS NOT NULL"
    params = []
    if start_date:
        sql += " AND effective_date >= ?"
        params.append(start_date)
    if end_date:
        sql += (
            " AND (effective_date <= ? || ' 23:59:59' OR effective_date LIKE ? || '%')"
        )
        params.extend([end_date, end_date])
    with _connect_mediameta() as conn:
        return dict(conn.execute(sql, params).fetchall())


def _query_dates(source_files):
    """SourceFile -> effective_date for the given photos."""
    if not source_files:
        return {}
    placeholders = ",".join("?" for _ in source_files)
    with _connect_mediameta() as conn:
        return dict(
            conn.execute(
                f"SELECT SourceFile, effective_date FROM exif_with_effective_date WHERE SourceFile IN ({placeholders})",
                source_files,
            ).fetchall()
        )


def _get_model():
    global _model
    with _lock:
        if _model is None:
            from sentence_transformers import SentenceTransformer

            _model = SentenceTransformer("all-MiniLM-L6-v2")
    return _model


def _load_embeddings():
    global _embeddings_cache
    with _lock:
        if _embeddings_cache is not None:
            return _embeddings_cache

        try:
            with sqlite3.connect(EMBEDDINGS_DB_PATH) as conn:
                rows = conn.execute(
                    "SELECT id, embedding, content FROM embeddings WHERE collection_id = 1"
                ).fetchall()
        except sqlite3.Error as e:
            raise RuntimeError(f"Failed to load embeddings: {e}")

        embeddings_cache = []
        for row_id, embedding_blob, content in rows:
            num_floats = len(embedding_blob) // 4
            vector = struct.unpack(f"{num_floats}f", embedding_blob)
            norm = math.sqrt(sum(x * x for x in vector))
            embeddings_cache.append((row_id, vector, norm, content))

        _embeddings_cache = embeddings_cache
    return _embeddings_cache


def _cosine_similarity(vec_a, norm_a, vec_b, norm_b):
    if norm_a == 0 or norm_b == 0:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    return dot / (norm_a * norm_b)


def _load_place_labels_module():
    # Datasette loads plugins-dir files without making them importable, so load
    # the shared label helper by path (it lives next to this file).
    path = os.path.join(os.path.dirname(__file__), "place_labels.py")
    try:
        return module_from_path(path, name="photomanage_place_labels")
    except Exception:
        # Place labels are optional: /search must keep working without them.
        return None


_place_labels = _load_place_labels_module()


def _lookup_place_labels(source_files):
    """Map SourceFile -> place label dict for the given photos.

    Best effort: photos without a place (or a missing geo table) are left out,
    and the gallery shows their filename instead.
    """
    if not source_files or _place_labels is None:
        return {}
    try:
        with _connect_mediameta() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('geo_places', 'geo_places_detail')"
                )
            }
            if not tables:
                return {}
            cols, joins = [], []
            if "geo_places" in tables:
                cols += [f"g.{c} AS geo_{c}" for c in _place_labels.GEO_COLUMNS]
                joins.append(
                    f"LEFT JOIN geo_places g ON {_place_labels.VALID_GPS_SQL} "
                    "AND g.lat_r = round(e.GPSLatitude, 3) "
                    "AND g.lon_r = round(e.GPSLongitude, 3)"
                )
            if "geo_places_detail" in tables:
                cols += [f"d.{c} AS detail_{c}" for c in _place_labels.DETAIL_COLUMNS]
                joins.append(
                    f"LEFT JOIN geo_places_detail d ON {_place_labels.VALID_GPS_SQL} "
                    "AND d.lat_r = round(e.GPSLatitude, 5) "
                    "AND d.lon_r = round(e.GPSLongitude, 5)"
                )
            placeholders = ",".join("?" for _ in source_files)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT e.SourceFile, {', '.join(cols)} FROM exif e "
                f"{' '.join(joins)} WHERE e.SourceFile IN ({placeholders})",
                source_files,
            ).fetchall()
    except sqlite3.Error:
        return {}

    place_map = {}
    for row in rows:
        labels = _place_labels.place_labels_from_row(row)
        if labels["primary"]:
            title = row["geo_display_name"] if "geo_places" in tables else ""
            labels["title"] = title or labels["primary"]
            place_map[row["SourceFile"]] = labels
    return place_map


async def search_handler(request, datasette):
    q = request.args.get("q", "").strip()
    if not q:
        return Response.json({"error": "Missing 'q' parameter"}, status=400)
    if len(q) > _MAX_QUERY_LENGTH:
        return Response.json(
            {"error": f"Query too long (max {_MAX_QUERY_LENGTH} characters)"},
            status=400,
        )

    try:
        n = int(request.args.get("n", "20"))
    except ValueError:
        n = 20
    n = max(1, min(n, 200))

    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    # Validate date format
    if start_date and not _DATE_RE.match(start_date):
        start_date = ""
    if end_date and not _DATE_RE.match(end_date):
        end_date = ""

    # If date filters are provided, build a map of SourceFile -> effective_date
    # so we can restrict search results to the date range
    date_map = {}
    date_filter_ids = None
    if start_date or end_date:
        # Database lookups run in a worker thread so they don't block the event loop
        try:
            date_map = await asyncio.to_thread(_query_date_range, start_date, end_date)
        except sqlite3.Error:
            return Response.json(
                {"error": "Unable to perform search. Please try again later."},
                status=500,
            )
        date_filter_ids = set(date_map.keys())

    try:
        model = _get_model()
        all_embeddings = _load_embeddings()
    except RuntimeError:
        return Response.json(
            {"error": "Unable to perform search. Please try again later."},
            status=500,
        )

    query_embedding = model.encode(q).tolist()
    query_norm = math.sqrt(sum(x * x for x in query_embedding))

    scores = []
    for row_id, vector, norm, content in all_embeddings:
        if date_filter_ids is not None and row_id not in date_filter_ids:
            continue
        score = _cosine_similarity(query_embedding, query_norm, vector, norm)
        scores.append((score, row_id, content))

    scores.sort(key=lambda x: x[0], reverse=True)

    top_scores = scores[:n]

    # If no date filter was applied, look up dates for the top results
    if date_filter_ids is None:
        try:
            date_map = await asyncio.to_thread(
                _query_dates, [row_id for _, row_id, _ in top_scores]
            )
        except sqlite3.Error:
            # Same as the date-filtered path: a broken or misconfigured
            # mediameta.db is an error, not a search with blank dates.
            return Response.json(
                {"error": "Unable to perform search. Please try again later."},
                status=500,
            )

    place_map = await asyncio.to_thread(
        _lookup_place_labels, [row_id for _, row_id, _ in top_scores]
    )

    results = []
    for score, row_id, content in top_scores:
        labels = place_map.get(row_id, {})
        results.append(
            {
                "id": row_id,
                "score": round(score, 4),
                "content": content or "",
                "date": date_map.get(row_id) or "",
                "place": labels.get("primary", ""),
                "place_secondary": labels.get("secondary", ""),
                "place_title": labels.get("title", ""),
            }
        )

    return Response.json(results)


@hookimpl
def register_routes():
    return [
        (r"^/search$", search_handler),
    ]
