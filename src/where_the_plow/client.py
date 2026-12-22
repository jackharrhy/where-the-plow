import logging
import re
from xml.etree import ElementTree
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import AliasChoices, BaseModel, Field, field_validator

logger = logging.getLogger(__name__)

# The AVL API returns epoch-millisecond timestamps that represent
# Newfoundland Standard Time (UTC-3:30) but are encoded as if they were UTC.
# To get the real UTC time we must add the 3:30 offset back.
_NST_CORRECTION = timedelta(hours=3, minutes=30)


# ── AVL (St. John's) response models ────────────────────────────────


class AvlGeometry(BaseModel):
    x: float = 0.0
    y: float = 0.0


class AvlAttributes(BaseModel):
    OBJECTID: int
    VehicleType: str = ""
    LocationDateTime: int
    Bearing: int = 0
    isDriving: str = ""


class AvlFeature(BaseModel):
    attributes: AvlAttributes
    geometry: AvlGeometry = AvlGeometry()


class AvlResponse(BaseModel):
    features: list[AvlFeature] = []


# ── AATracking (Mt Pearl / Provincial) response models ───────────────

# Map LOO_TYPE to normalized vehicle types matching St. John's AVL.
_AATRACKING_TYPE_MAP = {
    "HEAVY_TYPE": "LOADER",
    "TRUCK_TYPE": "SA PLOW TRUCK",
}


def _aa(legacy: str, current: str) -> AliasChoices:
    # The Dec 2026 portal rewrite (/api/Public/FetchPublicVehicles) switched
    # from UPPER_SNAKE to camelCase keys; accept both.
    return AliasChoices(legacy, current)


class AATrackingItem(BaseModel):
    VEH_ID: int = Field(validation_alias=_aa("VEH_ID", "vehId"))
    VEH_NAME: str = Field("", validation_alias=_aa("VEH_NAME", "vehName"))
    VEH_EVENT_DATETIME: datetime | None = Field(
        None, validation_alias=_aa("VEH_EVENT_DATETIME", "vehEventDateTime")
    )
    VEH_EVENT_LATITUDE: float = Field(
        0.0, validation_alias=_aa("VEH_EVENT_LATITUDE", "vehEventLatitude")
    )
    VEH_EVENT_LONGITUDE: float = Field(
        0.0, validation_alias=_aa("VEH_EVENT_LONGITUDE", "vehEventLongitude")
    )
    VEH_EVENT_HEADING: float | None = Field(
        0.0, validation_alias=_aa("VEH_EVENT_HEADING", "vehEventHeading")
    )
    LOO_TYPE: str = Field("", validation_alias=_aa("LOO_TYPE", "looType"))
    LOO_DESCRIPTION: str = Field(
        "", validation_alias=_aa("LOO_DESCRIPTION", "looDescription")
    )

    @field_validator("VEH_EVENT_DATETIME", mode="before")
    @classmethod
    def parse_datetime(cls, v):
        """Handle missing, null, or malformed datetime strings."""
        if v is None or v == "":
            return None
        if isinstance(v, str):
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                return None
        return v

    @property
    def vehicle_type(self) -> str:
        return _AATRACKING_TYPE_MAP.get(self.LOO_TYPE, self.LOO_TYPE or "Unknown")

    @property
    def description(self) -> str:
        if self.LOO_DESCRIPTION:
            return f"{self.VEH_NAME} ({self.LOO_DESCRIPTION})"
        return self.VEH_NAME

    @property
    def bearing(self) -> int:
        try:
            return int(self.VEH_EVENT_HEADING)
        except (ValueError, TypeError):
            return 0


# ── HitechMaps (Paradise) response models ────────────────────────────

# Map TruckType to normalized vehicle types matching St. John's AVL.
_HITECHMAPS_TYPE_MAP = {
    "Plows": "SA PLOW TRUCK",
    "Loaders": "LOADER",
}


