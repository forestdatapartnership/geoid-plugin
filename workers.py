# -*- coding: utf-8 -*-
from __future__ import annotations

import traceback
from typing import Any, Dict, List, Sequence

from qgis.PyQt.QtCore import QObject, pyqtSignal
from qgis.core import Qgis, QgsFeedback, QgsMessageLog

from .api_client import ApiError, GeoIdApiClient
from .geometry_utils import PreparedFeature
from .settings import GeoIdSettings


class BaseWorker(QObject):
    progress = pyqtSignal(int, int, str)  # current, total, message
    detail = pyqtSignal(str)
    finished = pyqtSignal(dict)

    def __init__(self) -> None:
        super().__init__()
        self.feedback = QgsFeedback()
        self._cancelled = False
        self.client = None

    def cancel(self) -> None:
        self._cancelled = True
        try:
            self.feedback.cancel()
        except Exception as exc:
            QgsMessageLog.logMessage(
                f"Could not cancel QGIS feedback cleanly: {exc}",
                "GeoID",
                Qgis.MessageLevel.Warning,
            )
        try:
            if self.client:
                self.client.cancel()
        except Exception as exc:
            QgsMessageLog.logMessage(
                f"Could not cancel the GeoID API client cleanly: {exc}",
                "GeoID",
                Qgis.MessageLevel.Warning,
            )

    def is_cancelled(self) -> bool:
        return self._cancelled or self.feedback.isCanceled()

    def _client(self, settings: GeoIdSettings) -> GeoIdApiClient:
        self.client = GeoIdApiClient(
            base_url=settings.base_url,
            auth_cfg=settings.auth_cfg,
            feedback=self.feedback,
        )
        return self.client


class RegisterWorker(BaseWorker):
    def __init__(self, prepared: Sequence[PreparedFeature], settings: GeoIdSettings) -> None:
        super().__init__()
        self.prepared = list(prepared)
        self.settings = settings

    def run(self) -> None:
        client = self._client(self.settings)
        total = len(self.prepared)
        successes_by_fid: Dict[int, str] = {}
        errors_by_fid: Dict[int, str] = {}
        token_to_fid = {item.token: item.fid for item in self.prepared}

        try:
            batch_size = max(1, min(4000, int(self.settings.batch_size)))
            num_batches = (total + batch_size - 1) // batch_size
            completed = 0

            for batch_index, start in enumerate(range(0, total, batch_size), start=1):
                if self.is_cancelled():
                    self.finished.emit({"cancelled": True})
                    return

                batch = self.prepared[start : start + batch_size]
                self.progress.emit(
                    completed,
                    total,
                    f"Registering batch {batch_index} of {num_batches}…",
                )
                self.detail.emit(
                    f"Submitting {len(batch)} geometries to {self.settings.base_url} "
                    f"(batch {batch_index}/{num_batches})."
                )

                ok, failed = client.register_bulk(
                    [item.geojson_feature for item in batch],
                    [item.token for item in batch],
                )

                for token, geoid in ok.items():
                    fid = token_to_fid.get(token)
                    if fid is not None:
                        successes_by_fid[fid] = geoid
                for token, message in failed.items():
                    fid = token_to_fid.get(token)
                    if fid is not None:
                        errors_by_fid[fid] = message
                        self.detail.emit(f"Feature {fid}: {message}")

                # Any item with neither a success nor explicit error is surfaced as
                # a response-correlation problem instead of silently disappearing.
                for item in batch:
                    if item.fid not in successes_by_fid and item.fid not in errors_by_fid:
                        errors_by_fid[item.fid] = "No GeoID was returned for this feature."

                completed += len(batch)
                self.progress.emit(
                    completed,
                    total,
                    f"Registered {len(successes_by_fid)} of {total} prepared geometries.",
                )

            self.finished.emit(
                {
                    "success": successes_by_fid,
                    "errors": errors_by_fid,
                    "cancelled": False,
                }
            )

        except ApiError as exc:
            if exc.kind == "cancelled" or self.is_cancelled():
                self.finished.emit({"cancelled": True})
                return
            self.detail.emit(f"API error ({exc.kind}): {exc}")
            if exc.body:
                self.detail.emit(exc.body[:6000])
            self.finished.emit(
                {
                    "error": str(exc),
                    "error_kind": exc.kind,
                    "status": exc.status,
                    "body": exc.body,
                    "partial_success": successes_by_fid,
                    "partial_errors": errors_by_fid,
                }
            )
        except Exception as exc:
            self.detail.emit(traceback.format_exc())
            self.finished.emit({"error": str(exc), "error_kind": "unexpected"})


class ResolveWorker(BaseWorker):
    def __init__(self, geoids: Sequence[str], settings: GeoIdSettings) -> None:
        super().__init__()
        # Preserve input order while removing duplicates.
        self.geoids = list(dict.fromkeys(str(g).strip() for g in geoids if str(g).strip()))
        self.settings = settings

    def run(self) -> None:
        client = self._client(self.settings)
        total = len(self.geoids)
        features: List[Dict[str, Any]] = []
        not_found: List[str] = []
        errors: Dict[str, str] = {}

        try:
            batch_size = max(1, min(4000, int(self.settings.resolve_batch_size)))
            num_batches = (total + batch_size - 1) // batch_size if total else 0
            completed = 0

            for batch_index, start in enumerate(range(0, total, batch_size), start=1):
                if self.is_cancelled():
                    self.finished.emit({"cancelled": True})
                    return

                batch = self.geoids[start:start + batch_size]
                self.progress.emit(
                    completed, total,
                    f"Resolving batch {batch_index} of {num_batches} ({len(batch)} GeoIDs)…"
                )
                self.detail.emit(
                    f"POST {self.settings.base_url}{self.settings.resolve_path}: "
                    f"{len(batch)} GeoIDs (batch {batch_index}/{num_batches})."
                )

                batch_features, batch_not_found = client.resolve_bulk(batch)
                if getattr(client, "last_response_summary", ""):
                    self.detail.emit(client.last_response_summary)
                self.detail.emit(
                    f"Parsed batch {batch_index}: {len(batch_features)} resolved feature(s), "
                    f"{len(batch_not_found)} not found."
                )
                features.extend(batch_features)
                not_found.extend(batch_not_found)
                completed += len(batch)
                self.progress.emit(
                    completed, total,
                    f"Processed {completed} of {total} GeoIDs — "
                    f"{len(features)} resolved, {len(not_found)} not found."
                )

            self.finished.emit({
                "features": features,
                "not_found": list(dict.fromkeys(not_found)),
                "errors": errors,
                "cancelled": False,
            })

        except ApiError as exc:
            if exc.kind == "cancelled" or self.is_cancelled():
                self.finished.emit({"cancelled": True})
                return
            self.detail.emit(f"API error ({exc.kind}): {exc}")
            if exc.body:
                self.detail.emit(exc.body[:6000])
            self.finished.emit({
                "error": str(exc),
                "error_kind": exc.kind,
                "status": exc.status,
                "body": exc.body,
                "features": features,
                "not_found": list(dict.fromkeys(not_found)),
                "errors": errors,
            })
        except Exception as exc:
            self.detail.emit(traceback.format_exc())
            self.finished.emit({"error": str(exc), "error_kind": "unexpected"})

