# -*- coding: utf-8 -*-
"""Exact parsers for the FAO GeoID production API.

This module intentionally contains no QGIS imports so it can be unit-tested
outside QGIS.  The parsers follow the documented wire contracts instead of
trying to guess historical/alternate response envelopes.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple


def _as_mapping(value: Any, context: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{context} is not a JSON object.")
    return value


def parse_bulk_registration_response(
    payload: Any,
    requested_tokens: Sequence[str],
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Parse ``POST /items/bulk`` (``BulkReport``).

    Returns ``(success_by_token, error_by_token)``.  The API reports every
    submitted feature by zero-based ``index``; using that index is more robust
    than relying on an echoed external id.
    """
    obj = _as_mapping(payload, "Bulk mint response")
    summary = obj.get("summary")
    if not isinstance(summary, Mapping):
        raise ValueError("Bulk mint response is missing the required 'summary' object.")

    tokens = [str(token) for token in requested_tokens]
    successes: Dict[str, str] = {}
    errors: Dict[str, str] = {}

    accepted = obj.get("accepted", [])
    rejected = obj.get("rejected", [])
    if accepted is None:
        accepted = []
    if rejected is None:
        rejected = []
    if not isinstance(accepted, list) or not isinstance(rejected, list):
        raise ValueError("Bulk mint response has invalid 'accepted' or 'rejected' arrays.")

    for row in accepted:
        if not isinstance(row, Mapping):
            continue
        index = row.get("index")
        geoid = row.get("geoid")
        if not isinstance(index, int) or index < 0 or index >= len(tokens):
            continue
        if not isinstance(geoid, str) or not geoid.strip():
            continue
        successes[tokens[index]] = geoid.strip()

    for row in rejected:
        if not isinstance(row, Mapping):
            continue
        index = row.get("index")
        if not isinstance(index, int) or index < 0 or index >= len(tokens):
            continue
        reason = str(row.get("reason") or "rejected")
        detail = row.get("detail")
        message = reason
        if detail not in (None, ""):
            message = f"{reason}: {detail}"
        errors[tokens[index]] = message

    # The contract says accepted + rejected account for every submitted feature.
    # If that invariant is violated, expose it instead of silently losing rows.
    accounted = set(successes) | set(errors)
    for token in tokens:
        if token not in accounted:
            errors[token] = "GeoID bulk response did not report this submitted feature."

    return successes, errors


def parse_bulk_resolve_response(payload: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Parse the documented ``ResolveResponse`` from ``POST /bulk_resolve``.

    Contract (GeoID API):
      * top-level ``type`` is ``FeatureCollection``
      * ``features`` is an array of ``FeatureModel`` objects
      * each feature has ``id`` (the GeoID) and ``geometry`` (object or null)
      * ``not_found`` is an array of strings

    The parser preserves each feature body as returned.  It does not discard a
    feature merely because its geometry is null; the QGIS layer-building stage
    reports such records separately.
    """
    obj = _as_mapping(payload, "Bulk resolve response")

    if obj.get("type") != "FeatureCollection":
        raise ValueError("Bulk resolve response is not a GeoJSON FeatureCollection.")

    features_raw = obj.get("features", [])
    not_found_raw = obj.get("not_found", [])
    if features_raw is None:
        features_raw = []
    if not_found_raw is None:
        not_found_raw = []
    if not isinstance(features_raw, list):
        raise ValueError("Bulk resolve response 'features' value is not an array.")
    if not isinstance(not_found_raw, list):
        raise ValueError("Bulk resolve response 'not_found' value is not an array.")

    features: List[Dict[str, Any]] = []
    for index, feature in enumerate(features_raw):
        if not isinstance(feature, Mapping):
            raise ValueError(f"Resolved feature at index {index} is not a JSON object.")
        if feature.get("type", "Feature") != "Feature":
            raise ValueError(f"Resolved feature at index {index} is not a GeoJSON Feature.")
        geoid = feature.get("id")
        if not isinstance(geoid, str) or not geoid.strip():
            raise ValueError(f"Resolved feature at index {index} has no valid GeoID in 'id'.")
        geometry = feature.get("geometry")
        if geometry is not None and not isinstance(geometry, Mapping):
            raise ValueError(f"Resolved feature {geoid} has an invalid 'geometry' value.")
        properties = feature.get("properties")
        if properties is not None and not isinstance(properties, Mapping):
            raise ValueError(f"Resolved feature {geoid} has an invalid 'properties' value.")
        links = feature.get("links")
        if links is not None and not isinstance(links, list):
            raise ValueError(f"Resolved feature {geoid} has an invalid 'links' value.")
        features.append(dict(feature))

    not_found: List[str] = []
    seen = set()
    for value in not_found_raw:
        if not isinstance(value, str):
            raise ValueError("Bulk resolve response contains a non-string value in 'not_found'.")
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            not_found.append(text)

    return features, not_found
