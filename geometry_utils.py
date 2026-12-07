# -*- coding: utf-8 -*-
"""QGIS geometry preparation helpers for GeoID registration/import."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsFeature,
    QgsGeometry,
    QgsProject,
    QgsVectorLayer,
    QgsWkbTypes,
)


SUPPORTED_GEOJSON_TYPES = {"Point", "MultiPoint", "Polygon", "MultiPolygon"}


@dataclass
class PreparedFeature:
    fid: int
    token: str
    geojson_feature: Dict[str, Any]


@dataclass
class PreparationIssue:
    fid: int
    message: str


def _normalise_coordinates(value: Any, keep_z: bool) -> Any:
    """Keep XY and, when present, Z; discard any M ordinate.

    GeoID production accepts Position2D and Position3D. QGIS layers may also carry
    M values, which GeoJSON/GeoID do not model separately.
    """
    if isinstance(value, list):
        if value and all(isinstance(x, (int, float)) for x in value):
            return value[:3] if keep_z else value[:2]
        return [_normalise_coordinates(x, keep_z) for x in value]
    return value


def geometry_to_geojson(geometry: QgsGeometry) -> Dict[str, Any]:
    obj = json.loads(geometry.asJson())
    if not isinstance(obj, dict):
        raise ValueError("QGIS returned an invalid GeoJSON geometry.")
    geom_type = obj.get("type")
    if geom_type not in SUPPORTED_GEOJSON_TYPES:
        raise ValueError(f"Unsupported geometry type: {geom_type or 'unknown'}")
    keep_z = QgsWkbTypes.hasZ(geometry.wkbType())
    obj["coordinates"] = _normalise_coordinates(obj.get("coordinates"), keep_z)
    return obj


def _geometry_family_supported(geom: QgsGeometry) -> bool:
    geom_type = QgsWkbTypes.geometryType(geom.wkbType())
    return geom_type in (QgsWkbTypes.GeometryType.PointGeometry, QgsWkbTypes.GeometryType.PolygonGeometry)


def prepare_features_for_registration(
    layer: QgsVectorLayer,
    features: Iterable[QgsFeature],
    existing_geoid_field: Optional[str] = None,
    overwrite_existing: bool = False,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[List[PreparedFeature], List[PreparationIssue], int]:
    """Validate, transform and serialize source features for GeoID.

    Source geometries are never modified. Only a QgsGeometry copy is transformed
    to EPSG:4326 and serialized as two-dimensional GeoJSON.

    Returns ``(prepared, issues, skipped_existing_count)``.
    """
    if not layer or not layer.isValid():
        raise ValueError("The selected input layer is not valid.")

    source_crs = layer.crs()
    if not source_crs.isValid():
        raise ValueError(
            "The selected layer has no valid CRS. Assign the correct CRS before registering GeoIDs."
        )

    target_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    transform = None
    if source_crs != target_crs:
        transform = QgsCoordinateTransform(source_crs, target_crs, QgsProject.instance())

    feature_list = list(features)
    total = len(feature_list)
    prepared: List[PreparedFeature] = []
    issues: List[PreparationIssue] = []
    skipped_existing = 0

    for index, feature in enumerate(feature_list, start=1):
        if cancel_check and cancel_check():
            break
        if progress_callback:
            progress_callback(index, total)

        fid = int(feature.id())

        if existing_geoid_field and not overwrite_existing:
            try:
                existing = feature[existing_geoid_field]
            except Exception:
                existing = None
            if existing not in (None, "") and str(existing).strip():
                skipped_existing += 1
                continue

        source_geom = feature.geometry()
        if source_geom is None or source_geom.isNull() or source_geom.isEmpty():
            issues.append(PreparationIssue(fid, "Empty or NULL geometry"))
            continue

        if not _geometry_family_supported(source_geom):
            issues.append(
                PreparationIssue(
                    fid,
                    f"Unsupported geometry type: {QgsWkbTypes.displayString(source_geom.wkbType())}. "
                    "GeoID registration supports point and polygon geometries, including multipart variants.",
                )
            )
            continue

        # GEOS validity is meaningful for polygons. Point geometries do not need
        # the same test and some providers may report validity differently.
        if QgsWkbTypes.geometryType(source_geom.wkbType()) == QgsWkbTypes.GeometryType.PolygonGeometry:
            try:
                if not source_geom.isGeosValid():
                    issues.append(PreparationIssue(fid, "Invalid polygon geometry"))
                    continue
            except Exception as exc:
                issues.append(PreparationIssue(fid, f"Geometry validity check failed: {exc}"))
                continue

        try:
            geom = QgsGeometry(source_geom)  # implicit-sharing copy; source stays untouched
            if transform is not None:
                geom.transform(transform)
            geom_obj = geometry_to_geojson(geom)
        except QgsCsException as exc:
            issues.append(PreparationIssue(fid, f"CRS transformation failed: {exc}"))
            continue
        except Exception as exc:
            issues.append(PreparationIssue(fid, f"Could not prepare geometry: {exc}"))
            continue

        token = f"qgis-{fid}"
        prepared.append(
            PreparedFeature(
                fid=fid,
                token=token,
                geojson_feature={
                    "type": "Feature",
                    "id": token,
                    "geometry": geom_obj,
                    # GeoID production maps the GeoJSON Feature `id` to external_id.
                    # Properties are intentionally omitted: the API accepts them
                    # but explicitly does not persist them.
                },
            )
        )

    return prepared, issues, skipped_existing


def classify_geojson_feature(feature: Dict[str, Any]) -> str:
    geometry = feature.get("geometry") if isinstance(feature, dict) else None
    if not isinstance(geometry, dict):
        raise ValueError("Resolved object has no GeoJSON geometry.")
    geom_type = geometry.get("type")
    if geom_type not in SUPPORTED_GEOJSON_TYPES:
        raise ValueError(f"Unsupported returned geometry type: {geom_type or 'unknown'}")
    return str(geom_type)
