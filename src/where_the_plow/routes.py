# src/where_the_plow/routes.py
import asyncio
import logging
import threading
import time
from datetime import datetime, timezone, timedelta

import httpx
from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse

from where_the_plow import cache
from where_the_plow.models import (
    CoverageFeatureCollection,
    Feature,
    FeatureCollection,
    FeatureProperties,
    Pagination,
    PointGeometry,
    SignupRequest,
    StatsResponse,
    ViewportTrack,
)
from where_the_plow.payload import Payload
from where_the_plow.snapshot import build_realtime_snapshot

log = logging.getLogger(__name__)


# ── Generic in-memory rate limiter ────────────────────


class RateLimiter:
    """Sliding-window rate limiter keyed by an arbitrary string (typically IP)."""

    def __init__(self, max_hits: int, window_seconds: int):
        self.max_hits = max_hits
        self.window = window_seconds
        self._hits: dict[str, list[float]] = {}

    def is_limited(self, key: str) -> bool:
        now = time.monotonic()
        bucket = self._hits.get(key)
        if bucket is not None:
            bucket = [t for t in bucket if now - t < self.window]
            if not bucket:
                del self._hits[key]
                bucket = []
        else:
            bucket = []
        if len(bucket) >= self.max_hits:
            return True
        bucket.append(now)
        self._hits[key] = bucket
        return False


_signup_limiter = RateLimiter(max_hits=3, window_seconds=1800)  # 3 per 30 min
_viewport_limiter = RateLimiter(max_hits=60, window_seconds=300)  # 60 per 5 min
_search_limiter = RateLimiter(
    max_hits=6, window_seconds=60
)  # 6 searches per min per IP


# ── Nominatim search proxy ────────────────────────────

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = (
    "WhereThePlow/1.0 (St. John's snowplow tracker; https://plow.jackharrhy.dev)"
)
ST_JOHNS_VIEWBOX = "-52.85,47.45,-52.55,47.65"

_nominatim_last_request: float = 0.0  # monotonic timestamp of last outbound request


def _client_ip(request: Request) -> str:
    return request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (
        request.client.host if request.client else "unknown"
    )


router = APIRouter()

DEFAULT_LIMIT = 200
MAX_LIMIT = 2000
STATS_CACHE_TTL_SECONDS = 60
_stats_cache_lock = threading.Lock()

# Lets shared caches/proxies coalesce the 6s polls from every open tab.
VEHICLES_CACHE_CONTROL = "public, max-age=3"
_realtime_lock = threading.Lock()


def _rows_to_feature_collection(rows: list[dict], limit: int) -> FeatureCollection:
    features = []
    for r in rows:
        ts_str = (
            r["timestamp"].isoformat()
            if isinstance(r["timestamp"], datetime)
            else str(r["timestamp"])
        )
        features.append(
            Feature(
                geometry=PointGeometry(coordinates=[r["longitude"], r["latitude"]]),
                properties=FeatureProperties(
                    vehicle_id=r["vehicle_id"],
                    description=r["description"],
                    vehicle_type=r["vehicle_type"],
                    speed=r["speed"],
                    bearing=r["bearing"],
                    is_driving=r["is_driving"],
                    timestamp=ts_str,
                    source=r.get("source", "st_johns"),
                ),
            )
        )

    has_more = len(features) == limit
    next_cursor = features[-1].properties.timestamp if has_more else None

    return FeatureCollection(
        features=features,
        pagination=Pagination(
            limit=limit,
            count=len(features),
            next_cursor=next_cursor,
            has_more=has_more,
        ),
    )


def _source_last_updated(snapshots: dict[str, dict], source_name: str) -> str | None:
    """Derive the most recent vehicle timestamp from a source's cached snapshot."""
    fc = snapshots.get(source_name)
    if not fc:
        return None
    features = fc.get("features", [])
    if not features:
        return None
    latest = max(
        (
            f["properties"]["timestamp"]
            for f in features
            if f.get("properties", {}).get("timestamp")
        ),
        default=None,
    )
    return latest


@router.get(
    "/sources",
    summary="Available data sources",
    description="Returns metadata about each configured plow data source, "
    "including the timestamp of the most recent vehicle position per source.",
    tags=["sources"],
)
def get_sources(request: Request):
    from where_the_plow.config import SOURCES

    store = getattr(request.app.state, "store", {})
    snapshots = store.get("realtime", {})

    return {
        name: {
            "display_name": src.display_name,
            "center": list(src.center),
            "zoom": src.zoom,
            "enabled": src.enabled,
            "min_coverage_zoom": src.min_coverage_zoom,
            "last_updated": _source_last_updated(snapshots, name),
        }
        for name, src in SOURCES.items()
        if src.enabled
    }