class HitechMapsItem(BaseModel):
    VID: str
    Latitude: str = "0"
    longitude: str = "0"  # Note: lowercase 'l' — their API is inconsistent
    Bearing: str = "0"
    Speed: str = "0"
    DateTime: str = ""
    Ignition: str = "0"
    DeviceName: str = ""
    TruckType: str = ""

    @property
    def lat(self) -> float:
        try:
            return float(self.Latitude)
        except (ValueError, TypeError):
            return 0.0

    @property
    def lng(self) -> float:
        try:
            return float(self.longitude)
        except (ValueError, TypeError):
            return 0.0

    @property
    def speed_float(self) -> float:
        try:
            return float(self.Speed)
        except (ValueError, TypeError):
            return 0.0

    @property
    def bearing_int(self) -> int:
        try:
            v = int(self.Bearing)
            return v if v >= 0 else 0
        except (ValueError, TypeError):
            return 0

    @property
    def vehicle_type(self) -> str:
        return _HITECHMAPS_TYPE_MAP.get(self.TruckType, self.TruckType or "Unknown")

    @property
    def is_driving(self) -> str:
        """Ignition on AND moving → 'yes', otherwise 'no'."""
        try:
            ignition_on = self.Ignition == "1"
            moving = float(self.Speed) > 0
        except (ValueError, TypeError):
            return "no"
        return "yes" if ignition_on and moving else "no"

    @property
    def parsed_datetime(self) -> datetime | None:
        """Parse the DateTime field (space-separated, no timezone)."""
        if not self.DateTime:
            return None
        try:
            dt = datetime.strptime(self.DateTime, "%Y-%m-%d %H:%M:%S")
            # The feed reports UTC (verified Dec 2026 against wall clock;
            # treating it as NST put positions 3.5h in the future).
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


# ── Geotab Citizen Insights (CBS) response handling ──────────────────

# The Geotab Citizen Insights API returns a minimal format:
#   {"vehicleId": [lng, lat], ...}
# No timestamps, speed, bearing, or vehicle names are provided.


def parse_geotab_response(
    data: dict, collected_at: datetime | None = None
) -> tuple[list[dict], list[dict]]:
    """Parse Geotab Citizen Insights vehicle-locations response (CBS).

    The data is a flat dict mapping vehicle IDs to [lng, lat] arrays.
    No metadata is available — timestamps use collected_at, and speed/bearing
    are unknown.
    """
    now = collected_at or datetime.now(timezone.utc)
    vehicles = []
    positions = []
    for vehicle_id, coords in data.items():
        if not isinstance(coords, list) or len(coords) < 2:
            continue
        try:
            lng = float(coords[0])
            lat = float(coords[1])
        except (ValueError, TypeError):
            continue

        vehicles.append(
            {
                "vehicle_id": vehicle_id,
                "description": vehicle_id,
                "vehicle_type": "SA PLOW TRUCK",
            }
        )

        positions.append(
            {
                "vehicle_id": vehicle_id,
                "timestamp": now,
                "longitude": lng,
                "latitude": lat,
                "bearing": 0,
                "speed": None,
                "is_driving": None,
            }
        )

    return vehicles, positions


# ── Skyhawk PlowTracker (Torbay) response handling ───────────────────

# GeoServer renders each vehicle as a KML Placemark whose <description> is an
# HTML attribute list (site_id, asset_id, icon, heading). There is no
# timestamp or vehicle name, so timestamps use collected_at.

_KML_NS = {"k": "http://www.opengis.net/kml/2.2"}
_KML_ATTR_RE = re.compile(
    r'atr-name">([^<]+)</span>:</strong>\s*<span class="atr-value">([^<]*)</span>'
)


def parse_plowtracker_kml(
    kml: str, collected_at: datetime | None = None
) -> tuple[list[dict], list[dict]]:
    now = collected_at or datetime.now(timezone.utc)
    vehicles = []
    positions = []
    root = ElementTree.fromstring(kml)
    for placemark in root.iterfind(".//k:Placemark", _KML_NS):
        attrs = dict(
            _KML_ATTR_RE.findall(
                placemark.findtext("k:description", default="", namespaces=_KML_NS)
            )
        )
        vehicle_id = attrs.get("asset_id")
        coords = placemark.findtext("k:Point/k:coordinates", namespaces=_KML_NS)
        if not vehicle_id or not coords:
            continue
        try:
            lng, lat = (float(v) for v in coords.strip().split(",")[:2])
        except ValueError:
            continue
        try:
            bearing = int(float(attrs.get("heading", 0))) % 360
        except ValueError:
            bearing = 0

        vehicles.append(
            {
                "vehicle_id": vehicle_id,
                "description": f"Torbay {vehicle_id[-4:]}",
                "vehicle_type": "SA PLOW TRUCK",
            }
        )
        positions.append(
            {
                "vehicle_id": vehicle_id,
                "timestamp": now,
                "longitude": lng,
                "latitude": lat,
                "bearing": bearing,
                "speed": None,
                "is_driving": None,
            }
        )
    return vehicles, positions


