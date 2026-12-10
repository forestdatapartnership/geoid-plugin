# GeoID QGIS plugin

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/forestdatapartnership/geoid-plugin/blob/main/LICENSE)
[![Privacy Policy](https://img.shields.io/badge/Privacy_Policy-FAO-lightblue.svg)](https://www.fao.org/contact-us/privacy-policy-applications-use/en)

<img width="1162" height="409" alt="GeoID QGIS plugin" src="https://github.com/user-attachments/assets/3f157d4c-7c96-49d2-abce-8ce9e66d6480" />

This QGIS plugin lets you register and resolve GeoIDs through the **FAO GeoID service**.

GeoID is a free and open-source solution developed with privacy and simple use in mind. It converts a geolocation, such as a point or polygon, into a 36-character identifier called a GeoID. This allows geolocations to be stored and shared without exposing metadata beyond the coordinates themselves. GeoIDs are addressable but not discoverable: only someone who knows the GeoID can retrieve the corresponding geometry.

GeoID is a certified [Digital Public Good (DPG)](https://www.digitalpublicgoods.net/r/geoid).

<br>

## Install

Download the QGIS plugin ZIP by clicking the green "<> Code" button at the top of this page and then "Download ZIP". 

Then in QGIS open:

**Plugins → Manage and Install Plugins... → Install from ZIP**

Select the downloaded ZIP and install the plugin.

<br>

## How to use the GeoID plugin

The GeoID plugin lets you do two things in QGIS:

### Register GeoIDs

Use this when you already have a vector layer with points or polygons and want to create GeoIDs for its features.

1. Open the **Register GeoIDs** tab.
2. Select a vector layer already loaded in QGIS, or click **Browse...** to choose a file.
3. Choose whether to register **all features** or only the **selected features**.
4. Choose the attribute field where the GeoIDs should be stored. By default, the plugin uses a field called `geoid`.
5. Click **Register GeoIDs**.

The plugin sends the geometries to the FAO GeoID service and writes the returned GeoIDs into the selected field. Your original geometries are not changed.

### Resolve GeoIDs

Use this when you already have GeoIDs and want to retrieve their stored geometries.

1. Open the **Resolve GeoIDs** tab.
2. Either:
   - paste one or more GeoIDs into the text box, or
   - select a file containing GeoIDs and choose the field that contains them.
3. Choose the output:
   - **Create temporary layer** to add the results directly to your QGIS project, or
   - **Save to file** to save the resolved geometries to a GIS file.
4. Click **Resolve GeoIDs**.

The plugin retrieves the geometries from the FAO GeoID service and creates QGIS layer(s) in WGS 84 (EPSG:4326).

GeoID supports Point, MultiPoint, Polygon and MultiPolygon geometries. If the resolved GeoIDs contain different geometry types, the plugin creates separate output layers where necessary.

<br>

## More about GeoID

- [GeoID overview](https://openforis.org/solutions/geoid/)
- [GeoID web application](https://geoid.openforis.org/)
- [GeoID API documentation](https://data.apps.fao.org/geoid/docs#/)
- [GeoID source code](https://github.com/un-fao/fao-geoid)

<br>

## Technical details

The plugin communicates with the production FAO GeoID API at:

`https://data.apps.fao.org/geoid`

The main API operations used by the plugin are:

- `POST /items/bulk` — register geometries and create GeoIDs
- `POST /bulk_resolve` — resolve multiple GeoIDs back to geometries

### Registration

The plugin accepts QGIS-readable vector layers containing Point, MultiPoint, Polygon or MultiPolygon geometries.

The source layer and its CRS are left unchanged. Only the geometry sent to the GeoID API is transformed to WGS 84 (EPSG:4326).

The plugin validates geometries before submission and writes returned GeoIDs directly to the selected attribute field.

Registration requests are processed in batches of up to **1,000 features**.

### Resolving

GeoIDs can be pasted directly or read from a supported file.

Resolve requests are processed in batches of up to **4,000 GeoIDs**. Duplicate IDs are removed while preserving their original order, and unresolved IDs are reported to the user.

Resolved geometries are returned in WGS 84 (EPSG:4326). Point, MultiPoint, Polygon and MultiPolygon results are kept as their original geometry types and separated into different QGIS layers when necessary.

Resolved geometries can be kept as temporary QGIS layers or saved to a file.