def _rebuild_dirty_snapshots(db, store: dict, only: str | None) -> None:
    dirty = store.get("dirty", {})
    for src_name, is_dirty in list(dirty.items()):
        if is_dirty and (only is None or src_name == only):
            store["realtime"][src_name] = build_realtime_snapshot(db, source=src_name)
            dirty[src_name] = False


def _snapshot_payload(store: dict, key: str, snapshots: list[dict]) -> Payload:
    """Serialize merged snapshots once, reusing it until any snapshot is replaced.

    Snapshots are replaced (never mutated) on rebuild, so identity comparison is
    enough to detect staleness. The cache holds references to the snapshot
    dicts so their ids can't be recycled.
    """
    payloads = store.setdefault("payloads", {})
    hit = payloads.get(key)
    if hit is not None:
        cached_snapshots, payload = hit
        if len(cached_snapshots) == len(snapshots) and all(
            a is b for a, b in zip(cached_snapshots, snapshots)
        ):
            return payload
    features = [f for fc in snapshots for f in fc.get("features", [])]
    payload = Payload.from_obj({"type": "FeatureCollection", "features": features})
    payloads[key] = (snapshots, payload)
    return payload


@router.get(
    "/vehicles",
    response_model=FeatureCollection,
    summary="Current vehicle positions",
    description="Returns the latest known position for every vehicle as a GeoJSON "
    "FeatureCollection with cursor-based pagination.",
    tags=["vehicles"],
)
def get_vehicles(
    request: Request,
    limit: int = Query(
        DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Max features per page"
    ),
    after: datetime | None = Query(
        None, description="Cursor: return features after this timestamp (ISO 8601)"
    ),
    source: str | None = Query(
        None,
        description="Filter by data source (e.g. 'st_johns', 'mt_pearl', 'provincial')",
    ),
):
    # Return cached realtime snapshot if available and no pagination cursor.
    # The collector sets dirty flags instead of eagerly rebuilding snapshots,
    # so we rebuild lazily here only when someone actually requests the data.
    store = getattr(request.app.state, "store", {})
    if after is None and "realtime" in store:
        db = request.app.state.db
        with _realtime_lock:
            _rebuild_dirty_snapshots(db, store, only=source)
            if source is None:
                payload = _snapshot_payload(
                    store, "*", list(store["realtime"].values())
                )
            elif source in store["realtime"]:
                payload = _snapshot_payload(store, source, [store["realtime"][source]])
            else:
                payload = None  # source not in cache — fall through to DB query
        if payload is not None:
            return payload.response(request, VEHICLES_CACHE_CONTROL)

    db = request.app.state.db
    rows = db.get_latest_positions(limit=limit, after=after, source=source)
    return _rows_to_feature_collection(rows, limit)


@router.get(
    "/vehicles/nearby",
    response_model=FeatureCollection,
    summary="Nearby vehicles",
    description="Returns current vehicle positions within a radius of a given point. "
    "Uses DuckDB spatial ST_DWithin for fast lookups.",
    tags=["vehicles"],
)
def get_vehicles_nearby(
    request: Request,
    lat: float = Query(..., ge=-90, le=90, description="Latitude"),
    lng: float = Query(..., ge=-180, le=180, description="Longitude"),
    radius: float = Query(500, ge=1, le=5000, description="Radius in meters"),
    limit: int = Query(
        DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Max features per page"
    ),
    after: datetime | None = Query(
        None, description="Cursor: return features after this timestamp (ISO 8601)"
    ),
    source: str | None = Query(
        None,
        description="Filter by data source (e.g. 'st_johns', 'mt_pearl', 'provincial')",
    ),
):
    db = request.app.state.db
    rows = db.get_nearby_vehicles(
        lat=lat, lng=lng, radius_m=radius, limit=limit, after=after, source=source
    )
    return _rows_to_feature_collection(rows, limit)