# ── Parsers ──────────────────────────────────────────────────────────


def parse_avl_response(data: dict) -> tuple[list[dict], list[dict]]:
    response = AvlResponse.model_validate(data)

    vehicles = []
    positions = []
    for feature in response.features:
        attrs = feature.attributes
        geom = feature.geometry

        naive_ts = datetime.fromtimestamp(
            attrs.LocationDateTime / 1000, tz=timezone.utc
        )
        ts = naive_ts + _NST_CORRECTION

        vehicle_id = str(attrs.OBJECTID)

        vehicles.append(
            {
                "vehicle_id": vehicle_id,
                "description": attrs.VehicleType,
                "vehicle_type": attrs.VehicleType,
            }
        )

        positions.append(
            {
                "vehicle_id": vehicle_id,
                "timestamp": ts,
                "longitude": geom.x,
                "latitude": geom.y,
                "bearing": attrs.Bearing,
                "speed": None,
                "is_driving": attrs.isDriving,
            }
        )

    return vehicles, positions


def parse_aatracking_response(
    data: list, collected_at: datetime | None = None
) -> tuple[list[dict], list[dict]]:
    """Parse AATracking portal response (Mt Pearl, Provincial).

    Items that fail validation (missing VEH_ID, bad types) are silently
    skipped — a single bad record shouldn't break the entire poll.
    """
    vehicles = []
    positions = []
    for raw_item in data:
        try:
            item = AATrackingItem.model_validate(raw_item)
        except Exception:
            continue

        ts = item.VEH_EVENT_DATETIME or collected_at or datetime.now(timezone.utc)

        vehicles.append(
            {
                "vehicle_id": str(item.VEH_ID),
                "description": item.description,
                "vehicle_type": item.vehicle_type,
            }
        )

        positions.append(
            {
                "vehicle_id": str(item.VEH_ID),
                "timestamp": ts,
                "longitude": item.VEH_EVENT_LONGITUDE,
                "latitude": item.VEH_EVENT_LATITUDE,
                "bearing": item.bearing,
                "speed": None,
                "is_driving": None,
            }
        )

    return vehicles, positions


def parse_hitechmaps_response(
    data: list, collected_at: datetime | None = None
) -> tuple[list[dict], list[dict]]:
    """Parse HitechMaps response (Paradise).

    Items that fail validation are silently skipped.
    """
    vehicles = []
    positions = []
    for raw_item in data:
        try:
            item = HitechMapsItem.model_validate(raw_item)
        except Exception:
            continue

        ts = item.parsed_datetime or collected_at or datetime.now(timezone.utc)

        vehicles.append(
            {
                "vehicle_id": item.VID,
                "description": item.DeviceName,
                "vehicle_type": item.vehicle_type,
            }
        )

        positions.append(
            {
                "vehicle_id": item.VID,
                "timestamp": ts,
                "longitude": item.lng,
                "latitude": item.lat,
                "bearing": item.bearing_int,
                "speed": item.speed_float,
                "is_driving": item.is_driving,
            }
        )

    return vehicles, positions


async def fetch_source(client: httpx.AsyncClient, source) -> dict | list | str:
    """Fetch raw data for a source: parsed JSON, or KML text for PlowTracker."""
    headers = {}
    params = {}

    if source.parser == "avl":
        params = {
            "f": "json",
            "outFields": "*",
            "outSR": "4326",
            "returnGeometry": "true",
            "where": "1=1",
        }
        if source.referer:
            headers["Referer"] = source.referer

    if source.parser == "geotab":
        # Two-step fetch per bucket file: get signed URL, then fetch the data.
        # api_url may list several files (one per service group); merge them.
        merged: dict = {}
        for url in (u.strip() for u in source.api_url.split(",") if u.strip()):
            resp = await client.get(url, timeout=10)
            resp.raise_for_status()
            signed_url = resp.json()["url"]

            resp = await client.get(signed_url, timeout=10)
            resp.raise_for_status()
            merged.update(resp.json())
        return merged

    if source.parser == "plowtracker":
        resp = await client.get(source.api_url, timeout=20)
        resp.raise_for_status()
        return resp.text

    # An empty params dict would strip any query string baked into api_url.
    resp = await client.get(
        source.api_url, params=params or None, headers=headers, timeout=10
    )
    resp.raise_for_status()
    data = resp.json()

    return data
