# Corner Brook Geotab Citizen Insights

**Status:** Implemented (Dec 2026) -- parser: `geotab`, source: `corner_brook`
**Tracker URL:** https://citizeninsights.geotab.com/#/cornerbrook
(embedded at https://www.cornerbrook.com/where-is-my-snowplow/)
**Platform:** Geotab Citizen Insights -- same as CBS (see `cbs-geotab.md`)

## Config

```
GET https://citizeninsights.geotab.com/config/cornerbrook
```

`publicURL` is `cornerbrook`, `cacheLocation` is `Canada`. Service categories:

| Category | Group | Icon | Meaning |
|---|---|---|---|
| `lcp39xlh` | `b2795` | `ice-road` | Snow clearing (sanders / ice control) |
| `lcp39xlh` | `b2794` | `heavy-equipment-truck` | Snow clearing (heavy equipment) |
| `lj7f8y2l` | `b27A1` | `bus-school` | Mill Whistler train -- not tracked |

## Bucket Files

File names are `{publicURL}-{categoryId}-{groupId}-vehicle-locations.json`.
Note CBS's `publicURL` is itself `equipment-tracker-cbs`, which is why its
file name has that prefix; Corner Brook's does not.

```
GET https://citizeninsights.geotab.com/urlForFileFromBucket/Canada/cornerbrook-lcp39xlh-b2795-vehicle-locations.json
GET https://citizeninsights.geotab.com/urlForFileFromBucket/Canada/cornerbrook-lcp39xlh-b2794-vehicle-locations.json
```

Each returns a signed GCS URL whose content is `{"vehicleId": [lng, lat]}`.
An empty group returns `{}`. `CORNER_BROOK_API_URL` holds both URLs
comma-separated and the fetcher merges them.

Observed Dec 22 2026: 6 vehicles in `b2795`, 0 in `b2794`.
