# GeoID — QGIS plugin

Production build for the FAO/Open Foris GeoID service, aligned with the
production OpenAPI **0.12.0** contract.

- Base URL: `https://data.apps.fao.org/geoid`
- Single mint: `POST /items`
- Bulk mint: `POST /items/bulk`
- Single resolve: `GET /{geoid}`
- Bulk resolve: `POST /bulk_resolve`
- Maximum plugin batch size: **4,000 items**

The plugin's normal registration workflow uses the bulk-mint route even when a
small number of features is selected. Import uses the production bulk resolver.

## Registration

The registration workflow accepts any QGIS-readable vector layer, keeps the
source CRS and source geometry untouched, transforms only the API-bound geometry
copy to EPSG:4326, supports Point/MultiPoint/Polygon/MultiPolygon, validates
input geometries, supports all/selected features, and attaches returned GeoIDs
directly to the source attribute table.

The bulk-mint response is parsed as `BulkReport`, using each
accepted/rejected item's zero-based `index` to correlate it back to the QGIS
feature. Z coordinates are preserved when present; M values are discarded for
GeoJSON transmission.

## Bulk resolving

Import sends:

```json
{
  "geoids": ["4c2050f5-6277-8a66-b2cc-76c812955813"]
}
```

to `POST /bulk_resolve` with `Accept: application/geo+json`.

The response is parsed as a GeoJSON FeatureCollection with `features` and
`not_found`. Each returned feature's `id` is treated as its GeoID. The plugin
removes duplicate input IDs while preserving order, validates UUID syntax
locally, batches requests up to 4,000, merges results, reports `not_found`, and
creates separate QGIS layers for Point, MultiPoint, Polygon and MultiPolygon
results.

Resolved GeoJSON is converted with `QgsJsonUtils.stringToFeatureList()` for
QGIS 3.x compatibility.

### Import sources and outputs

GeoIDs can be pasted directly or read from a file. Plain `.txt`/`.list` files
are parsed as UUID lists. QGIS-readable vector/table files expose a field picker so the user can choose
the GeoID column. Dedicated CSV/XLSX table handling is intentionally deferred
to a later UI iteration.

Resolved geometries can be kept as temporary QGIS layers or saved through a
standard Save dialog. Supported output choices are GeoPackage, GeoJSON, ESRI
Shapefile, FlatGeobuf, KML and GML. GeoPackage stores mixed geometry families as
separate layers in one file. For single-layer file formats, mixed results are
written to separate files with geometry suffixes such as `_point` and `_polygon`.

## Configuration

The production plugin uses fixed service and batching defaults and has no
user-facing Settings button. Normal QGIS proxy/SSL settings are still respected
through QGIS networking.

## Install

In QGIS: **Plugins → Manage and Install Plugins → Install from ZIP**, choose the
ZIP, then enable **GeoID**.

## Runtime note

The package is syntax-checked and includes pure-Python response-parser tests.
This build environment does not include the QGIS runtime, so the final
network/UI integration is exercised in QGIS against the production service.