@router.get(
    "/vehicles/{vehicle_id}/history",
    response_model=FeatureCollection,
    summary="Vehicle position history",
    description="Returns the position history for a single vehicle over a time range "
    "as a GeoJSON FeatureCollection.",
    tags=["vehicles"],
)
def get_vehicle_history(
    request: Request,
    vehicle_id: str,
    since: datetime | None = Query(
        None, description="Start of time range (ISO 8601). Default: 4 hours ago."
    ),
    until: datetime | None = Query(
        None, description="End of time range (ISO 8601). Default: now."
    ),
    limit: int = Query(
        DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Max features per page"
    ),
    after: datetime | None = Query(
        None, description="Cursor: return features after this timestamp (ISO 8601)"
    ),
    source: str | None = Query(
        None,
        description="Filter by data source (e.g. 'st_johns', 'mt_pearl', 'provincial')",
    ),
):
    db = request.app.state.db
    now = datetime.now(timezone.utc)
    if since is None:
        since = now - timedelta(hours=4)
    if until is None:
        until = now
    rows = db.get_vehicle_history(
        vehicle_id, since=since, until=until, limit=limit, after=after, source=source
    )
    return _rows_to_feature_collection(rows, limit)


@router.get(
    "/coverage",
    response_model=CoverageFeatureCollection,
    summary="Coverage trails",
    description="Returns per-vehicle LineString trails within a time range, "
    "downsampled to ~1 point per 30 seconds. Each feature includes a "
    "parallel timestamps array for recency-based visualization.",
    tags=["coverage"],
)
def get_coverage(
    request: Request,
    since: datetime | None = Query(
        None, description="Start of time range (ISO 8601). Default: 24 hours ago."
    ),
    until: datetime | None = Query(
        None, description="End of time range (ISO 8601). Default: now."
    ),
    source: str | None = Query(
        None,
        description="Filter by data source (e.g. 'st_johns', 'mt_pearl', 'provincial')",
    ),
):
    db = request.app.state.db
    now = datetime.now(timezone.utc)
    if since is None:
        since = now - timedelta(hours=24)
    if until is None:
        until = now

    def build() -> Payload:
        # Disk cache survives restarts; the in-memory payload cache in front of
        # it serves the hot windows (e.g. "last 24h") without re-reading JSON.
        trails = cache.get(since, until, source=source)
        if trails is None:
            trails = db.get_coverage_trails(since=since, until=until, source=source)
            cache.put(since, until, trails, source=source)
        return Payload.from_obj(_trails_to_feature_collection(trails))

    ttl = cache.ttl_for(until)
    key = f"{since.isoformat()}|{until.isoformat()}|{source or ''}"
    payload = request.app.state.coverage_payloads.get_or_build(key, ttl, build)
    return payload.response(request, f"public, max-age={min(ttl, 300)}")


def _trails_to_feature_collection(trails: list[dict]) -> dict:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": t["coordinates"]},
                "properties": {
                    "vehicle_id": t["vehicle_id"],
                    "vehicle_type": t["vehicle_type"],
                    "description": t["description"],
                    "timestamps": t["timestamps"],
                    "source": t.get("source", "st_johns"),
                },
            }
            for t in trails
        ],
    }


@router.get(
    "/stats",
    response_model=StatsResponse,
    summary="Collection statistics",
    description="Returns aggregate statistics about the collected plow tracking data.",
    tags=["stats"],
)
def get_stats(request: Request):
    db = request.app.state.db
    now = time.monotonic()
    cached = getattr(request.app.state, "stats_cache", None)

    if cached is not None and now < cached[0]:
        stats = cached[1]
    else:
        # Avoid a cache stampede when several clients refresh together.
        with _stats_cache_lock:
            cached = getattr(request.app.state, "stats_cache", None)
            now = time.monotonic()
            if cached is not None and now < cached[0]:
                stats = cached[1]
            else:
                stats = db.get_stats()
                request.app.state.stats_cache = (
                    now + STATS_CACHE_TTL_SECONDS,
                    stats,
                )

    earliest = stats.get("earliest")
    latest = stats.get("latest")
    return StatsResponse(
        total_positions=stats["total_positions"],
        total_vehicles=stats["total_vehicles"],
        active_vehicles=stats.get("active_vehicles", 0),
        earliest=earliest.isoformat() if earliest else None,
        latest=latest.isoformat() if latest else None,
        db_size_bytes=stats.get("db_size_bytes"),
    )


