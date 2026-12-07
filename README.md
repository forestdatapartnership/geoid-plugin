# GeoID QGIS plugin

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/forestdatapartnership/whisp-plugin/blob/main/LICENSE)
[![Privacy Policy](https://img.shields.io/badge/Privacy_Policy-FAO-lightblue.svg)](https://www.fao.org/contact-us/privacy-policy-applications-use/en)
[![Digital Public Good](https://img.shields.io/badge/DPG-%E2%9C%93-242478)](https://www.digitalpublicgoods.net/r/geoid)



<img width="1162" height="409" alt="github_plugin_header" src="https://github.com/user-attachments/assets/3f157d4c-7c96-49d2-abce-8ce9e66d6480" />

<br>
<br>


This is a QGIS plugin to register and resolve GeoIDs through the **FAO GeoID API**. GeoID is a free and open-source solution, developed with high privacy and simple use in mind. GeoID lets you convert a geolocation (point or polygon) into a 36 character identifier, the GeoID. This lets users store and share geolocations more efficiently without accidentally exposing any metadata besides the coordinates. GeoIDs are addressable but not discoverable (i.e., only those who know the GeoID can find the geometry). GeoID is a certified [Digital Public Good (DPG)](https://www.digitalpublicgoods.net/r/geoid).

To install the plugin in your QGIS desktop software, please download the plugin by clicking the big green "**<> Code**" button at the top of this page and choosing "Download ZIP". Install it in QGIS through *"Manage and install Plugins..." --> "Install from ZIP"*.

For more information on GeoID, check https://openforis.org/solutions/geoid/.

To use the GeoID API through a simple web user interface, check https://geoid.openforis.org/. 

For more information on the GeoID API, check https://data.apps.fao.org/geoid/docs#/ and the [GeoID Github repository](https://github.com/un-fao/fao-geoid).


<br>
<br>

# Technical details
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
