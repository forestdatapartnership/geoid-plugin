# -*- coding: utf-8 -*-
"""HTTP client for the FAO GeoID production API.

Uses QGIS networking only; no third-party Python package is installed or
required.  Public mint/resolve operations use the production GeoID API.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from qgis.PyQt.QtCore import QByteArray, QUrl
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest
from qgis.core import QgsFeedback, QgsNetworkAccessManager

from .response_parser import parse_bulk_registration_response, parse_bulk_resolve_response


MAX_BULK_ITEMS = 4000
PUBLIC_BULK_MINT_PATH = "/items/bulk"
BULK_RESOLVE_PATH = "/bulk_resolve"


@dataclass
class ApiError(Exception):
    message: str
    kind: str = "api"  # connectivity | auth | validation | rate_limit | too_many | response | api | cancelled
    status: Optional[int] = None
    body: str = ""

    def __str__(self) -> str:
        return self.message


class GeoIdApiClient:
    def __init__(
        self,
        base_url: str,
        auth_cfg: str = "",
        feedback: Optional[QgsFeedback] = None,
        retry_count: int = 2,
        **_ignored,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.auth_cfg = auth_cfg.strip()
        self.feedback = feedback or QgsFeedback()
        self.retry_count = max(0, int(retry_count))
        self.last_response_summary = ""

    def cancel(self) -> None:
        self.feedback.cancel()

    def _check_cancelled(self) -> None:
        if self.feedback.isCanceled():
            raise ApiError("Operation cancelled.", kind="cancelled")

    @staticmethod
    def _status(reply) -> Optional[int]:
        try:
            value = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            return int(value) if value is not None else None
        except Exception:
            return None

    @staticmethod
    def _body_text(reply) -> str:
        try:
            return bytes(reply.content()).decode("utf-8", errors="replace")
        except Exception:
            return ""

    @staticmethod
    def _retry_after(reply, default_seconds: float = 1.0) -> float:
        try:
            raw = bytes(reply.rawHeader(QByteArray(b"Retry-After"))).decode("ascii", errors="ignore").strip()
            if raw:
                return max(0.5, min(float(raw), 20.0))
        except (TypeError, ValueError, OverflowError):
            return default_seconds
        return default_seconds

    def _sleep_cancelable(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            self._check_cancelled()
            time.sleep(min(0.1, end - time.monotonic()))

    def _request(self, method: str, url: str, payload: Optional[Any] = None, accept: str = "application/json"):
        self._check_cancelled()
        req = QNetworkRequest(QUrl(url))
        req.setRawHeader(QByteArray(b"Accept"), QByteArray(accept.encode("utf-8")))
        req.setRawHeader(QByteArray(b"User-Agent"), QByteArray(b"GeoID-QGIS-Plugin/1.0.1"))

        data = QByteArray()
        if payload is not None:
            req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
            data = QByteArray(json.dumps(payload, separators=(",", ":")).encode("utf-8"))

        attempts = self.retry_count + 1
        last_reply = None
        for attempt in range(attempts):
            self._check_cancelled()
            if method.upper() == "GET":
                reply = QgsNetworkAccessManager.blockingGet(req, self.auth_cfg, True, self.feedback)
            elif method.upper() == "POST":
                reply = QgsNetworkAccessManager.blockingPost(req, data, self.auth_cfg, True, self.feedback)
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            last_reply = reply
            self._check_cancelled()
            status = self._status(reply)
            retryable = status in (408, 429) or (status is not None and status >= 500)
            if retryable and attempt < attempts - 1:
                self._sleep_cancelable(self._retry_after(reply, 0.75 * (attempt + 1)))
                continue
            return reply
        return last_reply

    def _raise_for_transport(self, reply, operation: str) -> Tuple[Optional[int], str]:
        self._check_cancelled()
        status = self._status(reply)
        body = self._body_text(reply)
        network_error = reply.error()
        # Qt also reports HTTP errors as QNetworkReply errors. Only classify as
        # connectivity when no HTTP status was received.
        if (status is None or status == 0) and network_error != QNetworkReply.NetworkError.NoError:
            raise ApiError(
                f"Could not connect to the GeoID service while {operation}: {reply.errorString()}",
                kind="connectivity",
                body=body,
            )
        return status, body

    @staticmethod
    def _json_or_error(body: str, operation: str) -> Any:
        try:
            return json.loads(body) if body.strip() else {}
        except Exception as exc:
            raise ApiError(
                f"GeoID returned a non-JSON response while {operation}.",
                kind="response",
                body=body,
            ) from exc

    @staticmethod
    def _validation_message(body: str) -> str:
        try:
            payload = json.loads(body)
            details = payload.get("detail") if isinstance(payload, dict) else None
            if isinstance(details, list):
                messages = []
                for item in details[:8]:
                    if isinstance(item, dict):
                        loc = ".".join(str(x) for x in item.get("loc", []))
                        msg = str(item.get("msg") or "Validation error")
                        messages.append(f"{loc}: {msg}" if loc else msg)
                if messages:
                    return "; ".join(messages)
        except (json.JSONDecodeError, TypeError):
            return body[:1000] if body else "Validation failed."
        return body[:1000] if body else "Validation failed."

    def probe(self) -> Dict[str, Any]:
        """Test the documented single-resolve route without minting anything.

        Production API 0.11.1 does not expose a /health endpoint. A nil UUID is
        syntactically valid but cannot be a content-derived GeoID, so resolving
        it is a safe, read-only connectivity probe. HTTP 404 is the expected
        result; 200 or 422 still proves that the resolver route is reachable.
        """
        probe_geoid = "00000000-0000-0000-0000-000000000000"
        url = f"{self.base_url}/{probe_geoid}"
        reply = self._request("GET", url, accept="application/geo+json")
        status, body = self._raise_for_transport(reply, "testing the GeoID resolver")

        if status in (200, 404, 422):
            return {"status": status, "route": f"/{probe_geoid}"}
        if status in (401, 403):
            raise ApiError(
                "The public GeoID resolver unexpectedly requested authorization.",
                kind="auth", status=status, body=body,
            )
        raise ApiError(
            f"GeoID resolver probe returned HTTP {status if status is not None else 'error'}.",
            kind="api", status=status, body=body,
        )

    def _registration_url(self) -> str:
        """Return the production bulk-mint route from API 0.11.1."""
        return self.base_url + PUBLIC_BULK_MINT_PATH

    def register_bulk(
        self,
        features: Sequence[Dict[str, Any]],
        requested_tokens: Sequence[str],
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        if not features:
            return {}, {}
        if len(features) > MAX_BULK_ITEMS:
            raise ApiError(
                f"Bulk mint batch contains {len(features)} features; maximum is {MAX_BULK_ITEMS}.",
                kind="too_many", status=413,
            )
        payload = {"type": "FeatureCollection", "features": list(features)}
        reply = self._request("POST", self._registration_url(), payload=payload, accept="application/json")
        status, body = self._raise_for_transport(reply, "minting GeoIDs")

        if status in (401, 403):
            raise ApiError(
                "The GeoID bulk-mint endpoint unexpectedly requested authorization.",
                kind="auth", status=status, body=body,
            )
        if status == 413:
            raise ApiError("The GeoID service rejected the mint batch as too large (HTTP 413).", kind="too_many", status=status, body=body)
        if status == 422:
            raise ApiError(
                "GeoID rejected the bulk mint request: " + self._validation_message(body),
                kind="validation", status=status, body=body,
            )
        if status == 429:
            raise ApiError("The GeoID service rate limit was reached.", kind="rate_limit", status=status, body=body)
        if status != 200:
            raise ApiError(
                f"GeoID bulk mint failed with HTTP {status if status is not None else 'error'}.",
                kind="api", status=status, body=body,
            )

        data = self._json_or_error(body, "minting GeoIDs")
        return parse_bulk_registration_response(data, requested_tokens)

    def resolve_bulk(self, geoids: Sequence[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
        """POST /bulk_resolve using the documented ``ResolveRequest`` body."""
        values = [str(g).strip() for g in geoids if str(g).strip()]
        if not values:
            raise ApiError("Bulk resolve requires at least one GeoID.", kind="validation", status=422)
        if len(values) > MAX_BULK_ITEMS:
            raise ApiError(
                f"Bulk resolve batch contains {len(values)} GeoIDs; maximum is {MAX_BULK_ITEMS}.",
                kind="too_many", status=413,
            )

        reply = self._request(
            "POST",
            self.base_url + BULK_RESOLVE_PATH,
            payload={"geoids": values},
            accept="application/geo+json",
        )
        status, body = self._raise_for_transport(reply, "bulk resolving GeoIDs")

        if status == 413:
            raise ApiError(
                f"The GeoID service rejected the batch because it exceeded the configured {MAX_BULK_ITEMS}-item limit.",
                kind="too_many", status=status, body=body,
            )
        if status == 422:
            raise ApiError(
                "GeoID rejected the resolve request: " + self._validation_message(body),
                kind="validation", status=status, body=body,
            )
        if status in (401, 403):
            # Public /bulk_resolve should be anonymous; make an auth response
            # obvious because it indicates deployment/config drift.
            raise ApiError(
                "The public /bulk_resolve endpoint unexpectedly requested authorization.",
                kind="auth", status=status, body=body,
            )
        if status == 429:
            raise ApiError("The GeoID service rate limit was reached.", kind="rate_limit", status=status, body=body)
        if status != 200:
            raise ApiError(
                f"GeoID bulk resolution failed with HTTP {status if status is not None else 'error'}.",
                kind="api", status=status, body=body,
            )

        data = self._json_or_error(body, "bulk resolving GeoIDs")
        features, not_found = parse_bulk_resolve_response(data)

        geometry_counts: Dict[str, int] = {}
        null_geometry = 0
        for feature in features:
            geom = feature.get("geometry")
            if isinstance(geom, dict):
                name = str(geom.get("type") or "unknown")
                geometry_counts[name] = geometry_counts.get(name, 0) + 1
            else:
                null_geometry += 1
        parts = [f"{k}={v}" for k, v in sorted(geometry_counts.items())]
        if null_geometry:
            parts.append(f"null_geometry={null_geometry}")
        self.last_response_summary = (
            f"ResolveResponse: {len(features)} feature(s), {len(not_found)} not_found"
            + (f"; geometry types: {', '.join(parts)}" if parts else "")
        )
        return features, not_found

    def resolve(self, geoid: str) -> Optional[Dict[str, Any]]:
        """Single resolver retained for diagnostics; bulk import uses POST /bulk_resolve."""
        url = f"{self.base_url}/{quote(str(geoid).strip(), safe='')}"
        reply = self._request("GET", url, accept="application/geo+json")
        status, body = self._raise_for_transport(reply, f"resolving GeoID {geoid}")
        if status == 404:
            return None
        if status == 422:
            raise ApiError("Invalid GeoID: " + self._validation_message(body), kind="validation", status=status, body=body)
        if status != 200:
            raise ApiError(f"GeoID resolution failed with HTTP {status}.", kind="api", status=status, body=body)
        data = self._json_or_error(body, f"resolving GeoID {geoid}")
        if not isinstance(data, dict) or data.get("type") != "Feature" or not isinstance(data.get("id"), str):
            raise ApiError("GeoID single resolver returned an unexpected feature body.", kind="response", status=status, body=body)
        return data