@router.post(
    "/track",
    status_code=204,
    summary="Track viewport focus",
    description="Records an anonymous viewport focus event for analytics. "
    "Called by the frontend when a user settles on a map area.",
    tags=["analytics"],
)
def track_viewport(request: Request, body: ViewportTrack):
    ip = _client_ip(request)

    if _viewport_limiter.is_limited(ip):
        return Response(status_code=429)

    user_agent = request.headers.get("user-agent", "")
    db = request.app.state.db
    sw = body.bounds.get("sw", [0, 0])
    ne = body.bounds.get("ne", [0, 0])
    db.insert_viewport(
        ip=ip,
        user_agent=user_agent,
        zoom=body.zoom,
        center_lng=body.center[0],
        center_lat=body.center[1],
        sw_lng=sw[0],
        sw_lat=sw[1],
        ne_lng=ne[0],
        ne_lat=ne[1],
    )
    return Response(status_code=204)


@router.post(
    "/signup",
    status_code=204,
    summary="Email signup",
    description="Records an email signup for notifications about plow tracking, "
    "new projects, or the Silicon Harbour newsletter.",
    tags=["signup"],
)
def signup(request: Request, body: SignupRequest):
    ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    if _signup_limiter.is_limited(ip):
        return Response(status_code=429)

    db = request.app.state.db
    db.insert_signup(
        email=body.email,
        name=body.name,
        ip=ip,
        user_agent=user_agent,
        notify_plow=body.notify_plow,
        notify_projects=body.notify_projects,
        notify_siliconharbour=body.notify_siliconharbour,
        note=body.note,
    )
    return Response(status_code=204)


@router.get(
    "/search",
    summary="Geocode an address via Nominatim (cached proxy)",
    description="Proxies search queries to Nominatim with server-side caching and "
    "rate limiting. Results are cached for 24 hours. Respects Nominatim's "
    "usage policy (max 1 req/sec, proper User-Agent, caching).",
    tags=["search"],
)
async def search_address(
    request: Request,
    q: str = Query(..., min_length=2, max_length=200, description="Search query"),
):
    global _nominatim_last_request

    ip = _client_ip(request)
    if _search_limiter.is_limited(ip):
        return Response(status_code=429)

    cache_key = q.strip().lower()

    cached = cache.search_get(cache_key)
    if cached is not None:
        return JSONResponse(content=cached)

    # Enforce 1 req/sec to Nominatim across all users
    now = time.monotonic()
    wait = 1.0 - (now - _nominatim_last_request)
    if wait > 0:
        await asyncio.sleep(wait)

    params = {
        "q": q.strip() + ", St. John's Newfoundland",
        "format": "json",
        "addressdetails": "1",
        "limit": "5",
        "viewbox": ST_JOHNS_VIEWBOX,
        "bounded": "0",
    }

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                NOMINATIM_URL,
                params=params,
                headers={"User-Agent": NOMINATIM_USER_AGENT},
                timeout=10.0,
            )
        _nominatim_last_request = time.monotonic()

        if resp.status_code != 200:
            log.warning("Nominatim returned %s for query %r", resp.status_code, q)
            return Response(status_code=502)

        raw = resp.json()
        results = [_format_search_result(r) for r in raw]
        cache.search_put(cache_key, results)
        return JSONResponse(content=results)

    except httpx.TimeoutException:
        log.warning("Nominatim timeout for query %r", q)
        return Response(status_code=504)
    except Exception:
        log.exception("Nominatim proxy error for query %r", q)
        return Response(status_code=502)


def _format_search_result(result: dict) -> dict:
    """Build a clean, short label from Nominatim's structured address fields."""
    addr = result.get("address", {})
    lat = result.get("lat")
    lon = result.get("lon")

    parts: list[str] = []

    # Primary name: building/POI name if it differs from the road
    name = result.get("name", "")
    road = addr.get("road", "")

    # House number + road (e.g. "100 Elizabeth Avenue")
    house = addr.get("house_number", "")
    road_part = f"{house} {road}".strip() if house else road

    if name and name != road:
        parts.append(name)
        if road_part:
            parts.append(road_part)
    elif road_part:
        parts.append(road_part)

    # Neighbourhood / quarter
    neighbourhood = (
        addr.get("neighbourhood") or addr.get("quarter") or addr.get("suburb")
    )
    if neighbourhood:
        parts.append(neighbourhood)

    # City — include it so results outside St. John's still make sense
    city = addr.get("city") or addr.get("town") or addr.get("village")
    if city:
        parts.append(city)

    label = ", ".join(parts) if parts else result.get("display_name", "Unknown")

    return {"lat": lat, "lon": lon, "label": label}
