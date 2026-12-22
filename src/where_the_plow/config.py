from pydantic_settings import BaseSettings, SettingsConfigDict

from where_the_plow.source_config import SourceConfig, build_sources


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )

    # Application
    db_path: str = "/data/plow.db"
    log_level: str = "INFO"

    # Source API URLs
    avl_api_url: str = (
        "https://map.stjohns.ca/mapsrv/rest/services/AVL/MapServer/0/query"
    )
    mt_pearl_api_url: str = (
        "https://gps5.aatracking.com/api/Public/FetchPublicVehicles"
        "?companyId=198&lookupMins=60"
    )
    provincial_api_url: str = (
        "https://gps5.aatracking.com/api/Public/FetchPublicVehicles"
        "?companyId=197&lookupMins=60"
    )
    paradise_api_url: str = "https://hitechmaps.com/townparadise/db.php"
    cbs_api_url: str = (
        "https://citizeninsights.geotab.com/urlForFileFromBucket/Canada/"
        "equipment-tracker-cbs-lp038h1u-b27A7-vehicle-locations.json"
    )
    # Comma-separated: one Geotab bucket file per service group
    # (ice-road trucks, heavy equipment).
    corner_brook_api_url: str = (
        "https://citizeninsights.geotab.com/urlForFileFromBucket/Canada/"
        "cornerbrook-lcp39xlh-b2795-vehicle-locations.json,"
        "https://citizeninsights.geotab.com/urlForFileFromBucket/Canada/"
        "cornerbrook-lcp39xlh-b2794-vehicle-locations.json"
    )
    # Skyhawk PlowTracker: WFS is disabled, so vehicles come from a WMS
    # GetMap rendered as KML. kmscore=100 forces vector placemarks.
    torbay_api_url: str = (
        "https://gs-ca-lb.connectanywhere.co/geoserver/"
        "public-site-ws-697a2ba5d7cf39115c936fc7/wms?service=WMS&version=1.1.1"
        "&request=GetMap&layers=public-site-ws-697a2ba5d7cf39115c936fc7:vehicle_positions"
        "&styles=&srs=EPSG:4326&bbox=-52.87,47.58,-52.62,47.74&width=512&height=512"
        "&format=application/vnd.google-earth.kml%2Bxml&format_options=kmscore:100"
    )

    # Source enable/disable
    source_st_johns_enabled: bool = True
    source_mt_pearl_enabled: bool = True
    source_provincial_enabled: bool = True
    source_paradise_enabled: bool = True
    source_cbs_enabled: bool = True
    source_corner_brook_enabled: bool = True
    source_torbay_enabled: bool = True

    # Source poll intervals (seconds)
    source_st_johns_poll_interval: int = 6
    source_mt_pearl_poll_interval: int = 30
    source_provincial_poll_interval: int = 30
    source_paradise_poll_interval: int = 10
    source_cbs_poll_interval: int = 15
    source_corner_brook_poll_interval: int = 15
    source_torbay_poll_interval: int = 60  # matches the site's refreshInterval


settings = Settings()
SOURCES: dict[str, SourceConfig] = build_sources(settings)
